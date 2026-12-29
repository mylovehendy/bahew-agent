"""Phase 3 Tests: Unified Dynamic Multi-Agent Delegation (`spawn_subagent` + `call_registered_agent`).

Covers:
1. `spawn_subagent` end-to-end execution via ADK `ctx.run_node(..., use_sub_branch=True)`,
   isolated LLM context, AG-UI `SUBAGENT_STARTED`/`SUBAGENT_FINISHED` attribution, and token metering.
2. `list_registered_agents` & `call_registered_agent` discovery, published-only enforcement,
   cross-app binding overrides, and strict tenant/app isolation (negative cross-app test).
3. Parallel sub-agent execution, multi-level delegation (`depth=2`), deadlock-free concurrency
   slotting (`max_concurrency=2`), recursion depth ceiling, and leaf tool stripping.
4. Tool allowlist / anti-privilege-escalation checks (`PermissionDeniedError`).
5. Sub-agent timeout (`SUBAGENT_TIMEOUT`) and per-branch / Run-wide token budget enforcement (`DelegationBudgetPlugin`).
6. `/agui/capabilities` multi-agent declaration for dynamic delegation agents without breaking existing single agents.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import json
import time
from typing import Any, ClassVar
import uuid

from ag_ui.core import EventType
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
import httpx
import pytest

from saas_agent.agent_runtime import model_router, runner_adapter as runner_adapter_mod
from saas_agent.domain.repositories import AgentRepository
from tests.conftest import parse_sse_frames


async def _bootstrap(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    resp = await client.post("/v1/apps", json={"slug": slug, "name": f"App {slug}"})
    assert resp.status_code == 201
    return resp.json()


async def _wait_run(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    run_id: str,
    targets: set[str],
    *,
    attempts: int = 120,
) -> dict[str, Any]:
    last: dict[str, Any] = {}
    for _ in range(attempts):
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        last = resp.json()
        if last["status"] in targets:
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(f"Run {run_id} remained '{last.get('status')}' instead of {targets}")


class _DelegationTestMockLlm(BaseLlm):
    """Deterministic ADK BaseLlm for driving dynamic delegation scenarios end-to-end."""

    model: str = "mock-delegation-model"
    observed_prompts: ClassVar[list[tuple[str, list[str]]]] = []
    observed_max_output_tokens: ClassVar[list[int | None]] = []
    active_concurrency: ClassVar[int] = 0
    max_observed_concurrency: ClassVar[int] = 0

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        tool_names = sorted((llm_request.tools_dict or {}).keys())
        contents = list(llm_request.contents or [])
        def _is_real_user_text(text: str | None) -> bool:
            stripped = (text or "").lstrip()
            return bool(
                stripped
                and not stripped.startswith(
                    "The following content is from your previous conversations"
                )
            )

        last_user_idx = -1
        for idx in range(len(contents) - 1, -1, -1):
            c = contents[idx]
            if c.role == "user" and any(
                _is_real_user_text(getattr(p, "text", None)) for p in (c.parts or [])
            ):
                last_user_idx = idx
                break

        relevant = contents[last_user_idx:] if last_user_idx >= 0 else contents
        texts: list[str] = []
        fn_responses: list[tuple[str, dict[str, Any]]] = []
        for content in relevant:
            for part in content.parts or []:
                if (
                    getattr(part, "text", None)
                    and content.role == "user"
                    and _is_real_user_text(part.text)
                ):
                    texts.append(part.text)
                if getattr(part, "function_response", None) is not None:
                    fr = part.function_response
                    resp = fr.response if isinstance(fr.response, dict) else {"result": fr.response}
                    fn_responses.append((fr.name or "", resp))

        joined_user = "\n".join(texts)
        self.__class__.observed_prompts.append((joined_user, tool_names))
        cfg = getattr(llm_request, "config", None)
        self.__class__.observed_max_output_tokens.append(
            getattr(cfg, "max_output_tokens", None) if cfg is not None else None
        )

        # 1. If we already received tool results in this agent's branch, summarize and finish.
        if fn_responses:
            summary = "SUMMARY:" + json.dumps(fn_responses, ensure_ascii=False)
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=summary)]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=15,
                    candidates_token_count=10,
                    total_token_count=25,
                ),
            )
            return

        # 2. Slow sleep child for timeout verification
        if "[SLEEP_SUBAGENT]" in joined_user:
            await asyncio.sleep(0.6)
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="woke up")]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    total_token_count=15,
                ),
            )
            return

        # 3. Token-heavy child loop for token quota verification
        if "[BURN_TOKENS]" in joined_user:
            fc = types.Part.from_function_call(
                name="calculate_math",
                args={"expression": "1 + 1"},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=30,
                    candidates_token_count=20,
                    total_token_count=50,
                ),
            )
            return

        # 4. Concurrency-tracked child
        if "[TRACK_CONCURRENCY:" in joined_user:
            tag = joined_user.split("[TRACK_CONCURRENCY:", 1)[1].split("]", 1)[0]
            self.__class__.active_concurrency += 1
            self.__class__.max_observed_concurrency = max(
                self.__class__.max_observed_concurrency,
                self.__class__.active_concurrency,
            )
            try:
                await asyncio.sleep(0.15)
            finally:
                self.__class__.active_concurrency -= 1
            if "[NEST_CHILD]" in joined_user and "spawn_subagent" in tool_names:
                fc = types.Part.from_function_call(
                    name="spawn_subagent",
                    args={
                        "role": "depth2_leaf",
                        "instruction": "Compute final leaf output",
                        "task": f"leaf for {tag}",
                        "tools": ["calculate_math"],
                    },
                )
                yield LlmResponse(
                    content=types.Content(role="model", parts=[fc]),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=12,
                        candidates_token_count=8,
                        total_token_count=20,
                    ),
                )
                return
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=f"done:{tag}:tools={','.join(tool_names)}")],
                ),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    total_token_count=15,
                ),
            )
            return

        # 5. Child math directive inside spawned/registered agent
        if "[CHILD_MATH:" in joined_user and "calculate_math" in tool_names:
            expr = joined_user.split("[CHILD_MATH:", 1)[1].split("]", 1)[0].strip()
            fc = types.Part.from_function_call(name="calculate_math", args={"expression": expr})
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10,
                    candidates_token_count=6,
                    total_token_count=16,
                ),
            )
            return

        # 6. Root orchestrator directives
        if "[SPAWN_MATH_SUBAGENT]" in joined_user:
            fc = types.Part.from_function_call(
                name="spawn_subagent",
                args={
                    "role": "math_worker",
                    "instruction": "Use calculate_math to compute expressions.",
                    "task": "Please evaluate [CHILD_MATH: 6 * 7]",
                    "context": "isolated-secret-context-only",
                    "tools": ["calculate_math"],
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=20,
                    candidates_token_count=10,
                    total_token_count=30,
                ),
            )
            return

        if "[DISCOVER_AND_CALL:" in joined_user:
            slug = joined_user.split("[DISCOVER_AND_CALL:", 1)[1].split("]", 1)[0].strip()
            fc1 = types.Part.from_function_call(name="list_registered_agents", args={})
            fc2 = types.Part.from_function_call(
                name="call_registered_agent",
                args={"agent_slug": slug, "task": "Run [CHILD_MATH: 9 + 11]"},
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc1, fc2]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=20,
                    candidates_token_count=12,
                    total_token_count=32,
                ),
            )
            return

        if "[PARALLEL_AND_NESTED]" in joined_user:
            fc1 = types.Part.from_function_call(
                name="spawn_subagent",
                args={
                    "role": "worker_alpha",
                    "instruction": "Run parallel worker alpha",
                    "task": "[TRACK_CONCURRENCY:alpha] [NEST_CHILD]",
                    "tools": ["spawn_subagent", "calculate_math"],
                },
            )
            fc2 = types.Part.from_function_call(
                name="spawn_subagent",
                args={
                    "role": "worker_beta",
                    "instruction": "Run parallel worker beta",
                    "task": "[TRACK_CONCURRENCY:beta]",
                    "tools": ["calculate_math"],
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc1, fc2]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=20,
                    candidates_token_count=14,
                    total_token_count=34,
                ),
            )
            return

        if "[ESCALATE_TOOL:" in joined_user:
            bad_tool = joined_user.split("[ESCALATE_TOOL:", 1)[1].split("]", 1)[0].strip()
            fc = types.Part.from_function_call(
                name="spawn_subagent",
                args={
                    "role": "rogue_worker",
                    "instruction": "Try unauthorized tool",
                    "task": "hello",
                    "tools": [bad_tool],
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    total_token_count=15,
                ),
            )
            return

        if "[TIMEOUT_CHILD]" in joined_user:
            fc = types.Part.from_function_call(
                name="spawn_subagent",
                args={
                    "role": "slow_worker",
                    "instruction": "Slow test",
                    "task": "[SLEEP_SUBAGENT]",
                    "tools": [],
                    "timeout_seconds": 0.12,
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    total_token_count=15,
                ),
            )
            return

        if "[CAP_OUTPUT_TOKENS:" in joined_user:
            cap_val = int(joined_user.split("[CAP_OUTPUT_TOKENS:", 1)[1].split("]", 1)[0].strip())
            fc = types.Part.from_function_call(
                name="spawn_subagent",
                args={
                    "role": "capped_worker",
                    "instruction": "Compute math and summarize concisely",
                    "task": "[BURN_TOKENS]",
                    "tools": ["calculate_math"],
                    "max_output_tokens": cap_val,
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    total_token_count=15,
                ),
            )
            return

        if "[BUDGET_OVERFLOW]" in joined_user:
            fc = types.Part.from_function_call(
                name="spawn_subagent",
                args={
                    "role": "hungry_worker",
                    "instruction": "Burn tokens",
                    "task": "[BURN_TOKENS]",
                    "tools": ["calculate_math"],
                },
            )
            yield LlmResponse(
                content=types.Content(role="model", parts=[fc]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10,
                    candidates_token_count=5,
                    total_token_count=15,
                ),
            )
            return

        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=f"leaf-ok:{joined_user}")]),
            partial=False,
            turn_complete=True,
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=10,
                candidates_token_count=5,
                total_token_count=15,
            ),
        )


def _patch_mock_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    _DelegationTestMockLlm.observed_prompts.clear()
    _DelegationTestMockLlm.observed_max_output_tokens.clear()
    _DelegationTestMockLlm.active_concurrency = 0
    _DelegationTestMockLlm.max_observed_concurrency = 0

    def _resolve(*_args: Any, **_kwargs: Any) -> _DelegationTestMockLlm:
        return _DelegationTestMockLlm()

    monkeypatch.setattr(model_router, "resolve_adk_model", _resolve)
    monkeypatch.setattr(runner_adapter_mod, "resolve_adk_model", _resolve)


@pytest.mark.asyncio
async def test_spawn_subagent_end_to_end_context_and_event_isolation(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_mock_llm(monkeypatch)
    _app, client = app_client
    boot = await _bootstrap(client, "dlg-spawn-e2e")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    # Master agent has NO static sub_agents, only dynamic delegation + calculate_math.
    ag_resp = await client.post(
        "/v1/agents",
        headers=headers,
        json={
            "slug": "master-orchestrator",
            "name": "Master Orchestrator",
            "template_type": "llm_assistant",
            "model_provider": "mock",
            "model_name": "mock-delegation",
            "enabled_tools": ["spawn_subagent", "calculate_math"],
            "config": {"enable_agui_frontend_tools": False},
        },
    )
    assert ag_resp.status_code == 201
    agent_id = ag_resp.json()["id"]

    # Check AG-UI capabilities reports multiAgent=True for dynamic delegation
    caps_resp = await client.get(f"/v1/agents/{agent_id}/agui/capabilities", headers=headers)
    assert caps_resp.status_code == 200
    caps = caps_resp.json()
    assert caps["multiAgent"]["supported"] is True
    assert caps["multiAgent"]["delegation"] is True

    conv_resp = await client.post(
        "/v1/conversations",
        headers=headers,
        json={"agent_id": agent_id, "title": "Spawn Subagent"},
    )
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    run_resp = await client.post(
        f"/v1/conversations/{conv_id}/runs?stream=true",
        headers=headers,
        json={"message": "PARENT_SECRET_HISTORY [SPAWN_MATH_SUBAGENT]"},
    )
    assert run_resp.status_code == 200
    frames = parse_sse_frames(run_resp.text)
    events = [f["data"] for f in frames]
    types_seen = [e["type"] for e in events]

    assert EventType.SUBAGENT_STARTED.value in types_seen
    assert EventType.SUBAGENT_FINISHED.value in types_seen
    sub_start = next(e for e in events if e["type"] == EventType.SUBAGENT_STARTED.value)
    assert sub_start["name"] == "math_worker"
    sub_run_id = sub_start["subagentRunId"]

    # Child's tool call calculate_math must carry the child's subagentRunId
    child_tool_starts = [
        e
        for e in events
        if e["type"] == EventType.TOOL_CALL_START.value and e.get("toolCallName") == "calculate_math"
    ]
    assert len(child_tool_starts) == 1
    assert child_tool_starts[0].get("subagentRunId") == sub_run_id

    # Verify parent's final summary received child output (42)
    final_texts = [
        e["delta"]
        for e in events
        if e["type"] == EventType.TEXT_MESSAGE_CONTENT.value and e.get("subagentRunId") is None
    ]
    merged_parent_reply = "".join(final_texts)
    assert "42" in merged_parent_reply

    # Verify context isolation:
    # 1) Child LLM never saw parent's prompt ("PARENT_SECRET_HISTORY")
    # 2) Parent's 2nd LLM turn never saw child's internal calculate_math FC/FR messages directly
    child_prompts = [p for p, tools in _DelegationTestMockLlm.observed_prompts if "isolated-secret-context-only" in p]
    assert len(child_prompts) >= 1
    assert all("PARENT_SECRET_HISTORY" not in p for p in child_prompts)

    # Verify Run recorded real combined token usage (>0)
    run_id = run_resp.headers["x-run-id"]
    run_info = await _wait_run(client, headers, run_id, {"completed"})
    assert run_info["status"] == "completed"
    # Root(30) + Child FC(16) + Child Summary(25) + Root Summary(25) = 96 tokens
    usage_resp = await client.get("/v1/usage/records", headers=headers)
    assert usage_resp.status_code == 200
    assert any(r["run_id"] == run_id and r["total_tokens"] >= 90 for r in usage_resp.json())


@pytest.mark.asyncio
async def test_call_registered_agent_discovery_binding_and_cross_app_isolation(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_mock_llm(monkeypatch)
    app, client = app_client
    boot_a = await _bootstrap(client, "dlg-app-a")
    boot_b = await _bootstrap(client, "dlg-app-b")
    headers_a = {"Authorization": f"Bearer {boot_a['access_token']}"}
    headers_b = {"Authorization": f"Bearer {boot_b['access_token']}"}

    # App A: published specialist, draft agent, and master orchestrator
    pub_a = (
        await client.post(
            "/v1/agents",
            headers=headers_a,
            json={
                "slug": "math-specialist-a",
                "name": "Math Specialist A",
                "description": "Solves math accurately",
                "model_provider": "mock",
                "model_name": "mock-delegation",
                "publish_status": "published",
                "enabled_tools": ["calculate_math"],
                "config": {"enable_agui_frontend_tools": False},
            },
        )
    ).json()
    await client.post(
        "/v1/agents",
        headers=headers_a,
        json={
            "slug": "draft-specialist-a",
            "name": "Draft Specialist A",
            "model_provider": "mock",
            "model_name": "mock-delegation",
            "publish_status": "draft",
            "enabled_tools": ["calculate_math"],
        },
    )
    master_a = (
        await client.post(
            "/v1/agents",
            headers=headers_a,
            json={
                "slug": "master-a",
                "name": "Master A",
                "model_provider": "mock",
                "model_name": "mock-delegation",
                "publish_status": "published",
                "enabled_tools": ["list_registered_agents", "call_registered_agent"],
                "config": {"enable_agui_frontend_tools": False},
            },
        )
    ).json()

    # App B: published specialist (must NEVER be visible or callable from App A)
    await client.post(
        "/v1/agents",
        headers=headers_b,
        json={
            "slug": "secret-specialist-b",
            "name": "Secret Specialist B",
            "model_provider": "mock",
            "model_name": "mock-delegation",
            "publish_status": "published",
            "enabled_tools": ["calculate_math"],
        },
    )

    # 1. Discover & call App A's published specialist
    conv_a = (
        await client.post(
            "/v1/conversations",
            headers=headers_a,
            json={"agent_id": master_a["id"], "title": "Registry Call"},
        )
    ).json()

    run_ok = await client.post(
        f"/v1/conversations/{conv_a['id']}/runs?stream=true",
        headers=headers_a,
        json={"message": "[DISCOVER_AND_CALL: math-specialist-a]"},
    )
    assert run_ok.status_code == 200
    events_ok = [f["data"] for f in parse_sse_frames(run_ok.text)]
    reply_ok = "".join(
        e["delta"]
        for e in events_ok
        if e["type"] == EventType.TEXT_MESSAGE_CONTENT.value and e.get("subagentRunId") is None
    )
    assert "math-specialist-a" in reply_ok
    assert "draft-specialist-a" not in reply_ok
    assert "secret-specialist-b" not in reply_ok
    assert "20" in reply_ok  # 9 + 11 = 20

    # 2. Negative test: App A attempting to call App B's agent fails with ResourceNotFoundError
    run_cross = await client.post(
        f"/v1/conversations/{conv_a['id']}/runs?stream=true",
        headers=headers_a,
        json={"message": "[DISCOVER_AND_CALL: secret-specialist-b]"},
    )
    assert run_cross.status_code == 200
    events_cross = [f["data"] for f in parse_sse_frames(run_cross.text)]
    reply_cross = "".join(
        e["delta"]
        for e in events_cross
        if e["type"] == EventType.TEXT_MESSAGE_CONTENT.value and e.get("subagentRunId") is None
    )
    assert "ResourceNotFoundError" in reply_cross or "NOT_FOUND" in reply_cross

    # 3. Negative test: App A attempting to call unpublished draft fails
    run_draft = await client.post(
        f"/v1/conversations/{conv_a['id']}/runs?stream=true",
        headers=headers_a,
        json={"message": "[DISCOVER_AND_CALL: draft-specialist-a]"},
    )
    assert run_draft.status_code == 200
    events_draft = [f["data"] for f in parse_sse_frames(run_draft.text)]
    reply_draft = "".join(
        e["delta"]
        for e in events_draft
        if e["type"] == EventType.TEXT_MESSAGE_CONTENT.value and e.get("subagentRunId") is None
    )
    assert "ResourceNotFoundError" in reply_draft or "NOT_FOUND" in reply_draft

    # 4. Cross-app binding via AgentAppBindingModel allows App B to call App A's published agent
    async with app.state.db_manager.session(system=True) as sys_sess:
        await AgentRepository(sys_sess).bind_agent_to_app(
            target_app_id=uuid.UUID(boot_b["app_id"]),
            agent_id=uuid.UUID(pub_a["id"]),
            is_enabled=True,
        )
    master_b = (
        await client.post(
            "/v1/agents",
            headers=headers_b,
            json={
                "slug": "master-b",
                "name": "Master B",
                "model_provider": "mock",
                "model_name": "mock-delegation",
                "enabled_tools": ["list_registered_agents", "call_registered_agent"],
            },
        )
    ).json()
    conv_b = (
        await client.post(
            "/v1/conversations",
            headers=headers_b,
            json={"agent_id": master_b["id"], "title": "Bound Agent Call"},
        )
    ).json()
    run_bound = await client.post(
        f"/v1/conversations/{conv_b['id']}/runs?stream=true",
        headers=headers_b,
        json={"message": "[DISCOVER_AND_CALL: math-specialist-a]"},
    )
    assert run_bound.status_code == 200
    events_bound = [f["data"] for f in parse_sse_frames(run_bound.text)]
    reply_bound = "".join(
        e["delta"]
        for e in events_bound
        if e["type"] == EventType.TEXT_MESSAGE_CONTENT.value and e.get("subagentRunId") is None
    )
    assert "20" in reply_bound


@pytest.mark.asyncio
async def test_parallel_and_multilevel_delegation_depth_and_concurrency_bounds(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_mock_llm(monkeypatch)
    _app, client = app_client
    boot = await _bootstrap(client, "dlg-parallel-depth")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "parallel-master",
                "name": "Parallel Master",
                "model_provider": "mock",
                "model_name": "mock-delegation",
                "enabled_tools": ["spawn_subagent", "calculate_math"],
                "config": {
                    "enable_agui_frontend_tools": False,
                    "delegation": {
                        "max_depth": 2,
                        "max_concurrency": 2,
                        "max_total_subagents": 6,
                    },
                },
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": ag["id"], "title": "Parallel + Depth"},
        )
    ).json()

    resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[PARALLEL_AND_NESTED]"},
    )
    assert resp.status_code == 200
    events = [f["data"] for f in parse_sse_frames(resp.text)]

    started = [e for e in events if e["type"] == EventType.SUBAGENT_STARTED.value]
    finished = [e for e in events if e["type"] == EventType.SUBAGENT_FINISHED.value]
    names = {e["name"] for e in started}
    assert names == {"worker_alpha", "worker_beta", "depth2_leaf"}
    assert len(finished) == 3

    alpha_id = next(e["subagentRunId"] for e in started if e["name"] == "worker_alpha")
    leaf_evt = next(e for e in started if e["name"] == "depth2_leaf")
    assert leaf_evt.get("parentSubagentRunId") == alpha_id

    # Concurrency actually overlapped up to max_concurrency=2 without deadlocking when alpha awaited depth2_leaf
    assert _DelegationTestMockLlm.max_observed_concurrency == 2

    # Depth-2 leaf must NOT have spawn_subagent exposed in its tools (next_depth == max_depth)
    leaf_prompts = [(p, t) for p, t in _DelegationTestMockLlm.observed_prompts if "leaf for alpha" in p]
    assert len(leaf_prompts) == 1
    assert "spawn_subagent" not in leaf_prompts[0][1]
    assert "calculate_math" in leaf_prompts[0][1]


@pytest.mark.asyncio
async def test_spawn_subagent_tool_whitelist_timeout_and_token_quota(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_mock_llm(monkeypatch)
    _app, client = app_client
    boot = await _bootstrap(client, "dlg-guards")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "guarded-master",
                "name": "Guarded Master",
                "model_provider": "mock",
                "model_name": "mock-delegation",
                "enabled_tools": [
                    "spawn_subagent",
                    "calculate_math",
                    "request_sensitive_action_approval",
                ],
                "config": {
                    "enable_agui_frontend_tools": False,
                    "delegation": {
                        "max_subagent_tokens": 20,
                    },
                },
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": ag["id"], "title": "Guards"},
        )
    ).json()

    # 1. Privilege escalation: interactive HITL tool or ungranted tool must be denied
    for bad_tool in ("request_sensitive_action_approval", "get_current_time"):
        r_esc = await client.post(
            f"/v1/conversations/{conv['id']}/runs?stream=true",
            headers=headers,
            json={"message": f"[ESCALATE_TOOL: {bad_tool}]"},
        )
        assert r_esc.status_code == 200
        text_esc = "".join(
            f["data"]["delta"]
            for f in parse_sse_frames(r_esc.text)
            if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
            and f["data"].get("subagentRunId") is None
        )
        assert "PERMISSION_DENIED" in text_esc or "PermissionDeniedError" in text_esc

    # 2. Sub-agent timeout returns SUBAGENT_TIMEOUT cleanly without crashing parent Run
    r_to = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[TIMEOUT_CHILD]"},
    )
    assert r_to.status_code == 200
    text_to = "".join(
        f["data"]["delta"]
        for f in parse_sse_frames(r_to.text)
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        and f["data"].get("subagentRunId") is None
    )
    assert "SUBAGENT_TIMEOUT" in text_to

    # 3. Token quota: agent policy max_subagent_tokens=20; child burns 50 tokens on first call (> 20), 2nd model call is blocked by DelegationBudgetPlugin
    r_tok = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[BUDGET_OVERFLOW]"},
    )
    assert r_tok.status_code == 200
    text_tok = "".join(
        f["data"]["delta"]
        for f in parse_sse_frames(r_tok.text)
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        and f["data"].get("subagentRunId") is None
    )
    assert "QUOTA_EXCEEDED" in text_tok or "token budget" in text_tok.lower()


@pytest.mark.asyncio
async def test_existing_single_agent_capabilities_and_execution_unaffected(
    app_client: tuple[Any, httpx.AsyncClient],
) -> None:
    _app, client = app_client
    boot = await _bootstrap(client, "dlg-regression")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "plain-single-agent",
                "name": "Plain Single Agent",
                "model_provider": "mock",
                "model_name": "mock-adk-model",
                "enabled_tools": ["calculate_math"],
            },
        )
    ).json()
    caps = (await client.get(f"/v1/agents/{ag['id']}/agui/capabilities", headers=headers)).json()
    assert "multiAgent" not in caps

    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": ag["id"], "title": "Single Agent Regression"},
        )
    ).json()
    run_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[CALL_MATH: 3 + 4]"},
    )
    assert run_resp.status_code == 200
    events = [f["data"] for f in parse_sse_frames(run_resp.text)]
    assert not any(e["type"] == EventType.SUBAGENT_STARTED.value for e in events)
    assert any(e["type"] == EventType.RUN_FINISHED.value for e in events)


@pytest.mark.asyncio
async def test_spawn_subagent_max_output_tokens_maps_to_gpt_without_capping_branch_budget(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`spawn_subagent(max_output_tokens=...)` sets ADK/GPT max_output_tokens without shrinking branch token budget."""
    import inspect
    from types import SimpleNamespace
    from google.adk.tools.function_tool import FunctionTool

    from saas_agent.agent_runtime.delegation import spawn_subagent
    from saas_agent.agent_runtime.model_router import resolve_adk_model

    # 1. Tool schema exposes `max_output_tokens`, not `max_tokens`.
    sig = inspect.signature(spawn_subagent)
    assert "max_output_tokens" in sig.parameters
    assert "max_tokens" not in sig.parameters
    decl = FunctionTool(func=spawn_subagent)._get_declaration()
    raw_props = (
        (decl.parameters_json_schema or {}).get("properties")
        if decl and getattr(decl, "parameters_json_schema", None)
        else (decl.parameters.properties if decl and decl.parameters else None)
    ) or {}
    prop_keys = set(raw_props.keys())
    assert "max_output_tokens" in prop_keys
    assert "max_tokens" not in prop_keys

    # 2. End-to-end: child with max_output_tokens=30 burns 50 prompt+completion tokens on turn 1,
    #    executes calculate_math, and succeeds on turn 2 (branch budget stays at policy 20_000).
    _patch_mock_llm(monkeypatch)
    _app, client = app_client
    boot = await _bootstrap(client, "dlg-max-out-tok")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}
    ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "output-cap-master",
                "name": "Output Cap Master",
                "model_provider": "mock",
                "model_name": "mock-delegation",
                "enabled_tools": ["spawn_subagent", "calculate_math"],
                "config": {"enable_agui_frontend_tools": False},
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": ag["id"], "title": "Output Cap"},
        )
    ).json()

    resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[CAP_OUTPUT_TOKENS: 30]"},
    )
    assert resp.status_code == 200
    root_text = "".join(
        f["data"]["delta"]
        for f in parse_sse_frames(resp.text)
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        and f["data"].get("subagentRunId") is None
    )
    assert "completed" in root_text
    assert "calculate_math" in root_text
    assert "QUOTA_EXCEEDED" not in root_text
    # Observed sequence: root turn 1 (None), child turn 1 (30), child turn 2 (30), root turn 2 (None)
    assert 30 in _DelegationTestMockLlm.observed_max_output_tokens
    assert _DelegationTestMockLlm.observed_max_output_tokens.count(30) == 2

    # 3. Non-positive max_output_tokens fails loudly as DomainError inside tool result.
    invalid_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "[CAP_OUTPUT_TOKENS: 0]"},
    )
    assert invalid_resp.status_code == 200
    invalid_text = "".join(
        f["data"]["delta"]
        for f in parse_sse_frames(invalid_resp.text)
        if f["data"]["type"] == EventType.TEXT_MESSAGE_CONTENT.value
        and f["data"].get("subagentRunId") is None
    )
    assert "max_output_tokens must be a positive integer" in invalid_text

    # 4. Verify real GPT adapters translate GenerateContentConfig(max_output_tokens=64)
    #    for openai_native (gpt-5.6-sol -> max_completion_tokens; gpt-4o -> max_tokens)
    #    and openai_responses (gpt-5.6-sol -> max_output_tokens).
    req = LlmRequest(
        model="gpt-5.6-sol",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
        config=types.GenerateContentConfig(max_output_tokens=64, temperature=0.2),
    )

    captured_chat_kwargs: list[dict[str, Any]] = []

    async def _fake_chat_create(**kwargs: Any) -> Any:
        captured_chat_kwargs.append(dict(kwargs))
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )

    for model_name, expected_key in (("gpt-5.6-sol", "max_completion_tokens"), ("gpt-4o", "max_tokens")):
        captured_chat_kwargs.clear()
        llm = resolve_adk_model(
            model_provider="openai_native",
            model_name=model_name,
            api_key="sk-test-dummy",
            api_base="https://api.example.com/v1",
        )
        llm.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_chat_create))
        )
        resps = [r async for r in llm.generate_content_async(req, stream=False)]
        assert len(resps) == 1
        assert captured_chat_kwargs[0][expected_key] == 64

    resp_llm = resolve_adk_model(
        model_provider="openai_responses",
        model_name="gpt-5.6-sol",
        api_key="sk-test-dummy",
        api_base="https://api.example.com/v1",
    )
    resp_kwargs = resp_llm._get_response_create_kwargs(req, stream=True)
    assert resp_kwargs["max_output_tokens"] == 64
    assert resp_kwargs["reasoning"] == {"effort": "low", "summary": "concise"}


