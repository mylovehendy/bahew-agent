"""P2 ADK Integration Audit Fix Regression Tests.

Covers:
1. Scoped Agent/toolset blueprint caching (`(app_id, agent_id, version, include_agui_toolset, cred_hash)`),
   `_PooledMcpToolset` immunity to per-run `Runner.close()`, LRU/version eviction, and `ADKRunnerAdapter.close()`.
2. Full enterprise `McpToolset` options (`header_provider` with session state & tenant headers,
   `progress_callback`, `elicitation_callback`, `sampling_callback`, `sampling_capabilities`,
   `propagate_grounding_metadata`, `message_handler`).
3. Pluggable `ArtifactBlobStore` (`FilesystemArtifactBlobStore`, PG default compatibility, and fail-loud
   `s3` / unknown backend validation) via `create_artifact_service`.
4. `BasePlugin.on_agent_error_callback` / `on_run_error_callback`, `SaasTenantSpanProcessor` OTel span
   tenant/run attribution, and ADK 2.0 `/capabilities` + strict rejection of removed 1.x templates.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid

from google.adk.tools.mcp_tool import McpToolset
from google.genai import types
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest

from saas_agent.agent_runtime.artifact_service import (
    FilesystemArtifactBlobStore,
    PostgresArtifactService,
    create_artifact_service,
)
from saas_agent.agent_runtime.mcp_skills import (
    _PooledMcpToolset,
    build_mcp_toolset,
    register_mcp_elicitation_callback,
    register_mcp_message_handler,
    register_mcp_sampling_callback,
)
from saas_agent.agent_runtime.plugins import (
    AguiProtocolBridgePlugin,
    SubagentEventTracker,
    bind_otel_app_context,
    install_otel_app_hooks,
)
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import (
    AppScopedSessionAdapter,
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import AgentModel


def _make_agent_model(
    *,
    app_id: uuid.UUID,
    agent_id: uuid.UUID,
    version: int = 1,
    slug: str = "p2-cached-agent",
    mcp_servers: list[dict[str, Any]] | None = None,
) -> AgentModel:
    return AgentModel(
        id=agent_id,
        app_id=app_id,
        slug=slug,
        name=slug,
        template_type="llm_assistant",
        model_provider="mock",
        model_name="mock-fast",
        system_instruction="Be concise.",
        enabled_tools=[],
        skills=[],
        mcp_servers=mcp_servers
        if mcp_servers is not None
        else [
            {
                "name": "remote-mcp",
                "url": "https://mcp.example.com/mcp",
                "tool_list_cache_ttl_seconds": 120.0,
            }
        ],
        plugins=[],
        config={"enable_agui_frontend_tools": False},
        version=version,
    )


@pytest.mark.asyncio
async def test_p2_scoped_agent_blueprint_cache_and_pooled_mcp_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `(app_id, agent_id, version, ...)` cache hits, tenant isolation, version invalidation, and `_PooledMcpToolset` close guard."""
    settings = Settings(agent_blueprint_cache_size=4)
    session_adapter = AppScopedSessionAdapter(settings)
    adapter = ADKRunnerAdapter(session_adapter=session_adapter, settings=settings)

    per_run_super_closes = 0

    async def _tracked_super_close(self_ts: McpToolset) -> None:
        nonlocal per_run_super_closes
        del self_ts
        per_run_super_closes += 1

    monkeypatch.setattr(McpToolset, "close", _tracked_super_close)

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    agent_id = uuid.uuid4()

    model_a_v1 = _make_agent_model(app_id=tenant_a, agent_id=agent_id, version=1)
    tree_a1 = adapter.build_adk_agent_tree(model_a_v1)
    tree_a1_again = adapter.build_adk_agent_tree(model_a_v1)
    assert tree_a1 is tree_a1_again

    pooled_list = adapter._collect_pooled_mcp_toolsets(tree_a1)
    assert len(pooled_list) == 1
    mcp_ts = pooled_list[0]
    assert isinstance(mcp_ts, _PooledMcpToolset)
    assert isinstance(mcp_ts, McpToolset)
    assert mcp_ts._tool_list_cache_ttl_seconds == 120.0

    # Per-run `Runner.close()` calls `toolset.close()`: pooled wrapper must stay open.
    await mcp_ts.close()
    assert per_run_super_closes == 0

    # Different tenant with the same agent ID gets its own isolated blueprint.
    model_b_v1 = _make_agent_model(app_id=tenant_b, agent_id=agent_id, version=1)
    tree_b1 = adapter.build_adk_agent_tree(model_b_v1)
    assert tree_b1 is not tree_a1

    # Bumping version invalidates the old version entry and rebuilds.
    model_a_v2 = _make_agent_model(app_id=tenant_a, agent_id=agent_id, version=2)
    tree_a2 = adapter.build_adk_agent_tree(model_a_v2)
    assert tree_a2 is not tree_a1

    # Give event loop a tick so evicted v1 task executes `force_close`, then close adapter cleanly.
    await adapter.close()
    assert per_run_super_closes == 3
    await session_adapter.close()


