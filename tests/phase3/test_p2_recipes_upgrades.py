"""Unit and PostgreSQL integration tests for P2 upgrades lifted from Google `adk-recipes`.

Covers:
1. P2-10: Background sub-agents (`spawn_subagent(background=True)` + `subagent_status` /
   `subagent_wait` / `subagent_list` / `subagent_cancel` + `cancel_all_background_subagents`)
   and selective HITL resurface (`allow_hitl_resurface=True` vs default suppression and
   background non-interactive enforcement).
2. P2-11: Knowledge Base upgrades — `compute_rrf_scores` & `search(..., fusion_mode='rrf')`,
   zero-downtime atomic reindex (old chunks survive embedding failure & swap atomically on
   success), contextual chunking (`_contextualize_chunks` / `contextual_enrichment=True`),
   and generative dual-mode (`synthesize_grounded_answer` / `enable_generative_answer=True`).
3. P2-12: Live BIDI non-blocking slow tool wrapper (`wrap_non_blocking_live_tool` /
   `NonBlockingLiveTool` — `Behavior.NON_BLOCKING` + `SILENT` default, interim `still_working`
   `WHEN_IDLE` yield, final `WHEN_IDLE` yield, and cascaded twin returning `pending` + async callback).
4. P2-13: Unattended scheduled agent tasks (`Routines`) — pure-stdlib 5-field cron parser
   (`parse_cron_expression`, `next_run_after`), `AgentRoutineModel` PostgreSQL table + RLS
   isolation across apps, atomic `claim_due_routines`, `RoutineScheduler.tick` headless run
   triggering, and `SaasManagedEnvironment` headless `block_ask_verdicts` + `allowed_secret_keys`.
5. P2-14: A2UI Staged Widgets & Companion Text Contract — `StagedWidgetSpec` state gates
   (`stage_widget` / `revive_widget` / `suppress_widget` / `clear_staged_widget`),
   `resolve_turn_contract` precedence (`DATA_PRIMARY > SUPPORTING > REPRISE`, empty -> `None`),
   `StagedA2uiPlugin` (`before_model_callback`, empty-reply companion floor in
   `after_model_callback`, deterministic dedup flush + `ui:emitted:*` delta in `after_agent_callback`),
   `is_internal_state_key` filtering `ui:register:`/`ui:emitted:`, and `"staged_a2ui"` factory.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
import uuid
from unittest.mock import AsyncMock, MagicMock

from google.adk.events.ui_widget import UiWidget
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.workflow._errors import NodeInterruptedError
from google.genai import types
import pytest
from sqlalchemy import select, text

from saas_agent.agent_runtime.a2ui_staging import (
    ALREADY_EMITTED,
    DUPLICATE_WIDGET_ID,
    EMITTED,
    NOT_STAGED,
    SUPPRESSED,
    PresentationContract,
    PresentationRole,
    StagedA2uiPlugin,
    StagedWidgetSpec,
    blocking_reason,
    clear_staged_widget,
    contract_for_roles,
    resolve_turn_contract,
    revive_widget,
    stage_widget,
    suppress_widget,
)
from saas_agent.agent_runtime.builtin_tools import (
    BUILTIN_TOOL_REGISTRY,
    NonBlockingLiveTool,
    wrap_non_blocking_live_tool,
)
from saas_agent.agent_runtime.delegation import (
    DELEGATION_TOOL_NAMES,
    DelegationCoordinator,
    bind_delegation_runtime,
)
from saas_agent.agent_runtime.plugins import resolve_plugins
from saas_agent.agent_runtime.runner.event_helpers import is_internal_state_key
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.domain.models import (
    AgentModel,
    AgentRoutineModel,
    AppModel,
    RoutineStatus,
    UserModel,
)
from saas_agent.memory_engine.knowledge_service import (
    KnowledgeBaseRetrievalTool,
    KnowledgeService,
    compute_rrf_scores,
)
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService
from saas_agent.sandbox.environment import SaasManagedEnvironment
from saas_agent.sandbox.manager import SandboxRuntimeBinding
from saas_agent.sandbox.policy import SandboxSecurityPolicy
from saas_agent.worker.routines import (
    RoutineRepository,
    RoutineScheduler,
    next_run_after,
    parse_cron_expression,
)


def _make_stub_agent(
    *,
    app_id: uuid.UUID,
    slug: str = "root_agent",
    enabled_tools: list[str] | None = None,
    config: dict[str, Any] | None = None,
) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=app_id,
        slug=slug,
        name=slug,
        model_provider="mock",
        model_name="mock-model",
        enabled_tools=list(enabled_tools or ["spawn_subagent", "subagent_status", "subagent_wait", "subagent_cancel", "subagent_list"]),
        config=dict(config or {}),
    )


class _StubLlm:
    def __init__(self, reply_text: str) -> None:
        self.model = "stub-p2-model"
        self.reply_text = reply_text
        self.prompts: list[str] = []

    async def generate_content_async(self, req: LlmRequest, stream: bool = False):
        del stream
        self.prompts.append(req.contents[0].parts[0].text or "")
        yield LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=self.reply_text)],
            )
        )


# ---------------------------------------------------------------------------
# P2-10: Background Subagents Fleet + Selective HITL Resurface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_background_subagents_fleet_lifecycle_and_cancel() -> None:
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    root_agent = _make_stub_agent(
        app_id=app_id,
        config={"delegation": {"allow_background_subagents": True, "max_background_subagents": 4}},
    )
    runner_adapter = SimpleNamespace(
        build_ephemeral_llm_node=lambda spec, **_kw: SimpleNamespace(name=spec.name),
        close_unpooled_node_toolsets=AsyncMock(return_value=None),
        acquire_blueprint_lease=lambda _node: __import__("contextlib").nullcontext(),
    )
    coord = DelegationCoordinator(
        app_id=app_id,
        user_id=user_id,
        root_agent_model=root_agent,
        runner_adapter=runner_adapter,
    )

    gate = asyncio.Event()

    async def _fake_run_node(node, *, node_input, **_kw):
        if "slow" in node.name:
            await gate.wait()
            return f"slow-done:{node_input}"
        await asyncio.sleep(0.02)
        return f"fast-done:{node_input}"

    tool_ctx = SimpleNamespace(
        _invocation_context=SimpleNamespace(branch=None, run_config=None),
        function_call_id="fc_bg_1",
        run_node=_fake_run_node,
    )

    assert {"subagent_status", "subagent_wait", "subagent_cancel", "subagent_list"} <= DELEGATION_TOOL_NAMES
    for name in ("subagent_status", "subagent_wait", "subagent_cancel", "subagent_list"):
        assert name in BUILTIN_TOOL_REGISTRY

    with bind_delegation_runtime(coord):
        fast_launch = await coord.spawn_subagent(
            tool_context=tool_ctx,
            role="fast_worker",
            instruction="do fast work",
            task="summarize A",
            background=True,
        )
        assert fast_launch["status"] == "running"
        assert fast_launch["mode"] == "spawn_subagent_background"
        fast_id = fast_launch["job_id"]

        slow_launch = await coord.spawn_subagent(
            tool_context=tool_ctx,
            role="slow_worker",
            instruction="do slow work",
            task="summarize B",
            background=True,
        )
        slow_id = slow_launch["job_id"]

        listing = coord.subagent_list()
        assert listing["total"] == 2

        waited = await coord.subagent_wait(job_ids=[fast_id], timeout_seconds=2.0, wait_all=True)
        assert waited["timed_out"] is False
        assert waited["jobs"][0]["status"] == "completed"
        assert waited["jobs"][0]["output"] == "fast-done:summarize A"

        st_fast = coord.subagent_status(fast_id)
        assert st_fast["status"] == "completed"
        assert st_fast["output"] == "fast-done:summarize A"

        # Cancel slow running job explicitly
        cancelled = await coord.subagent_cancel(slow_id)
        assert cancelled["status"] == "cancelled"

        # Launch another slow job and verify Run-end cleanup cancels it
        orphan_launch = await coord.spawn_subagent(
            tool_context=tool_ctx,
            role="slow_orphan",
            instruction="never finishes",
            task="wait forever",
            background=True,
        )
        cancelled_count = await coord.cancel_all_background_subagents()
        assert cancelled_count == 1
        assert coord.subagent_status(orphan_launch["job_id"])["status"] == "cancelled"


@pytest.mark.asyncio
async def test_p2_selective_hitl_resurface_and_background_guard() -> None:
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()

    runner_adapter = SimpleNamespace(
        build_ephemeral_llm_node=lambda spec, **_kw: SimpleNamespace(name=spec.name),
        close_unpooled_node_toolsets=AsyncMock(return_value=None),
        acquire_blueprint_lease=lambda _node: __import__("contextlib").nullcontext(),
    )

    async def _interrupting_run_node(node, **_kw):
        del node
        raise NodeInterruptedError(interrupt_ids={"int_confirm_1"})

    tool_ctx = SimpleNamespace(
        _invocation_context=SimpleNamespace(branch=None, run_config=None, _interrupt_ids=set()),
        _interrupt_ids=set(),
        function_call_id="fc_hitl",
        run_node=_interrupting_run_node,
    )

    # Default allow_hitl_resurface=False suppresses interrupt and blocks HITL tools
    default_agent = _make_stub_agent(
        app_id=app_id,
        enabled_tools=["spawn_subagent", "request_input"],
        config={"delegation": {"allow_hitl_resurface": False}},
    )
    default_coord = DelegationCoordinator(
        app_id=app_id, user_id=user_id, root_agent_model=default_agent, runner_adapter=runner_adapter
    )
    with bind_delegation_runtime(default_coord):
        blocked = await default_coord.spawn_subagent(
            tool_context=tool_ctx,
            role="helper",
            instruction="ask user",
            task="confirm",
            tools=["request_input"],
        )
        assert blocked["status"] == "error"
        assert blocked["error_code"] == "PERMISSION_DENIED"

        suppressed = await default_coord.spawn_subagent(
            tool_context=tool_ctx,
            role="helper2",
            instruction="ask user",
            task="confirm",
        )
        assert suppressed["status"] == "error"
        assert suppressed["error_code"] == "SUBAGENT_INTERRUPTED"
        assert "int_confirm_1" in default_coord.suppressed_interrupt_ids

    # Opt-in allow_hitl_resurface=True allows foreground child to resurface once,
    # while background child remains strictly non-interactive.
    resurface_agent = _make_stub_agent(
        app_id=app_id,
        enabled_tools=["spawn_subagent", "request_input"],
        config={"delegation": {"allow_hitl_resurface": True}},
    )
    resurface_coord = DelegationCoordinator(
        app_id=app_id, user_id=user_id, root_agent_model=resurface_agent, runner_adapter=runner_adapter
    )
    with bind_delegation_runtime(resurface_coord):
        bg_blocked = await resurface_coord.spawn_subagent(
            tool_context=tool_ctx,
            role="bg_helper",
            instruction="ask user",
            task="confirm",
            tools=["request_input"],
            background=True,
        )
        assert bg_blocked["status"] == "error"
        assert bg_blocked["error_code"] == "PERMISSION_DENIED"

        with pytest.raises(NodeInterruptedError) as exc_info:
            await resurface_coord.spawn_subagent(
                tool_context=tool_ctx,
                role="fg_helper",
                instruction="ask user",
                task="confirm",
                tools=["request_input"],
                background=False,
            )
        assert "int_confirm_1" in exc_info.value.interrupt_ids

        # Second interrupt in same Run is suppressed (single-bubble budget)
        second = await resurface_coord.spawn_subagent(
            tool_context=tool_ctx,
            role="fg_helper_second",
            instruction="ask user again",
            task="confirm again",
            tools=["request_input"],
            background=False,
        )
        assert second["status"] == "error"
        assert second["error_code"] == "SUBAGENT_INTERRUPTED"


# ---------------------------------------------------------------------------
# P2-11: Knowledge Base Upgrades (RRF, Atomic Reindex, Contextual, Generative)
# ---------------------------------------------------------------------------


def test_p2_compute_rrf_scores_rewards_multi_channel_hits() -> None:
    id_a, id_b, id_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    scores = compute_rrf_scores(
        {
            "vec": [id_a, id_b],
            "fts": [id_b, id_c],
            "trgm": [id_b],
        },
        weights={"vec": 1.0, "fts": 0.7, "trgm": 0.5},
        k=60,
    )
    # id_b appears in all 3 channels and should outrank single-channel id_c and 1-channel id_a
    assert scores[id_b] > scores[id_a] > scores[id_c]


@pytest.mark.asyncio
async def test_p2_kb_rrf_atomic_reindex_contextual_and_generative(app_client) -> None:
    app, _client = app_client
    db_manager = app.state.db_manager
    memory_service: PostgresMemoryService = app.state.memory_service
    kb_service: KnowledgeService = app.state.knowledge_service

    app_id = uuid.uuid4()
    async with db_manager.session(system=True) as db_sess:
        db_sess.add(AppModel(id=app_id, slug=f"p2-kb-{app_id.hex[:6]}", name="P2 KB App"))
        await db_sess.flush()

    kb = await kb_service.create_kb(
        app_id=app_id,
        name="Recipes KB",
        chunk_size=300,
        chunk_overlap=50,
    )

    stub_ctx_llm = _StubLlm("This section explains the SLA escalation policy for enterprise accounts.")
    doc = await kb_service.ingest_document(
        app_id=app_id,
        kb_id=kb.id,
        title="Enterprise SLA Handbook",
        content="Enterprise accounts receive 15-minute response times for severity-1 production outages.",
        contextual_enrichment=True,
        llm=stub_ctx_llm,
    )
    assert doc.status == "ready"
    assert doc.chunk_count >= 1

    # Verify contextual prefix persisted on chunk
    rrf_hits = await kb_service.search(
        app_id=app_id,
        kb_ids=[kb.id],
        query="enterprise SLA outage response time",
        top_k=5,
        fusion_mode="rrf",
    )
    assert len(rrf_hits) >= 1
    assert rrf_hits[0]["content"].startswith("[Context:")
    assert rrf_hits[0]["metadata"].get("contextualized") is True
    assert "raw_content" in rrf_hits[0]["metadata"]

    # Zero-downtime atomic reindex: failing embedding must preserve existing searchable chunks
    orig_batch = memory_service.compute_embeddings_batch_async

    async def _boom(*_a, **_kw):
        raise RuntimeError("transient embedding outage")

    memory_service.compute_embeddings_batch_async = _boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="transient embedding outage"):
            await kb_service.reindex_document(
                app_id=app_id,
                kb_id=kb.id,
                document_id=doc.id,
            )
    finally:
        memory_service.compute_embeddings_batch_async = orig_batch  # type: ignore[method-assign]

    survived_hits = await kb_service.search(
        app_id=app_id,
        kb_ids=[kb.id],
        query="15-minute severity-1",
        top_k=5,
    )
    assert len(survived_hits) >= 1

    # Successful atomic swap replaces content cleanly without leaving old chunks behind
    updated_doc = await kb_service.update_document(
        app_id=app_id,
        kb_id=kb.id,
        document_id=doc.id,
        content="Platinum tier provides 5-minute dedicated SRE incident response 24/7.",
        contextual_enrichment=False,
    )
    assert updated_doc.status == "ready"
    new_hits = await kb_service.search(
        app_id=app_id,
        kb_ids=[kb.id],
        query="Platinum dedicated SRE",
        top_k=5,
        fusion_mode="rrf",
    )
    assert len(new_hits) == 1
    assert "5-minute" in new_hits[0]["content"]
    assert "15-minute" not in new_hits[0]["content"]

    # Generative dual-mode synthesis
    synth_llm = _StubLlm("Platinum tier includes a 5-minute SRE response time [1].")
    synth = await kb_service.synthesize_grounded_answer(
        app_id=app_id,
        query="What is Platinum response time?",
        hits=new_hits,
        llm=synth_llm,
    )
    assert synth["synthesized"] is True
    assert "[1]" in synth["answer"]
    assert len(synth["citations"]) == 1

    # KnowledgeBaseRetrievalTool exposes `synthesize_answer` only when enabled
    tool = KnowledgeBaseRetrievalTool(
        kb_service,
        app_id=app_id,
        kb_ids=[kb.id],
        knowledge_filters={"fusion_mode": "rrf", "enable_generative_answer": True},
    )
    decl = tool._get_declaration()
    schema_obj = decl.parameters_json_schema or {}
    if schema_obj:
        assert "synthesize_answer" in schema_obj["properties"]
    else:
        assert "synthesize_answer" in (decl.parameters.properties or {})

    orig_synth = kb_service.synthesize_grounded_answer
    kb_service.synthesize_grounded_answer = AsyncMock(  # type: ignore[method-assign]
        return_value={"answer": "Synthesized reply [1]", "citations": [{"index": 1}], "synthesized": True}
    )
    try:
        tool_ctx = SimpleNamespace(state={})
        tool_res = await tool.run_async(
            args={"query": "Platinum", "synthesize_answer": True},
            tool_context=tool_ctx,
        )
        assert tool_res["synthesized"] is True
        assert tool_res["answer"] == "Synthesized reply [1]"
    finally:
        kb_service.synthesize_grounded_answer = orig_synth  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# P2-12: Live BIDI Non-Blocking Slow Tool Wrapper
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_non_blocking_live_tool_native_and_cascaded() -> None:
    delivered: list[tuple[str, Any]] = []

    async def lookup_inventory(sku: str) -> dict[str, Any]:
        await asyncio.sleep(0.08)
        return {"sku": sku, "stock": 42}

    async def _on_done(name: str, payload: Any) -> None:
        delivered.append((name, payload))

    tool = wrap_non_blocking_live_tool(
        lookup_inventory,
        scheduling=types.FunctionResponseScheduling.WHEN_IDLE,
        still_working_after_seconds=0.02,
        cascaded_callback=_on_done,
    )
    assert isinstance(tool, NonBlockingLiveTool)
    assert tool.behavior == types.Behavior.NON_BLOCKING
    assert tool.response_scheduling == types.FunctionResponseScheduling.SILENT

    # Native Live mode: yields `still_working` (WHEN_IDLE) then final result (WHEN_IDLE)
    native_ctx = SimpleNamespace(state={})
    responses = [
        item
        async for item in tool.func(sku="ABC-1")  # type: ignore[misc]
    ]
    assert len(responses) == 2
    assert responses[0].response["status"] == "still_working"
    assert responses[0].scheduling == types.FunctionResponseScheduling.WHEN_IDLE
    assert responses[1].response == {"sku": "ABC-1", "stock": 42}
    assert responses[1].scheduling == types.FunctionResponseScheduling.WHEN_IDLE
    del native_ctx

    # Cascaded mode: returns `pending` immediately and invokes callback asynchronously
    cascaded_ctx = SimpleNamespace(state={"temp:live_architecture": "cascaded"})
    imm = await tool.run_async(args={"sku": "XYZ-9"}, tool_context=cascaded_ctx)
    assert imm["status"] == "pending"
    assert imm["tool"] == "lookup_inventory"
    await asyncio.sleep(0.15)
    assert delivered == [("lookup_inventory", {"sku": "XYZ-9", "stock": 42})]


# ---------------------------------------------------------------------------
# P2-13: Unattended Scheduled Agent Tasks (`Routines`) & Headless Isolation
# ---------------------------------------------------------------------------


def test_p2_cron_parser_and_next_run_after() -> None:
    sched = parse_cron_expression("*/15 9-17 * * 1-5")
    assert 0 in sched.minutes and 15 in sched.minutes and 45 in sched.minutes
    assert 9 in sched.hours and 17 in sched.hours and 18 not in sched.hours
    assert 1 in sched.days_of_week and 0 not in sched.days_of_week

    # Sunday normalization: 7 -> 0
    sun_sched = parse_cron_expression("30 8 * * 7")
    assert sun_sched.days_of_week == frozenset({0})

    # Friday 2026-12-18 17:50 UTC -> next weekday run is Monday 2026-12-21 09:00 UTC
    nxt = next_run_after(
        "*/15 9-17 * * 1-5",
        datetime(2026, 12, 18, 17, 50, tzinfo=timezone.utc),
    )
    assert nxt == datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)

    with pytest.raises(DomainError):
        parse_cron_expression("invalid cron")
    with pytest.raises(DomainError):
        parse_cron_expression("61 * * * *")


@pytest.mark.asyncio
async def test_p2_routines_rls_claim_and_scheduler_tick(app_client) -> None:
    app, _client = app_client
    db_manager = app.state.db_manager
    repo = RoutineRepository(db_manager)

    app_a, app_b = uuid.uuid4(), uuid.uuid4()
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    agent_a, agent_b = uuid.uuid4(), uuid.uuid4()

    async with db_manager.session(system=True) as db_sess:
        db_sess.add_all(
            [
                AppModel(id=app_a, slug=f"rt-a-{app_a.hex[:6]}", name="Routine A"),
                AppModel(id=app_b, slug=f"rt-b-{app_b.hex[:6]}", name="Routine B"),
            ]
        )
        await db_sess.flush()
        db_sess.add_all(
            [
                UserModel(id=user_a, app_id=app_a, external_sub="u-a", display_name="User A"),
                UserModel(id=user_b, app_id=app_b, external_sub="u-b", display_name="User B"),
                AgentModel(id=agent_a, app_id=app_a, slug="ag-a", name="Agent A"),
                AgentModel(id=agent_b, app_id=app_b, slug="ag-b", name="Agent B"),
            ]
        )
        await db_sess.flush()

    past_ref = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    now_ref = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)

    rt_a = await repo.create_routine(
        app_id=app_a,
        user_id=user_a,
        agent_id=agent_a,
        name="Morning Digest",
        prompt="Generate daily summary",
        cron_expression="0 * * * *",
        allowed_secret_keys=["github_pat"],
        now=past_ref,
    )
    assert rt_a.next_run_at == datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)

    # RLS isolation: app_b cannot see app_a's routine
    listed_b = await repo.list_routines(app_id=app_b)
    assert listed_b == []

    # Verify PostgreSQL RLS policy actually exists and is active
    async with db_manager.session(system=True) as db_sess:
        pol_count = await db_sess.scalar(
            text(
                "SELECT count(*) FROM pg_policies "
                "WHERE tablename = 'agent_routines' AND policyname = 'app_isolation_policy'"
            )
        )
        assert pol_count == 1

    # Mock coordinator to capture `headless_isolation` passed by RoutineScheduler.tick()
    started_calls: list[dict[str, Any]] = []

    class _FakeCoordinator:
        async def start_run(self, **kwargs):
            started_calls.append(kwargs)
            return SimpleNamespace(id=uuid.uuid4())

    scheduler = RoutineScheduler(db_manager=db_manager, coordinator=_FakeCoordinator())
    results = await scheduler.tick(now=now_ref)
    assert len(results) == 1
    assert results[0]["status"] == "triggered"
    assert len(started_calls) == 1
    hl = started_calls[0]["headless_isolation"]
    assert hl["headless"] is True
    assert hl["block_ask_verdicts"] is True
    assert hl["allowed_secret_keys"] == ["github_pat"]

    # Second immediate tick must NOT double-fire because next_run_at advanced
    second_results = await scheduler.tick(now=now_ref)
    assert second_results == []

    refreshed = await repo.get_routine(app_id=app_a, routine_id=rt_a.id)
    assert refreshed.run_count == 1
    assert refreshed.last_status == "triggered"
    assert refreshed.next_run_at == datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    assert refreshed.status == RoutineStatus.ACTIVE.value


@pytest.mark.asyncio
async def test_p2_headless_sandbox_enforces_block_ask_and_secret_allowlist() -> None:
    app_id, user_id = uuid.uuid4(), uuid.uuid4()
    binding = SandboxRuntimeBinding(
        app_id=app_id,
        user_id=user_id,
        adk_session_id="sess_headless",
        headless=True,
        headless_block_ask=True,
        allowed_secret_keys=frozenset({"allowed_key"}),
    )
    adapter = SimpleNamespace(
        backend_type="local",
        environment=SimpleNamespace(execute=AsyncMock()),
    )
    # Base policy has block_ask_verdicts=False; headless mode must upgrade it to True
    permissive_policy = SandboxSecurityPolicy(block_ask_verdicts=False)
    manager = SimpleNamespace(record_tool_audit=AsyncMock(return_value=None))
    env = SaasManagedEnvironment(
        env_spec={
            "type": "local",
            "secret_env_credentials": {"FORBIDDEN_TOKEN": "disallowed_key"},
        },
        sandbox_manager=manager,
        runtime_binding=binding,
    )
    env._ensure_bound = AsyncMock(  # type: ignore[method-assign]
        return_value=(manager, binding, uuid.uuid4(), adapter, permissive_policy)
    )

    with pytest.raises(PermissionDeniedError, match="disallowed_key"):
        await env.execute("echo hello")
    adapter.environment.execute.assert_not_awaited()

    # An `ask`-verdict command (e.g. sudo ls) is denied in headless mode even when base policy allows ask
    with pytest.raises(PermissionDeniedError):
        await env.execute("sudo ls /tmp")


# ---------------------------------------------------------------------------
# P2-14: A2UI Staged Widgets & Companion Text Contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_staged_a2ui_gates_contract_flush_and_state_filtering() -> None:
    chart_spec = StagedWidgetSpec(
        name="revenue_chart",
        surface_id="analytics",
        presentation_role=PresentationRole.DATA_PRIMARY,
        default_companion="Here is the revenue chart.",
    )
    detail_spec = StagedWidgetSpec(
        name="sla_panel",
        surface_id="analytics",
        presentation_role=PresentationRole.SUPPORTING,
        default_companion="Here are the SLA details.",
    )

    state: dict[str, Any] = {}
    assert blocking_reason(state, chart_spec) == NOT_STAGED
    assert resolve_turn_contract(state, (chart_spec, detail_spec)) == (None, [])

    # Stage & suppress / revive lifecycle
    stage_widget(state, chart_spec, {"series": [1, 2, 3]})
    assert blocking_reason(state, chart_spec) is None
    suppress_widget(state, chart_spec)
    assert blocking_reason(state, chart_spec) == SUPPRESSED
    assert resolve_turn_contract(state, (chart_spec,)) == (None, [])

    # Revive clears suppress & maps role to REPRISE -> ACKNOWLEDGE
    assert revive_widget(state, chart_spec) is True
    contract, live = resolve_turn_contract(state, (chart_spec,))
    assert contract == PresentationContract.ACKNOWLEDGE
    assert live == [chart_spec]

    # Precedence: DATA_PRIMARY > SUPPORTING > REPRISE
    assert contract_for_roles([PresentationRole.REPRISE, PresentationRole.SUPPORTING]) == PresentationContract.ANSWER
    assert contract_for_roles([PresentationRole.SUPPORTING, PresentationRole.DATA_PRIMARY]) == PresentationContract.SYNTHESIS

    # Stage fresh detail_spec alongside revived chart_spec -> SUPPORTING outranks REPRISE
    stage_widget(state, detail_spec, {"sla": "99.9%"})
    contract2, live2 = resolve_turn_contract(state, (chart_spec, detail_spec))
    assert contract2 == PresentationContract.ANSWER
    assert len(live2) == 2

    # Plugin callbacks via factory resolution
    plugins = resolve_plugins(
        [{"type": "staged_a2ui", "widgets": [chart_spec, detail_spec]}]
    )
    assert len(plugins) == 1
    plugin = plugins[0]
    assert isinstance(plugin, StagedA2uiPlugin)

    rendered: list[UiWidget] = []
    cb_ctx = SimpleNamespace(
        state=state,
        render_ui_widget=lambda w: rendered.append(w),
    )

    req = LlmRequest(
        model="mock",
        contents=[],
        config=types.GenerateContentConfig(system_instruction="Base instruction."),
    )
    await plugin.before_model_callback(callback_context=cb_ctx, llm_request=req)
    assert "<presentation_contract>" in req.config.system_instruction

    # Empty LLM reply receives companion floor
    empty_resp = LlmResponse(content=types.Content(role="model", parts=[]))
    patched = await plugin.after_model_callback(callback_context=cb_ctx, llm_response=empty_resp)
    assert patched is not None
    assert patched.content.parts[0].text == "Here is the revenue chart."

    # Single-point flush emits in deterministic spec order & writes `ui:emitted:*`
    await plugin.after_agent_callback(callback_context=cb_ctx)
    assert [w.id for w in rendered] == [
        "staged-analytics-revenue_chart",
        "staged-analytics-sla_panel",
    ]
    assert state[chart_spec.emitted_key] is True
    assert state[detail_spec.emitted_key] is True
    assert all(o.reason == EMITTED for o in plugin.last_outcomes)

    # Re-flushing without re-staging is blocked as ALREADY_EMITTED
    assert blocking_reason(state, chart_spec) == ALREADY_EMITTED

    # Duplicate widget IDs across two specs are deduplicated in one flush pass
    dup_a = StagedWidgetSpec(
        name="dup_a",
        surface_id="s",
        renderer=lambda p, _s: UiWidget(id="same-id", provider="a2ui", payload=p),
    )
    dup_b = StagedWidgetSpec(
        name="dup_b",
        surface_id="s",
        renderer=lambda p, _s: UiWidget(id="same-id", provider="a2ui", payload=p),
    )
    dup_plugin = StagedA2uiPlugin(widgets=[dup_a, dup_b])
    dup_state: dict[str, Any] = {}
    stage_widget(dup_state, dup_a, {"x": 1})
    stage_widget(dup_state, dup_b, {"x": 2})
    dup_rendered: list[UiWidget] = []
    await dup_plugin.after_agent_callback(
        callback_context=SimpleNamespace(state=dup_state, render_ui_widget=dup_rendered.append)
    )
    assert len(dup_rendered) == 1
    assert [o.reason for o in dup_plugin.last_outcomes] == [EMITTED, DUPLICATE_WIDGET_ID]

    # Internal staging keys are hidden from AG-UI client state events
    assert is_internal_state_key(chart_spec.register_key) is True
    assert is_internal_state_key(chart_spec.emitted_key) is True
    assert is_internal_state_key(chart_spec.dirty_key) is True

    clear_staged_widget(state, chart_spec)
    assert state[chart_spec.register_key] == {}


@pytest.mark.asyncio
async def test_p2_agent_routines_rls_grants_and_migration_0020(app_client) -> None:
    """Regression test: 0019/0020 migrations grant saas_app_rls privileges and set default ACLs."""
    import importlib.util
    from pathlib import Path
    from sqlalchemy.exc import ProgrammingError
    from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
    from saas_agent.infra.database import ALL_RLS_TABLES, RLS_APP_ROLE, build_rls_setup_sql

    repo_root = Path(__file__).resolve().parents[2]

    def _load_migration(filename: str):
        path = repo_root / "alembic" / "versions" / filename
        source = path.read_text(encoding="utf-8")
        spec = importlib.util.spec_from_file_location(path.stem, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, source

    m0019, src_0019 = _load_migration("0019_agent_routines.py")
    m0020, src_0020 = _load_migration("0020_rls_grants_and_defaults.py")
    assert m0019.revision == "0019_agent_routines"
    assert m0020.revision == "0020_rls_grants_and_defaults"
    assert m0020.down_revision == "0019_agent_routines"
    assert len(m0020.revision) <= 32
    assert "build_rls_setup_sql" in src_0019
    assert "build_rls_setup_sql" in src_0020

    stmts = build_rls_setup_sql()
    assert any(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {RLS_APP_ROLE}"
        in s
        for s in stmts
    )
    assert any(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {RLS_APP_ROLE}"
        in s
        for s in stmts
    )
    assert any(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {RLS_APP_ROLE}"
        in s
        for s in stmts
    )
    role_block = stmts[0]
    assert "ELSIF (" in role_block and "v_role.rolbypassrls" in role_block

    app, client = app_client
    db_manager = app.state.db_manager
    repo = RoutineRepository(db_manager)

    app_id, user_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db_manager.session(system=True) as db_sess:
        db_sess.add(AppModel(id=app_id, slug=f"rls-fix-{app_id.hex[:6]}", name="RLS Fix App"))
        await db_sess.flush()
        db_sess.add_all(
            [
                UserModel(id=user_id, app_id=app_id, external_sub="u-rls", display_name="RLS User"),
                AgentModel(id=agent_id, app_id=app_id, slug="ag-rls", name="RLS Agent"),
            ]
        )
        await db_sess.flush()

    await repo.create_routine(
        app_id=app_id,
        user_id=user_id,
        agent_id=agent_id,
        name="Daily Check",
        prompt="Run daily check",
        cron_expression="0 9 * * *",
    )

    principal = PrincipalContext(app_id=app_id, user_id=user_id, is_app_client=True)
    app.dependency_overrides[get_current_principal] = lambda: principal
    try:
        # Simulate the production bug: agent_routines exists with RLS policy but missing GRANT.
        async with db_manager.engine.begin() as conn:
            await conn.execute(text(f"REVOKE ALL ON TABLE agent_routines FROM {RLS_APP_ROLE}"))

        with pytest.raises(ProgrammingError) as exc_info:
            await repo.list_routines(app_id=app_id)
        err_sqlstate = getattr(exc_info.value.orig, "sqlstate", None) or getattr(
            exc_info.value.orig.__cause__, "sqlstate", None
        )
        assert err_sqlstate == "42501"
        assert "agent_routines" in str(exc_info.value)

        # Replay build_rls_setup_sql() (same statements executed by 0020_rls_grants_and_defaults).
        async with db_manager.engine.begin() as conn:
            for stmt in build_rls_setup_sql():
                await conn.execute(text(stmt))

        async with db_manager.engine.begin() as conn:
            for tbl in ALL_RLS_TABLES:
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    has_priv = await conn.scalar(
                        text("SELECT has_table_privilege(:role, :tbl, :priv)"),
                        {"role": RLS_APP_ROLE, "tbl": f"public.{tbl}", "priv": priv},
                    )
                    assert has_priv is True, f"Missing {priv} grant on {tbl} for {RLS_APP_ROLE}"

        listed = await repo.list_routines(app_id=app_id)
        assert len(listed) == 1
        assert listed[0].name == "Daily Check"

        resp = await client.get("/v1/routines?limit=200")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data) == 1
        assert data[0]["name"] == "Daily Check"
    finally:
        app.dependency_overrides.pop(get_current_principal, None)
        async with db_manager.engine.begin() as conn:
            await conn.execute(
                text(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {RLS_APP_ROLE}"
                )
            )