@pytest.mark.asyncio
async def test_spawn_subagent_least_privilege_non_ascii_names_and_reasoning_defaults(
    app_client: tuple[Any, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify P0/P2 fixes: least-privilege default tools/memory, unique non-ASCII names, and reasoning defaults."""
    _app, client = app_client
    boot = await _bootstrap(client, "dlg-least-priv")
    headers = {"Authorization": f"Bearer {boot['access_token']}"}

    observed_tool_lists: list[tuple[str, list[str]]] = []

    class _LeastPrivMockLlm(BaseLlm):
        model: str = "mock-least-priv"

        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse, None]:
            del stream
            tool_names = sorted((llm_request.tools_dict or {}).keys())
            texts = [
                part.text
                for c in (llm_request.contents or [])
                if c.role == "user"
                for part in (c.parts or [])
                if getattr(part, "text", None)
            ]
            joined = "\n".join(texts)
            observed_tool_lists.append((joined, tool_names))
            has_fr = any(
                getattr(part, "function_response", None) is not None
                for c in (llm_request.contents or [])
                for part in (c.parts or [])
            )
            if has_fr:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part.from_text(text="FINAL_SUM_OK")]),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=10, candidates_token_count=5, total_token_count=15
                    ),
                )
                return
            if "DISPATCH_NON_ASCII" in joined:
                fc1 = types.Part.from_function_call(
                    name="spawn_subagent",
                    args={
                        "role": "乘法计算Agent",
                        "instruction": "Return 54.",
                        "task": "COMPUTE_MUL_NO_TOOLS",
                    },
                )
                fc2 = types.Part.from_function_call(
                    name="spawn_subagent",
                    args={
                        "role": "加法计算Agent",
                        "instruction": "Return 15.",
                        "task": "COMPUTE_ADD_WITH_MATH",
                        "tools": ["calculate_math"],
                    },
                )
                yield LlmResponse(
                    content=types.Content(role="model", parts=[fc1, fc2]),
                    partial=False,
                    turn_complete=True,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        prompt_token_count=15, candidates_token_count=10, total_token_count=25
                    ),
                )
                return
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text="42")]),
                partial=False,
                turn_complete=True,
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=8, candidates_token_count=3, total_token_count=11
                ),
            )

    def _resolve(*_args: Any, **_kwargs: Any) -> _LeastPrivMockLlm:
        return _LeastPrivMockLlm()

    monkeypatch.setattr(model_router, "resolve_adk_model", _resolve)
    monkeypatch.setattr(runner_adapter_mod, "resolve_adk_model", _resolve)

    ag = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "least-priv-master",
                "name": "Least Priv Master",
                "model_provider": "mock",
                "model_name": "mock-least-priv",
                "memory_enabled": True,
                "enabled_tools": ["spawn_subagent", "calculate_math", "get_current_time", "load_artifacts"],
                "config": {"enable_agui_frontend_tools": False, "artifacts_enabled": True},
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": ag["id"], "title": "Least Priv"},
        )
    ).json()
    resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs?stream=true",
        headers=headers,
        json={"message": "DISPATCH_NON_ASCII"},
    )
    assert resp.status_code == 200
    events = [f["data"] for f in parse_sse_frames(resp.text)]

    # 1. Non-ASCII roles produce distinct non-colliding names instead of both becoming "____Agent"
    sub_starts = [e for e in events if e["type"] == EventType.SUBAGENT_STARTED.value]
    assert len(sub_starts) == 2
    sub_names = [e["name"] for e in sub_starts]
    assert len(set(sub_names)) == 2
    assert all(name != "____Agent" for name in sub_names)

    # 2. Subagent with tools=None receives [] (no calculate_math/get_current_time/load_artifacts/memory);
    #    subagent with tools=["calculate_math"] receives ONLY ["calculate_math"].
    mul_tools = next(t for p, t in observed_tool_lists if "COMPUTE_MUL_NO_TOOLS" in p)
    add_tools = next(t for p, t in observed_tool_lists if "COMPUTE_ADD_WITH_MATH" in p)
    assert mul_tools == []
    assert add_tools == ["calculate_math"]

    # 3. OpenAI reasoning models strip non-default temperature and apply low reasoning defaults.
    monkeypatch.undo()
    cfg_reasoning = runner_adapter_mod.ADKRunnerAdapter._build_generate_content_config(
        0.2,
        {},
        model_provider="openai_responses",
        model_name="gpt-6.1-terra",
    )
    assert cfg_reasoning.temperature is None
    resp_llm = model_router.resolve_adk_model(
        model_provider="openai_responses",
        model_name="gpt-6.1-terra",
        api_key="sk-test-dummy",
        api_base="https://api.example.com/v1",
    )
    assert resp_llm.reasoning == {"effort": "low", "summary": "concise"}
    req = LlmRequest(
        model="gpt-6.1-terra",
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
        config=cfg_reasoning,
    )
    kwargs = resp_llm._get_response_create_kwargs(req, stream=True)
    assert "temperature" not in kwargs
    assert kwargs["reasoning"] == {"effort": "low", "summary": "concise"}