@pytest.mark.asyncio
async def test_p2_mcp_toolset_enterprise_callbacks_and_header_provider() -> None:
    """Verify `McpToolset` receives header_provider, progress/elicitation/sampling callbacks, and grounding propagation."""

    async def _elicit(_ctx: Any, _params: Any) -> dict[str, Any]:
        return {"action": "accept", "content": {}}

    async def _sample(_ctx: Any, _params: Any) -> dict[str, Any]:
        return {"role": "assistant", "content": {"type": "text", "text": "ok"}}

    async def _msg_handler(_msg: Any) -> None:
        return None

    register_mcp_elicitation_callback("p2_test_elicit", _elicit)
    register_mcp_sampling_callback("p2_test_sample", _sample)
    register_mcp_message_handler("p2_test_msg", _msg_handler)

    ts = build_mcp_toolset(
        {
            "name": "enterprise-mcp",
            "url": "https://mcp.example.com/mcp",
            "tool_list_cache_ttl_seconds": 300,
            "forward_app_headers": True,
            "header_state_mapping": {"X-Api-Token": "user:mcp_token"},
            "progress_callback": "log",
            "elicitation_callback": "p2_test_elicit",
            "sampling_callback": "p2_test_sample",
            "sampling_capabilities": {},
            "message_handler": "p2_test_msg",
            "propagate_grounding_metadata": True,
        }
    )

    assert isinstance(ts, McpToolset)
    assert ts._tool_list_cache_ttl_seconds == 300.0
    assert ts._progress_callback is not None
    assert ts._elicitation_callback is _elicit
    assert ts._sampling_callback is _sample
    assert ts._sampling_capabilities is not None
    assert ts._mcp_session_manager._message_handler is _msg_handler
    assert ts._propagate_grounding_metadata is True
    assert ts._header_provider is not None

    fake_ctx = SimpleNamespace(
        state={
            "app_id": "t-123",
            "user_id": "u-456",
            "user:mcp_token": "secret-tok",
        }
    )
    resolved_headers = await ts._header_provider(fake_ctx)
    assert resolved_headers == {
        "X-App-Id": "t-123",
        "X-User-Id": "u-456",
        "X-Api-Token": "secret-tok",
    }

    with pytest.raises(DomainError, match="Unknown MCP elicitation_callback"):
        build_mcp_toolset(
            {
                "name": "bad-mcp",
                "url": "https://mcp.example.com/mcp",
                "elicitation_callback": "missing_handler",
            }
        )


