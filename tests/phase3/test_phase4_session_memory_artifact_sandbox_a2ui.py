"""Phase 4 regression tests: Session, Event Store, Memory, Artifact, Sandbox/Skills/MCP & A2UI."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncGenerator
import unicodedata
from unittest.mock import AsyncMock, MagicMock
import uuid

from ag_ui.core import (
    EventType,
    RunAgentInput,
    TextMessageContentEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from fastapi import FastAPI
from google.adk.agents import LlmAgent
from google.adk.errors._invocation_not_found_error import InvocationNotFoundError
from google.adk.errors._session_persistence_error import SessionPersistenceError
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.errors.already_exists_error import AlreadyExistsError
from google.adk.errors.input_validation_error import InputValidationError
from google.adk.errors.not_found_error import NotFoundError
from google.adk.errors.session_not_found_error import SessionNotFoundError
from google.adk.events.event import Event as ADKEvent
from google.adk.features import FeatureName, is_feature_enabled, override_feature_enabled
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.environment._edit_file_tool import EditFileTool
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime.a2ui_service import (
    SaasA2uiSchemaManager,
    build_a2ui_subagent_tool,
)
from saas_agent.agent_runtime.agent_spec import tree_has_ephemeral_resources
from saas_agent.agent_runtime.artifact_service import (
    FilesystemArtifactBlobStore,
    PostgresArtifactService,
)
from saas_agent.agent_runtime.mcp_skills import (
    AppPostgresSkillRegistry,
    SaasLoadMcpResourceTool,
    build_skill_toolset,
)
from saas_agent.agent_runtime.runner.a2ui_bridge import (
    A2uiStreamBridge,
    prepare_a2ui_run_setup,
)
from saas_agent.agent_runtime.runner.recovery import _RecoveryMixin
from saas_agent.agent_runtime.session_adapter import (
    AppBoundMcpSessionService,
    GuardedSessionServiceProxy,
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.config import Settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import AdkSessionBindingModel, AgentModel, MemoryRecordModel
from saas_agent.event_engine.event_store import RunEventBatchPublisher
from saas_agent.main import create_app
from saas_agent.memory_engine.postgres_memory_service import (
    PostgresMemoryService,
    compute_content_hash,
    compute_semantic_embedding,
    tokenize_hybrid_terms,
)
from saas_agent.sandbox.backends import GenericBaseEnvironmentAdapter, _build_opensandbox_adapter
from saas_agent.sandbox.manager import SandboxManager
from saas_agent.sandbox.policy import SandboxPolicyViolationError, SandboxSecurityPolicy


# ---------------------------------------------------------------------------
# Step 1: Session proxies, AlreadyExistsError, ADK error map, PG-before-Redis
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_session_proxy_user_state_no_retry_append_and_already_exists() -> None:
    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    app_name = format_adk_app_name(app_id, agent_id)
    uid = format_adk_user_id(app_id, user_id)
    sid = "sess-p4"

    sentinel_sess = SimpleNamespace(app_name=app_name, user_id=uid, id=sid)
    delegate = MagicMock()
    delegate.get_user_state = AsyncMock(return_value={"user:lang": "zh"})
    delegate.append_event = AsyncMock(side_effect=ConnectionResetError("drop"))
    delegate.get_session = AsyncMock(side_effect=[None, sentinel_sess])
    delegate.create_session = AsyncMock(side_effect=AlreadyExistsError("dup"))

    mcp_proxy = AppBoundMcpSessionService(
        delegate,
        expected_app_name=app_name,
        expected_user_id=uid,
        retry_base_delay=0.0,
    )
    # 1. _AppScopedSessionProxy.get_user_state normalizes synthetic mcp_user
    assert await mcp_proxy.get_user_state(app_name=app_name, user_id="mcp_user") == {"user:lang": "zh"}
    delegate.get_user_state.assert_awaited_once_with(app_name=app_name, user_id=uid)

    # 2. append_event does NOT retry on disconnect
    with pytest.raises(ConnectionResetError):
        await mcp_proxy.append_event(sentinel_sess, SimpleNamespace(id="e1"))  # type: ignore[arg-type]
    assert delegate.append_event.await_count == 1

    # 3. GuardedSessionServiceProxy.create_session handles AlreadyExistsError idempotently
    guarded = GuardedSessionServiceProxy(
        delegate,
        app_id=app_id,
        expected_app_name=app_name,
        expected_user_id=uid,
        allowed_session_id=sid,
        retry_base_delay=0.0,
    )
    created = await guarded.create_session(app_name=app_name, user_id=uid, session_id=sid)
    assert created is sentinel_sess


@pytest.mark.asyncio
async def test_fastapi_maps_adk_session_and_validation_errors(test_settings: Settings) -> None:
    app: FastAPI = create_app(test_settings)

    @app.get("/_test_err/{kind}")
    async def _raise(kind: str):
        mapping = {
            "already": AlreadyExistsError("dup"),
            "stale": StaleSessionError("stale"),
            "not_found": NotFoundError("missing"),
            "sess_not_found": SessionNotFoundError("no sess"),
            "inv_not_found": InvocationNotFoundError("no inv"),
            "bad_input": InputValidationError("invalid"),
            "persist": SessionPersistenceError("db down"),
        }
        raise mapping[kind]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        assert (await client.get("/_test_err/already")).status_code == 409
        assert (await client.get("/_test_err/stale")).status_code == 409
        assert (await client.get("/_test_err/not_found")).status_code == 404
        assert (await client.get("/_test_err/sess_not_found")).status_code == 404
        assert (await client.get("/_test_err/inv_not_found")).status_code == 404
        assert (await client.get("/_test_err/bad_input")).status_code == 400
        assert (await client.get("/_test_err/persist")).status_code == 503


@pytest.mark.asyncio
async def test_batch_publisher_commits_postgres_before_redis() -> None:
    order: list[str] = []

    class _FakeDbCtx:
        async def __aenter__(self):
            return SimpleNamespace()

        async def __aexit__(self, *_a):
            return None

    class _FailBatchRepo:
        def __init__(self, _s):
            pass

        async def append_outbox_batch(self, **_kw):
            order.append("pg_fail")
            raise RuntimeError("pg down")

    fake_engine = SimpleNamespace(
        _db=SimpleNamespace(session=lambda **_kw: _FakeDbCtx()),
        _push_to_redis_stream=AsyncMock(side_effect=lambda **_kw: (order.append("redis") or "1-0")),
    )
    pub = RunEventBatchPublisher(
        fake_engine,  # type: ignore[arg-type]
        app_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
    )
    from unittest.mock import patch

    with patch("saas_agent.event_engine.event_store.RunRepository", _FailBatchRepo):
        # Buffered non-boundary delta does NOT push to Redis prematurely
        res = await pub.publish(
            event=TextMessageContentEvent(
                type=EventType.TEXT_MESSAGE_CONTENT, message_id="m1", delta="hi"
            )
        )
        assert res.outbox_published is False
        assert order == []

        # On flush failure, Redis XADD is NEVER called
        with pytest.raises(RuntimeError, match="pg down"):
            await pub.flush()
        assert order == ["pg_fail"]


# ---------------------------------------------------------------------------
# Step 2: Memory NFC multilingual tokens & rewind purge
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_memory_unicode_nfc_multilingual_and_rewind_purge() -> None:
    nfc = "café"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    assert compute_content_hash(nfc) == compute_content_hash(nfd)
    assert compute_semantic_embedding(nfc) == compute_semantic_embedding(nfd)

    ja_terms = tokenize_hybrid_terms("東京で寿司を食べる")
    assert "東京" in ja_terms
    assert "寿司" in ja_terms
    ko_terms = tokenize_hybrid_terms("서울 여행 café")
    assert "서울" in ko_terms
    assert "café" in ko_terms

    # Rewind purge deletes memories from rewound invocations and keeps earlier ones
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    keep_row = MemoryRecordModel(
        id=uuid.uuid4(),
        app_id=app_id,
        user_id=user_id,
        source_session_id="s1",
        content="keep",
        content_hash="h1",
        embedding=[],
        metadata_json={"source_invocation_ids": ["inv_1"]},
        created_at=datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
    )
    drop_row = MemoryRecordModel(
        id=uuid.uuid4(),
        app_id=app_id,
        user_id=user_id,
        source_session_id="s1",
        content="drop",
        content_hash="h2",
        embedding=[],
        metadata_json={"source_invocation_ids": ["inv_2"]},
        created_at=datetime(2027, 1, 1, 0, 1, 0, tzinfo=timezone.utc),
    )

    executed_stmts: list[Any] = []

    class _FakeSess:
        async def scalars(self, _stmt):
            return SimpleNamespace(all=lambda: [keep_row, drop_row])

        async def execute(self, stmt):
            executed_stmts.append(stmt)
            return SimpleNamespace(rowcount=1)

    class _FakeCtx:
        async def __aenter__(self):
            return _FakeSess()

        async def __aexit__(self, *_a):
            return None

    svc = PostgresMemoryService(SimpleNamespace(session=lambda **_kw: _FakeCtx()), Settings())  # type: ignore[arg-type]
    deleted = await svc.purge_rewound_session_memories(
        app_id=app_id,
        user_id=user_id,
        source_session_id="s1",
        rewound_invocation_ids={"inv_2"},
    )
    assert deleted == 1
    assert len(executed_stmts) == 1

    # _RecoveryMixin.rewind_session_async calls purge_rewound_session_memories
    rec = _RecoveryMixin()
    purge_mock = AsyncMock(return_value=1)
    rec._memory_service = SimpleNamespace(purge_rewound_session_memories=purge_mock)
    rec._artifact_service = None
    aid = uuid.uuid4()
    uid = uuid.uuid4()
    binding = AdkSessionBindingModel(
        id=uuid.uuid4(),
        app_id=aid,
        user_id=uid,
        conversation_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        adk_app_name=format_adk_app_name(aid, uuid.uuid4()),
        adk_user_id=format_adk_user_id(aid, uid),
        adk_session_id="s-rw",
    )
    ev1 = ADKEvent(invocation_id="inv_1", author="user", timestamp=10.0)
    ev2 = ADKEvent(invocation_id="inv_2", author="user", timestamp=20.0)
    proxy_stub = SimpleNamespace(get_session=AsyncMock(return_value=SimpleNamespace(events=[ev1, ev2])))
    rec._session_adapter = SimpleNamespace(build_guarded_proxy=lambda _b: proxy_stub)
    from unittest.mock import patch

    fake_runner = SimpleNamespace(rewind_async=AsyncMock(), close=AsyncMock())
    with patch("saas_agent.agent_runtime.runner.recovery.Runner", return_value=fake_runner):
        await rec.rewind_session_async(
            agent_model=AgentModel(id=binding.agent_id, app_id=aid, slug="a", name="a", model_provider="mock", model_name="mock"),
            session_binding=binding,
            rewind_before_invocation_id="inv_2",
        )
    purge_mock.assert_awaited_once()
    assert purge_mock.await_args.kwargs["rewound_invocation_ids"] == {"inv_2"}


# ---------------------------------------------------------------------------
# Step 3: Artifact display_name & non-IntegrityError orphan cleanup
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_artifact_display_name_and_orphan_blob_cleanup(tmp_path: Path) -> None:
    store = FilesystemArtifactBlobStore(tmp_path)
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    app_name = format_adk_app_name(app_id, uuid.uuid4())
    uid = format_adk_user_id(app_id, user_id)

    stored_row: dict[str, Any] = {}

    class _FakeDbSess:
        bind = None

        async def scalar(self, _stmt):
            return stored_row.get("row")

        def add(self, row):
            stored_row["row"] = row

        async def flush(self):
            return None

    class _FakeDbCtx:
        async def __aenter__(self):
            return _FakeDbSess()

        async def __aexit__(self, *_a):
            return None

    art_svc = PostgresArtifactService(SimpleNamespace(session=lambda **_kw: _FakeDbCtx()), blob_store=store)  # type: ignore[arg-type]
    part = types.Part(
        inline_data=types.Blob(data=b"abc", mime_type="text/plain", display_name="report.txt")
    )
    ver = await art_svc.save_artifact(
        app_name=app_name, user_id=uid, filename="report.txt", artifact=part, session_id="s1"
    )
    assert ver == 0
    loaded = await art_svc.load_artifact(app_name=app_name, user_id=uid, filename="report.txt", session_id="s1")
    assert loaded is not None and loaded.inline_data is not None
    assert loaded.inline_data.display_name == "report.txt"

    # Non-IntegrityError DB failure cleans up uploaded blob
    class _FailFlushSess:
        bind = None

        async def scalar(self, _stmt):
            return None

        def add(self, _row):
            return None

        async def flush(self):
            raise RuntimeError("db disk full")

    class _FailDbCtx:
        async def __aenter__(self):
            return _FailFlushSess()

        async def __aexit__(self, *_a):
            return None

    art_fail = PostgresArtifactService(SimpleNamespace(session=lambda **_kw: _FailDbCtx()), blob_store=store)  # type: ignore[arg-type]
    store.delete_bytes = AsyncMock(wraps=store.delete_bytes)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="db disk full"):
        await art_fail.save_artifact(
            app_name=app_name, user_id=uid, filename="orphan.bin", artifact=types.Part(inline_data=types.Blob(data=b"z", mime_type="application/octet-stream")), session_id="s1"
        )
    assert store.delete_bytes.await_count == 1


# ---------------------------------------------------------------------------
# Step 4: Sandbox, Skills & MCP resource tool
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_skills_lifecycle_cache_mcp_prefix_and_sandbox_fixes() -> None:
    # 1. tree_has_ephemeral_resources detects skill_registry
    am = AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug="sk",
        name="sk",
        model_provider="mock",
        model_name="mock",
        config={"skill_registry": {"type": "app_postgres"}},
    )
    assert tree_has_ephemeral_resources(am) is True

    # 2. build_skill_toolset enables FeatureName.SKILL_LIFECYCLE when lifecycle_config is supplied
    prev = is_feature_enabled(FeatureName.SKILL_LIFECYCLE)
    try:
        override_feature_enabled(FeatureName.SKILL_LIFECYCLE, False)
        ts = build_skill_toolset(
            [{"name": "demo-skill", "description": "d", "instructions": "do"}],
            lifecycle_config={"default_mode": "bounded"},
        )
        assert ts is not None
        assert is_feature_enabled(FeatureName.SKILL_LIFECYCLE) is True
    finally:
        override_feature_enabled(FeatureName.SKILL_LIFECYCLE, prev)

    # 3. AppPostgresSkillRegistry caches entries within TTL and supports invalidate()
    db_calls = 0

    class _FakeDbCtx:
        async def __aenter__(self):
            nonlocal db_calls
            db_calls += 1
            return SimpleNamespace()

        async def __aexit__(self, *_a):
            return None

    from unittest.mock import patch

    fake_tool_repo = SimpleNamespace(list_tools=AsyncMock(return_value=[]))
    reg = AppPostgresSkillRegistry(
        app_id=uuid.uuid4(),
        db_manager=SimpleNamespace(session=lambda **_kw: _FakeDbCtx()),
        cache_ttl_seconds=60.0,
    )
    with patch("saas_agent.domain.repositories.ToolRepository", return_value=fake_tool_repo):
        await reg.search_skills(query="*")
        await reg.search_skills(query="*")
        assert db_calls == 1
        reg.invalidate()
        await reg.search_skills(query="*")
        assert db_calls == 2

    # 4. SaasLoadMcpResourceTool preserves tool_name_prefix & uses _append_dynamic_instructions
    fake_mcp_ts = SimpleNamespace(
        tool_name_prefix="docs",
        list_resources=AsyncMock(return_value=["res://guide"]),
        read_resource=AsyncMock(return_value=[]),
    )
    res_tool = SaasLoadMcpResourceTool(mcp_toolset=fake_mcp_ts)  # type: ignore[arg-type]
    assert res_tool.name == "docs_load_mcp_resource"
    req = LlmRequest(contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])])
    await res_tool.process_llm_request(tool_context=SimpleNamespace(), llm_request=req)  # type: ignore[arg-type]
    assert any("docs_load_mcp_resource" in txt for txt in req._dynamic_instructions)

    # 5. SandboxPolicyViolationError is both PermissionDeniedError and ValueError (EditFileTool catches it)
    policy = SandboxSecurityPolicy(restrict_to_working_dir=True)
    with pytest.raises(PermissionDeniedError):
        policy.validate_file_path("../../etc/passwd", working_dir="/workspace")
    with pytest.raises(ValueError):
        policy.validate_file_path("../../etc/passwd", working_dir="/workspace")

    from google.adk.environment import EnvironmentScope

    class _PolicyEnv:
        scope = EnvironmentScope.SHARED
        is_initialized = True

        async def initialize(self, *, ctx=None):
            return None

        async def read_file(self, path, *, ctx=None):
            policy.validate_file_path(path, working_dir="/workspace")
            return b""

        async def write_file(self, path, data, *, ctx=None):
            return None

    edit_tool = EditFileTool(_PolicyEnv())  # type: ignore[arg-type]
    edit_res = await edit_tool.run_async(
        args={"path": "../../etc/passwd", "old_string": "a", "new_string": "b"},
        tool_context=SimpleNamespace(),  # type: ignore[arg-type]
    )
    assert isinstance(edit_res, dict) and "error" in edit_res

    # 6. GenericBaseEnvironmentAdapter falls back to Daytona /workspaces and reads _sandbox.id
    fake_daytona_env = SimpleNamespace(working_dir=None, _sandbox=SimpleNamespace(id="dy-123"), is_initialized=True)
    dy_adapter = GenericBaseEnvironmentAdapter(backend_type="daytona", environment=fake_daytona_env)  # type: ignore[arg-type]
    assert dy_adapter.working_dir == Path("/workspaces")
    assert dy_adapter.external_sandbox_id == "dy-123"

    # 7. _build_opensandbox_adapter passes ONLY sandbox_id on attach
    captured_osbx: dict[str, Any] = {}

    class _FakeOpenSandboxEnv:
        def __init__(self, **kwargs: Any) -> None:
            captured_osbx.update(kwargs)

    fake_osbx_mod = SimpleNamespace(OpenSandboxEnvironment=_FakeOpenSandboxEnv)
    import sys

    with patch.dict(sys.modules, {"google.adk.integrations.opensandbox._opensandbox_environment": fake_osbx_mod}):
        _build_opensandbox_adapter(env_spec={"sandbox_id": "osbx-9", "image": "ignored"}, policy=policy)
    assert captured_osbx == {"sandbox_id": "osbx-9"}


# ---------------------------------------------------------------------------
# Step 5: A2UI emit-after-validate, drop invalid ops, injectA2UITool guard
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a2ui_emit_after_validate_drop_invalid_and_inject_guard() -> None:
    class _SeqLlm(BaseLlm):
        model: str = "seq"
        idx: int = 0

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            i = self.idx
            self.idx += 1
            if i == 0:
                bad_args = {"surfaceId": "main", "components": [{"id": "root", "component": "NoSuchWidget"}]}
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_function_call(name="render_a2ui", args=bad_args)],
                    )
                )
            else:
                good_args = {"surfaceId": "main", "components": [{"id": "root", "component": "Text", "text": "ok"}]}
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_function_call(name="render_a2ui", args=good_args)],
                    )
                )

    mgr = SaasA2uiSchemaManager(catalog="universal", protocol_version="1.0")
    q: asyncio.Queue[Any] = asyncio.Queue()
    tool = build_a2ui_subagent_tool(model=_SeqLlm(), schema_manager=mgr, max_attempts=2).for_run(q)
    ctx = SimpleNamespace(session=SimpleNamespace(events=[], state={}), state={}, function_call_id="fc_a2ui_1")
    res = await tool.run_async(args={"intent": "create"}, tool_context=ctx)
    assert "a2ui_operations" in res

    drained: list[Any] = []
    while not q.empty():
        drained.append(q.get_nowait())
    starts = [e for e in drained if isinstance(e, ToolCallStartEvent) and e.tool_call_name == "render_a2ui"]
    assert len(starts) == 1
    assert starts[0].tool_call_id == "a2ui-render-fc_a2ui_1"
    args_evts = [e for e in drained if isinstance(e, ToolCallArgsEvent)]
    assert len(args_evts) == 1 and "NoSuchWidget" not in args_evts[0].delta

    # A2uiStreamBridge.maybe_emit_from_event drops invalid operations
    bridge = A2uiStreamBridge(settings=Settings(environment="development"), schema_manager=mgr, a2ui_mode="tool")
    bad_ev = ToolCallResultEvent(
        type=EventType.TOOL_CALL_RESULT,
        message_id="tm1",
        tool_call_id="tc1",
        content='{"a2ui_operations": [{"version": "v1.0", "createSurface": {"surfaceId": "s1", "catalogId": "bad"}}]}',
    )
    assert bridge.maybe_emit_from_event(bad_ev, None, lambda e, _s: e) == []

    # prepare_a2ui_run_setup ignores injectA2UITool when agent explicitly sets a2ui.enabled=False
    root_ag = LlmAgent(name="r", model=_SeqLlm(), instruction="i")
    ri = RunAgentInput(
        thread_id="t1",
        run_id="r1",
        state={},
        messages=[],
        tools=[],
        context=[],
        forwarded_props={"injectA2UITool": True},
    )
    setup_off = prepare_a2ui_run_setup(
        agent_cfg={"a2ui": {"enabled": False}},
        run_input=ri,
        root_agent=root_ag,
        settings=Settings(environment="development"),
    )
    assert setup_off.inject_a2ui_tool is None

    # When enabled, forwards budget overrides (e.g. max_attempts=1)
    setup_on = prepare_a2ui_run_setup(
        agent_cfg={"a2ui": {"enabled": True, "max_attempts": 1, "max_calls_per_run": 1}},
        run_input=ri,
        root_agent=root_ag,
        settings=Settings(environment="development"),
    )
    assert setup_on.inject_a2ui_tool is not None
    assert setup_on.inject_a2ui_tool._max_calls_per_run == 1