@pytest.mark.asyncio
async def test_p2_pluggable_artifact_blob_store_filesystem_and_factory(
    app_client,
    tmp_path: Path,
) -> None:
    """Verify `FilesystemArtifactBlobStore` offloads binary blobs while PG tracks versions & tenant isolation."""
    app, client = app_client
    db_manager = app.state.db_manager

    fs_settings = Settings(
        artifact_storage_backend="filesystem",
        artifact_filesystem_root=str(tmp_path),
    )
    artifact_svc = create_artifact_service(db_manager, fs_settings)
    assert isinstance(artifact_svc, PostgresArtifactService)
    assert isinstance(artifact_svc._blob_store, FilesystemArtifactBlobStore)

    ta = (await client.post("/v1/apps", json={"slug": "p2-art-a", "name": "P2 Art A"})).json()
    tb = (await client.post("/v1/apps", json={"slug": "p2-art-b", "name": "P2 Art B"})).json()

    tid_a = uuid.UUID(ta["app_id"])
    uid_a = uuid.UUID(ta["default_user_id"])
    app_a = format_adk_app_name(tid_a, uuid.uuid4())
    user_a = format_adk_user_id(tid_a, uid_a)

    tid_b = uuid.UUID(tb["app_id"])
    uid_b = uuid.UUID(tb["default_user_id"])
    app_b = format_adk_app_name(tid_b, uuid.uuid4())
    user_b = format_adk_user_id(tid_b, uid_b)

    payload = b"\x89PNG\r\n\x1a\nhello-p2-blob"
    ver = await artifact_svc.save_artifact(
        app_name=app_a,
        user_id=user_a,
        filename="user:diagram.png",
        artifact=types.Part(inline_data=types.Blob(data=payload, mime_type="image/png")),
        session_id="sess-1",
    )
    assert ver == 0

    stored_files = list(tmp_path.rglob("v0.bin"))
    assert len(stored_files) == 1
    assert stored_files[0].read_bytes() == payload

    loaded = await artifact_svc.load_artifact(
        app_name=app_a,
        user_id=user_a,
        filename="user:diagram.png",
        session_id="sess-1",
    )
    assert loaded is not None
    assert loaded.inline_data is not None
    assert loaded.inline_data.data == payload
    assert loaded.inline_data.mime_type == "image/png"

    # Cross-tenant mismatch rejected before touching blob store
    with pytest.raises(PermissionDeniedError):
        await artifact_svc.load_artifact(
            app_name=app_a,
            user_id=user_b,
            filename="user:diagram.png",
            session_id="sess-1",
        )

    assert await artifact_svc.list_artifact_keys(app_name=app_b, user_id=user_b, session_id="sess-1") == []

    # Delete removes both metadata and external blob file
    await artifact_svc.delete_artifact(
        app_name=app_a,
        user_id=user_a,
        filename="user:diagram.png",
        session_id="sess-1",
    )
    assert list(tmp_path.rglob("v0.bin")) == []
    assert (
        await artifact_svc.load_artifact(
            app_name=app_a,
            user_id=user_a,
            filename="user:diagram.png",
            session_id="sess-1",
        )
        is None
    )

    with pytest.raises(DomainError, match="Unsupported artifact_storage_backend"):
        create_artifact_service(db_manager, Settings(artifact_storage_backend="unknown_store"))


@pytest.mark.asyncio
async def test_p2_otel_span_context_error_callbacks_and_capabilities_migration(
    app_client,
) -> None:
    """Verify `SaasTenantSpanProcessor`, plugin error callbacks, and `/capabilities` deprecation guidance."""
    _app, client = app_client

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    install_otel_app_hooks(provider=provider)
    tracer = provider.get_tracer("test.p2.otel")

    t_id = uuid.uuid4()
    u_id = uuid.uuid4()
    r_id = uuid.uuid4()
    c_id = uuid.uuid4()

    plugin = AguiProtocolBridgePlugin(tracker=SubagentEventTracker("root"))
    fake_agent = SimpleNamespace(name="worker_sub")
    fake_cb_ctx = SimpleNamespace()
    fake_inv_ctx = SimpleNamespace(invocation_id="inv-p2-err")

    with bind_otel_app_context(
        app_id=t_id,
        user_id=u_id,
        run_id=r_id,
        conversation_id=c_id,
    ):
        with tracer.start_as_current_span("adk.run.test"):
            await plugin.on_agent_error_callback(
                agent=fake_agent,
                callback_context=fake_cb_ctx,
                error=RuntimeError("agent boom"),
            )
            await plugin.on_run_error_callback(
                invocation_context=fake_inv_ctx,
                error=ValueError("run boom"),
            )

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs["saas.app_id"] == str(t_id)
    assert attrs["saas.user_id"] == str(u_id)
    assert attrs["saas.run_id"] == str(r_id)
    assert attrs["saas.conversation_id"] == str(c_id)
    assert attrs["saas.error.type"] == "ValueError"
    assert attrs["saas.invocation_id"] == "inv-p2-err"
    exc_events = [e for e in spans[0].events if e.name == "exception"]
    assert len(exc_events) == 2

    # Verify ADK 1.x templates are rejected (422) and ADK 2.0 sequential_workflow capabilities succeed
    boot = (
        await client.post("/v1/apps", json={"slug": "p2-cap-t", "name": "P2 Cap"})
    ).json()
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    for legacy_tmpl in ("sequential_agent", "parallel_agent", "loop_agent"):
        legacy_resp = await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": f"legacy-{legacy_tmpl.replace('_', '-')}",
                "name": f"Legacy {legacy_tmpl}",
                "template_type": legacy_tmpl,
                "model_provider": "mock",
                "model_name": "mock-fast",
                "system_instruction": "Step.",
            },
        )
        assert legacy_resp.status_code == 422

    seq_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "adk2-seq-wf",
            "name": "ADK 2.0 Sequential Workflow",
            "template_type": "sequential_workflow",
            "model_provider": "mock",
            "model_name": "mock-fast",
            "system_instruction": "Step.",
        },
    )
    assert seq_resp.status_code == 201
    seq_id = seq_resp.json()["id"]

    caps = (await client.get(f"/v1/agents/{seq_id}/capabilities", headers=headers)).json()
    assert caps["template_type"] == "sequential_workflow"
    assert caps["adk_version"] == "2.0"
    assert caps["graph_workflow"] is True


@pytest.mark.asyncio
async def test_p2_mcp_toolset_load_mcp_resource_prevents_dynamic_instruction_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `SaasMcpToolset` & `SaasLoadMcpResourceTool` prevent post-load re-invocation loops."""
    import base64
    import json
    from unittest.mock import AsyncMock, MagicMock

    from google.adk.agents import LlmAgent
    from google.adk.apps import App, ResumabilityConfig
    from google.adk.features import FeatureName
    from google.adk.features._feature_registry import temporary_feature_override
    from google.adk.integrations.openai import OpenAILlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.load_mcp_resource_tool import LoadMcpResourceTool
    from google.genai import types
    from openai import AsyncOpenAI

    from saas_agent.agent_runtime.mcp_skills import (
        SaasLoadMcpResourceTool,
        SaasMcpToolset,
        build_mcp_toolset,
    )

    spec = {
        "transport": "streamable_http",
        "url": "https://mcp.example.com/mcp",
        "use_mcp_resources": True,
    }
    ts_unpooled = build_mcp_toolset(spec, pooled=False)
    ts_pooled = build_mcp_toolset(spec, pooled=True)
    assert isinstance(ts_unpooled, SaasMcpToolset)
    assert isinstance(ts_unpooled, McpToolset)
    assert isinstance(ts_pooled, _PooledMcpToolset)
    assert isinstance(ts_pooled, SaasMcpToolset)

    # Stub McpToolset.get_tools, list_resources, and read_resource to avoid network I/O.
    async def _fake_super_get_tools(self_ts: McpToolset, readonly_context: Any = None):
        del readonly_context
        return [LoadMcpResourceTool(mcp_toolset=self_ts)]

    async def _fake_list_resources(self_ts: McpToolset, readonly_context: Any = None):
        del self_ts, readonly_context
        return ["runbook.md", "notes.bin"]

    async def _fake_read_resource(
        self_ts: McpToolset, name: str, readonly_context: Any = None
    ):
        del self_ts, readonly_context
        if name == "runbook.md":
            return [SimpleNamespace(text="Restart billing_sync_job worker to drain pool.")]
        if name == "notes.bin":
            encoded = base64.b64encode(b"blob-text-content").decode("ascii")
            return [SimpleNamespace(blob=encoded, mimeType="text/plain")]
        raise ValueError(f"Unknown resource: {name}")

    monkeypatch.setattr(McpToolset, "get_tools", _fake_super_get_tools)
    monkeypatch.setattr(McpToolset, "list_resources", _fake_list_resources)
    monkeypatch.setattr(McpToolset, "read_resource", _fake_read_resource)

    wrapped_tools = await ts_pooled.get_tools()
    assert len(wrapped_tools) == 1
    assert isinstance(wrapped_tools[0], SaasLoadMcpResourceTool)

    captured_requests: list[dict[str, Any]] = []
    call_counter = 0

    async def _fake_openai_create(**kwargs: Any) -> Any:
        nonlocal call_counter
        call_counter += 1
        captured_requests.append(json.loads(json.dumps(kwargs, default=str)))

        msg = MagicMock()
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = None

        if call_counter in (1, 3):
            choice.finish_reason = "tool_calls"
            msg.content = None
            tc = MagicMock()
            tc.id = f"call_mcp_res_{call_counter}"
            tc.function = MagicMock()
            tc.function.name = "load_mcp_resource"
            tc.function.arguments = json.dumps({"resource_names": ["runbook.md"]})
            msg.tool_calls = [tc]
        else:
            choice.finish_reason = "stop"
            msg.content = f"Answer {call_counter}: Restart billing_sync_job worker."
            msg.tool_calls = []
        return resp

    client = AsyncOpenAI(api_key="sk-test-mcp-res")
    client.chat.completions.create = AsyncMock(side_effect=_fake_openai_create)

    agent = LlmAgent(
        name="mcp_res_agent",
        model=OpenAILlm(model="gpt-5.6-sol", client=client),
        instruction="Answer questions using MCP resources.",
        tools=[ts_pooled],
    )
    adk_app = App(
        name="mcp_res_app",
        root_agent=agent,
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
    sess_svc = InMemorySessionService()
    await sess_svc.create_session(app_name="mcp_res_app", user_id="u1", session_id="s1")
    runner = Runner(app=adk_app, session_service=sess_svc)

    with temporary_feature_override(FeatureName.DYNAMIC_INSTRUCTION_ROUTING, True):
        t1_texts: list[str] = []
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Read runbook.md from MCP.")],
            ),
        ):
            if ev.content and not ev.partial:
                for p in ev.content.parts or []:
                    if p.text:
                        t1_texts.append(p.text)

        t2_texts: list[str] = []
        async for ev in runner.run_async(
            user_id="u1",
            session_id="s1",
            new_message=types.Content(
                role="user",
                parts=[types.Part.from_text(text="Which worker should I restart?")],
            ),
        ):
            if ev.content and not ev.partial:
                for p in ev.content.parts or []:
                    if p.text:
                        t2_texts.append(p.text)

    assert len(captured_requests) == 4
    assert "billing_sync_job" in "".join(t1_texts)
    assert "billing_sync_job" in "".join(t2_texts)

    req2_msgs = captured_requests[1]["messages"]
    tool_msgs = [m for m in req2_msgs if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert "attached in the user message below" in tool_msgs[0]["content"]
    assert "call load_mcp_resource tool again" not in tool_msgs[0]["content"]
    assert not any(
        "Always call load_mcp_resource" in str(m.get("content", ""))
        for m in req2_msgs
    )
    assert any(
        m.get("role") == "user" and "Resource runbook.md is:" in str(m.get("content", ""))
        for m in req2_msgs
    )

    req3_msgs = captured_requests[2]["messages"]
    assert any(
        "You have a list of MCP resources:" in str(m.get("content", ""))
        for m in req3_msgs
    )

    persisted = await sess_svc.get_session(
        app_name="mcp_res_app", user_id="u1", session_id="s1"
    )
    assert persisted is not None
    persisted_statuses = [
        p.function_response.response.get("status")
        for ev in persisted.events
        for p in (ev.content.parts if ev.content and ev.content.parts else [])
        if p.function_response and p.function_response.name == "load_mcp_resource"
    ]
    assert persisted_statuses
    assert all("temporarily inserted and removed" in s for s in persisted_statuses)

    # Edge cases: text blob conversion & missing resource status rewrite
    tool_inst = wrapped_tools[0]
    req_blob = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="load_mcp_resource",
                            response={"resource_names": ["notes.bin"], "status": "old"},
                        )
                    )
                ],
            )
        ]
    )
    await tool_inst.process_llm_request(
        tool_context=SimpleNamespace(),  # type: ignore[arg-type]
        llm_request=req_blob,
    )
    assert any(
        "blob-text-content" in (p.text or "")
        for c in req_blob.contents
        for p in (c.parts or [])
    )

    req_missing = LlmRequest(
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="load_mcp_resource",
                            response={"resource_names": ["missing.md"], "status": "old"},
                        )
                    )
                ],
            )
        ]
    )
    await tool_inst.process_llm_request(
        tool_context=SimpleNamespace(),  # type: ignore[arg-type]
        llm_request=req_missing,
    )
    assert "none of the requested resources were loaded" in str(
        req_missing.contents[0].parts[0].function_response.response.get("status")
    )
