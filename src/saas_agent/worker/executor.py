"""Run Execution Coordinator & Worker Engine.

Implements Requirements #1, #2, #3:
- Decouples `Run` execution from HTTP/SSE connections with Redis + PostgreSQL leases.
- Uses Google ADK official Resumability (`App`, `ResumabilityConfig(is_resumable=True)`,
  `invocation_id` persistence, and `Runner.run_async(..., invocation_id=...)` crash recovery).
- Strictly follows AG-UI 1.0 Schema for terminal outcomes:
  - Interrupt: `RUN_FINISHED` with `outcome.type = "interrupt"` and `interrupts: [...]`
  - Cancel: `RUN_FINISHED` with `outcome.type = "cancelled"` (`RunFinishedCancelledOutcome`)
  - True Execution Failure: `RUN_ERROR` (`RunErrorEvent`)
- `resume_paused_run` creates a NEW resumption `Run` (`parent_run_id = paused_run.id`)
  and passes official AG-UI 1.0 `RunAgentInput.resume = [ResumeEntry(...)]`.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Sequence
from contextlib import AsyncExitStack, suppress
import hashlib
import json
import logging
import time
from typing import Any, Callable, Optional
import uuid

from ag_ui.core import (
    PROTOCOL_VERSION,
    AudioInputContent,
    BaseEvent,
    BinaryInputContent,
    DocumentInputContent,
    EventType,
    ImageInputContent,
    InputContentDataSource,
    InputContentUrlSource,
    Interrupt,
    Message,
    ResumeEntry,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedCancelledOutcome,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunStartedEvent,
    TextInputContent,
    TokenUsage,
    UserMessage,
    VideoInputContent,
)
from anyio import CancelScope
from sqlalchemy import select

from saas_agent.agent_runtime.agent_spec import (
    collect_agent_provider_targets,
    tree_has_memory_enabled,
)
from saas_agent.agent_runtime.artifact_service import create_blob_store
from saas_agent.agent_runtime.model_router import (
    normalize_api_base,
    normalize_provider_name,
    platform_has_provider_key,
)
from saas_agent.agent_runtime.delegation import (
    DelegationCoordinator,
    bind_delegation_runtime,
)
from saas_agent.agent_runtime.plugins import (
    TokenUsageTotals,
    UsageMeteringPlugin,
    bind_otel_app_context,
)
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.api_gateway.rate_limit import AppRateLimiter
from saas_agent.api_gateway.routers.usage import (
    RUN_DURATION_SECONDS,
    RUN_TTFT_SECONDS,
    RUNS_COUNTER,
    TOKENS_COUNTER,
)
from saas_agent.event_engine.invariants import RunStreamInvariantMonitor

_TTFT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EventType.TEXT_MESSAGE_CONTENT.value,
        EventType.TEXT_MESSAGE_CHUNK.value,
        EventType.REASONING_MESSAGE_CONTENT.value,
    }
)
from saas_agent.config import Settings, get_settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import (
    ConflictError,
    DomainError,
    InvalidStateTransitionError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AdkSessionBindingModel,
    AgentModel,
    AppModel,
    CreditLedgerModel,
    CreditWalletModel,
    FileObjectModel,
    RunModel,
    RunStatus,
    AppCredentialModel,
    UsageRecordModel,
    UserModel,
    utcnow,
)
from saas_agent.domain.repositories import (
    AgentRepository,
    ConversationRepository,
    RunRepository,
    ToolRepository,
)
from saas_agent.event_engine.event_store import EventEngine
from saas_agent.event_engine.sanitizer import AGUIEventSanitizer
from saas_agent.event_engine.webhooks import WebhookDispatcher
from saas_agent.infra.database import DatabaseManager
from saas_agent.infra.redis_client import RedisManager
from saas_agent.memory_engine.knowledge_service import (
    KnowledgeService,
    build_knowledge_retrieval_tool,
)
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService
from saas_agent.sandbox.manager import SandboxManager, SandboxRuntimeBinding, bind_sandbox_runtime

logger = logging.getLogger(__name__)


def _normalize_idempotency_key(raw_key: Optional[str]) -> Optional[str]:
    if raw_key is None:
        return None
    cleaned = raw_key.strip()
    if not cleaned:
        raise DomainError("Idempotency-Key header must not be empty")
    if len(cleaned) > 255:
        raise DomainError("Idempotency-Key header must not exceed 255 characters")
    return cleaned


def _compute_idempotency_fingerprint(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


from saas_agent.billing.wallet_service import deduct_usage_micros


def _is_resolved_tree_fully_byok(
    agent_model: AgentModel,
    byok_api_key: Optional[str],
    tree_creds: dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]],
) -> bool:
    """Return True iff the root agent and every sub-agent/node target use active BYOK keys."""
    if (agent_model.model_provider or "").strip().lower() == "mock":
        return False
    if not byok_api_key:
        return False
    for (prov, _model), (key, _base) in tree_creds.items():
        if (prov or "").strip().lower() == "mock":
            return False
        if not key:
            return False
    return True


async def _deduct_wallet_usage_credits(
    db_sess: Any,
    *,
    app_id: uuid.UUID,
    run_id: uuid.UUID,
    model_name: str,
    total_tokens: int,
    cost_micros: int,
    used_byok: bool = False,
) -> tuple[Optional[uuid.UUID], bool]:
    """Atomically deduct run cost from the resolved wallet (unless BYOK) and append a ledger row.

    Returns `(trial_owner_user_id, is_trial_restricted)` for optional daily trial token tracking.
    """
    if used_byok or cost_micros <= 0:
        return None, False
    _deducted, ctx = await deduct_usage_micros(
        db_sess,
        app_id=app_id,
        amount_micros=cost_micros,
        reference_type="run",
        reference_id=str(run_id),
        description=f"Run usage ({model_name}, {total_tokens} tokens)",
        enforce_sufficient=False,
    )
    if ctx is not None and ctx.is_trial_restricted:
        return ctx.owner_user_id, True
    return None, False


def _parse_saas_file_ref(raw_ref: Optional[str]) -> Optional[uuid.UUID]:
    if not raw_ref:
        return None
    cleaned = str(raw_ref).strip()
    if cleaned.startswith("saasfile://"):
        cleaned = cleaned[len("saasfile://") :].strip()
    try:
        return uuid.UUID(cleaned)
    except ValueError:
        return None


def _collect_referenced_file_ids(
    explicit_file_ids: Optional[Sequence[uuid.UUID]],
    agui_input: Optional[RunAgentInput],
) -> list[uuid.UUID]:
    ordered: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()

    def _add(fid: Optional[uuid.UUID]) -> None:
        if fid is not None and fid not in seen:
            seen.add(fid)
            ordered.append(fid)

    for fid in explicit_file_ids or ():
        _add(fid)

    if agui_input is not None:
        for msg in agui_input.messages or ():
            content = getattr(msg, "content", None)
            if not isinstance(content, list):
                continue
            for item in content:
                if isinstance(item, BinaryInputContent):
                    _add(_parse_saas_file_ref(item.id) or _parse_saas_file_ref(item.url))
                elif isinstance(
                    item,
                    (ImageInputContent, AudioInputContent, VideoInputContent, DocumentInputContent),
                ):
                    src = getattr(item, "source", None)
                    if isinstance(src, InputContentUrlSource) and str(src.value).startswith("saasfile://"):
                        _add(_parse_saas_file_ref(src.value))
    return ordered


def _build_agui_media_part(
    *,
    raw_bytes: bytes,
    mime_type: str,
    filename: str,
) -> Any:
    b64_val = base64.b64encode(raw_bytes).decode("ascii")
    norm_mime = (mime_type or "application/octet-stream").strip().lower()
    source = InputContentDataSource(type="data", value=b64_val, mime_type=norm_mime)
    meta = {"filename": filename}
    if norm_mime.startswith("image/"):
        return ImageInputContent(source=source, metadata=meta)
    if norm_mime.startswith("audio/"):
        return AudioInputContent(source=source, metadata=meta)
    if norm_mime.startswith("video/"):
        return VideoInputContent(source=source, metadata=meta)
    return DocumentInputContent(source=source, metadata=meta)


def compute_cost_usd_micros(
    *,
    model_provider: str,
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> int:
    """Compute estimated USD micro-dollars ($1e-6) using provider/model-tier rates."""
    provider = model_provider.lower().strip()
    model = model_name.lower().strip()
    if "pro" in model or "opus" in model or model in ("gpt-4o", "o1", "o3"):
        in_per_1m, out_per_1m = 2.50, 10.00
    elif "flash" in model or "mini" in model or "haiku" in model or "deepseek" in provider:
        in_per_1m, out_per_1m = 0.15, 0.60
    else:
        in_per_1m, out_per_1m = 1.00, 3.00
    cost_usd = (prompt_tokens * in_per_1m + completion_tokens * out_per_1m) / 1_000_000.0
    return max(1, round(cost_usd * 1_000_000)) if (prompt_tokens + completion_tokens) > 0 else 0


def _build_usage_breakdown(
    agent_model: Any,
    totals: TokenUsageTotals,
) -> list[dict[str, Any]]:
    """Split run token usage by `(provider, model)` when compaction uses a distinct summarizer model."""
    main_prov = str(agent_model.model_provider)
    main_name = str(agent_model.model_name)
    total_toks = totals.total_tokens or (totals.prompt_tokens + totals.completion_tokens)
    if totals.model_calls <= 0 and total_toks <= 0:
        return []

    comp_entries = list(getattr(totals, "compaction_usage_entries", None) or ())
    grouped_comp: dict[tuple[str, str], dict[str, Any]] = {}
    has_distinct_comp_model = False
    for entry in comp_entries:
        ep = entry.model_provider or main_prov
        en = entry.model_name or main_name
        if (ep, en) != (main_prov, main_name):
            has_distinct_comp_model = True
        bucket = grouped_comp.setdefault(
            (ep, en),
            {
                "provider": ep,
                "model": en,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "reasoning_tokens": 0,
                "has_reasoning": False,
                "cached_input_tokens": 0,
                "has_cached": False,
                "cache_write_input_tokens": 0,
                "has_cache_write": False,
            },
        )
        bucket["prompt_tokens"] += entry.prompt_tokens
        bucket["completion_tokens"] += entry.completion_tokens
        bucket["total_tokens"] += entry.total_tokens
        if entry.reasoning_tokens is not None:
            bucket["reasoning_tokens"] += entry.reasoning_tokens
            bucket["has_reasoning"] = True
        if entry.cached_input_tokens is not None:
            bucket["cached_input_tokens"] += entry.cached_input_tokens
            bucket["has_cached"] = True
        if getattr(entry, "cache_write_input_tokens", None) is not None:
            bucket["cache_write_input_tokens"] += entry.cache_write_input_tokens
            bucket["has_cache_write"] = True

    def _finalize_item(
        *,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        reasoning_tokens: Optional[int],
        cached_input_tokens: Optional[int],
        cache_write_input_tokens: Optional[int] = None,
    ) -> dict[str, Any]:
        eff_total = total_tokens or (prompt_tokens + completion_tokens)
        cost = compute_cost_usd_micros(
            model_provider=provider,
            model_name=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        return {
            "provider": provider,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": eff_total,
            "reasoning_tokens": reasoning_tokens,
            "cached_input_tokens": cached_input_tokens,
            "cache_write_input_tokens": cache_write_input_tokens,
            "cost_usd_micros": cost,
        }

    if not has_distinct_comp_model:
        return [
            _finalize_item(
                provider=main_prov,
                model=main_name,
                prompt_tokens=totals.prompt_tokens,
                completion_tokens=totals.completion_tokens,
                total_tokens=total_toks,
                reasoning_tokens=totals.reasoning_tokens,
                cached_input_tokens=totals.cached_input_tokens,
                cache_write_input_tokens=getattr(totals, "cache_write_input_tokens", None),
            )
        ]

    comp_p_sum = int(getattr(totals, "compaction_prompt_tokens", 0) or 0)
    comp_c_sum = int(getattr(totals, "compaction_completion_tokens", 0) or 0)
    comp_t_sum = int(getattr(totals, "compaction_total_tokens", 0) or 0)
    comp_r_sum = sum(b["reasoning_tokens"] for b in grouped_comp.values() if b["has_reasoning"])
    comp_cached_sum = sum(b["cached_input_tokens"] for b in grouped_comp.values() if b["has_cached"])
    comp_cache_write_sum = sum(
        b["cache_write_input_tokens"] for b in grouped_comp.values() if b["has_cache_write"]
    )

    items: list[dict[str, Any]] = []
    main_p = max(0, totals.prompt_tokens - comp_p_sum)
    main_c = max(0, totals.completion_tokens - comp_c_sum)
    main_t = max(0, total_toks - comp_t_sum)
    if main_t > 0 or main_p > 0 or main_c > 0:
        main_r = (
            max(0, totals.reasoning_tokens - comp_r_sum)
            if totals.reasoning_tokens is not None
            else None
        )
        main_cached = (
            max(0, totals.cached_input_tokens - comp_cached_sum)
            if totals.cached_input_tokens is not None
            else None
        )
        totals_cw = getattr(totals, "cache_write_input_tokens", None)
        main_cache_write = (
            max(0, totals_cw - comp_cache_write_sum)
            if totals_cw is not None
            else None
        )
        items.append(
            _finalize_item(
                provider=main_prov,
                model=main_name,
                prompt_tokens=main_p,
                completion_tokens=main_c,
                total_tokens=main_t,
                reasoning_tokens=main_r,
                cached_input_tokens=main_cached,
                cache_write_input_tokens=main_cache_write,
            )
        )

    for bucket in grouped_comp.values():
        items.append(
            _finalize_item(
                provider=bucket["provider"],
                model=bucket["model"],
                prompt_tokens=bucket["prompt_tokens"],
                completion_tokens=bucket["completion_tokens"],
                total_tokens=bucket["total_tokens"],
                reasoning_tokens=bucket["reasoning_tokens"] if bucket["has_reasoning"] else None,
                cached_input_tokens=bucket["cached_input_tokens"] if bucket["has_cached"] else None,
                cache_write_input_tokens=(
                    bucket["cache_write_input_tokens"] if bucket["has_cache_write"] else None
                ),
            )
        )
    return items


def record_usage_records_and_wallet(
    db_sess: Any,
    *,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    agent_model: Any,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    breakdown: list[dict[str, Any]],
    total_tokens: int,
    total_cost_micros: int,
    deduct_wallet: bool = True,
) -> None:
    """Persist per-model `UsageRecordModel` rows for a Run (including compaction models)."""
    for item in breakdown:
        if item["total_tokens"] <= 0:
            continue
        db_sess.add(
            UsageRecordModel(
                app_id=app_id,
                user_id=user_id,
                agent_id=agent_model.id,
                conversation_id=conversation_id,
                run_id=run_id,
                model_provider=item["provider"],
                model_name=item["model"],
                prompt_tokens=item["prompt_tokens"],
                completion_tokens=item["completion_tokens"],
                total_tokens=item["total_tokens"],
                cost_usd_micros=item["cost_usd_micros"],
            )
        )


def increment_prometheus_token_counters(
    *,
    app_id: uuid.UUID,
    default_provider: str,
    breakdown: list[dict[str, Any]],
) -> None:
    """Increment `TOKENS_COUNTER` per distinct `(app_id, model_provider)` in the breakdown."""
    if not breakdown:
        TOKENS_COUNTER.labels(
            app_id=str(app_id),
            model_provider=default_provider,
            token_type="total",
        ).inc(0)
        return
    for item in breakdown:
        TOKENS_COUNTER.labels(
            app_id=str(app_id),
            model_provider=item["provider"],
            token_type="total",
        ).inc(item["total_tokens"])


def _build_agui_token_usage(
    agent_model: Any,
    totals: TokenUsageTotals,
) -> Optional[list[TokenUsage]]:
    """Build official AG-UI 1.0 `TokenUsage` list when real provider metrics exist."""
    breakdown = _build_usage_breakdown(agent_model, totals)
    if not breakdown:
        return None
    out: list[TokenUsage] = []
    for item in breakdown:
        kwargs: dict[str, Any] = {
            "provider": item["provider"],
            "model": item["model"],
            "input_tokens": item["prompt_tokens"],
            "output_tokens": item["completion_tokens"],
            "total_tokens": item["total_tokens"],
        }
        if item["cached_input_tokens"] is not None:
            kwargs["cached_input_tokens"] = item["cached_input_tokens"]
        if item.get("cache_write_input_tokens") is not None:
            kwargs["cache_write_input_tokens"] = item["cache_write_input_tokens"]
        if item["reasoning_tokens"] is not None:
            kwargs["reasoning_tokens"] = item["reasoning_tokens"]
        out.append(TokenUsage(**kwargs))
    return out


def _extract_interrupt_reason_for_resume(
    interrupt_payload: Optional[dict[str, Any]],
    resume_entries: list[ResumeEntry],
) -> Optional[str]:
    """Match an incoming `ResumeEntry.interrupt_id` against a paused Run's stored interrupts."""
    if not isinstance(interrupt_payload, dict) or not resume_entries:
        return None
    target_ids = {str(e.interrupt_id) for e in resume_entries if getattr(e, "interrupt_id", None)}
    items = interrupt_payload.get("interrupts")
    candidates = items if isinstance(items, list) else [interrupt_payload]
    for item in candidates:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id") or item.get("toolCallId") or item.get("tool_call_id")
        if item_id and str(item_id) in target_ids:
            reason = item.get("reason")
            return str(reason) if reason else None
    return None


class RunExecutionCoordinator:
    """Coordinates decoupled background execution, AG-UI 1.0 cancellation, HITL/LRO pause, and new-Run resume."""

    def __init__(
        self,
        *,
        db_manager: DatabaseManager,
        redis_manager: RedisManager,
        session_adapter: AppScopedSessionAdapter,
        runner_adapter: ADKRunnerAdapter,
        event_engine: EventEngine,
        rate_limiter: Optional[AppRateLimiter] = None,
        credential_vault: Optional[CredentialVault] = None,
        memory_service: Optional[PostgresMemoryService] = None,
        knowledge_service: Optional[KnowledgeService] = None,
        webhook_dispatcher: Optional[WebhookDispatcher] = None,
        sandbox_manager: Optional[SandboxManager] = None,
        settings: Optional[Settings] = None,
        max_concurrent_runs: int = 64,
        shutdown_drain_timeout_seconds: float = 15.0,
    ) -> None:
        self._db = db_manager
        self._redis = redis_manager
        self._session_adapter = session_adapter
        self._runner_adapter = runner_adapter
        self._event_engine = event_engine
        self._rate_limiter = rate_limiter
        self._credential_vault = credential_vault
        self._memory_service = memory_service
        self._knowledge_service = knowledge_service
        self._webhook_dispatcher = webhook_dispatcher
        self._settings = settings or get_settings()
        self._sandbox_manager = sandbox_manager or SandboxManager(
            db_manager=db_manager,
            redis_manager=redis_manager,
            settings=self._settings,
        )
        self._max_concurrent_runs = max(1, int(max_concurrent_runs))
        self._run_semaphore = asyncio.Semaphore(self._max_concurrent_runs)
        self._shutdown_drain_timeout = max(0.0, float(shutdown_drain_timeout_seconds))
        self._queue_consumer_task: Optional[asyncio.Task[None]] = None
        self._draining = False
        self._active_tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._cancel_scopes: dict[uuid.UUID, CancelScope] = {}
        self._abort_signals: dict[uuid.UUID, asyncio.Event] = {}
        self._cancel_grace_tasks: dict[uuid.UUID, asyncio.Task[None]] = {}

    def _trigger_cooperative_cancel(
        self,
        run_id: uuid.UUID,
        cancel_scope: Optional[CancelScope],
        abort_signal: Optional[asyncio.Event],
        *,
        grace_seconds: float = 2.0,
    ) -> None:
        """Signal ADK abort_signal cooperatively first, falling back to CancelScope after grace_seconds."""
        if abort_signal is not None:
            abort_signal.set()
        if cancel_scope is None:
            return
        if abort_signal is None:
            cancel_scope.cancel()
            return
        existing = self._cancel_grace_tasks.get(run_id)
        if existing is not None and not existing.done():
            return

        async def _grace_cancel() -> None:
            try:
                await asyncio.sleep(grace_seconds)
                if run_id in self._cancel_scopes:
                    cancel_scope.cancel()
            except asyncio.CancelledError:
                return
            finally:
                self._cancel_grace_tasks.pop(run_id, None)

        self._cancel_grace_tasks[run_id] = asyncio.create_task(_grace_cancel())

    def _clear_cancel_grace_task(self, run_id: uuid.UUID) -> None:
        task = self._cancel_grace_tasks.pop(run_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _build_delegation_coordinator(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        agent_model: AgentModel,
        run_timeout_seconds: int,
    ) -> DelegationCoordinator:
        """Create a Run-scoped `DelegationCoordinator` with app-isolated resolvers."""

        async def _resolve_creds(
            provider: str, model_name: Optional[str]
        ) -> tuple[Optional[str], Optional[str]]:
            async with self._db.session(app_id=app_id) as db_sess:
                return await self.resolve_app_byok_credentials(
                    db_sess,
                    app_id=app_id,
                    model_provider=provider,
                    model_name=model_name,
                )

        async def _resolve_cred_pool(
            provider: str, model_name: Optional[str]
        ) -> list[Any]:
            async with self._db.session(app_id=app_id) as db_sess:
                return await self.resolve_app_byok_credential_pool(
                    db_sess,
                    app_id=app_id,
                    model_provider=provider,
                    model_name=model_name,
                )

        async def _list_callable(
            query: Optional[str], limit: int, exclude_agent_id: Optional[uuid.UUID]
        ) -> list[AgentModel]:
            return await AgentRepository.list_callable_published_agents(
                self._db,
                app_id=app_id,
                exclude_agent_id=exclude_agent_id,
                query=query,
                limit=limit,
            )

        async def _resolve_callable(slug: str) -> AgentModel:
            target = await AgentRepository.resolve_effective_published_agent_by_slug(
                self._db,
                app_id=app_id,
                slug=slug,
            )
            async with self._db.session(app_id=app_id) as db_sess:
                return await self._hydrate_registered_tools(
                    db_sess, app_id=app_id, agent_model=target
                )

        return DelegationCoordinator(
            app_id=app_id,
            user_id=user_id,
            root_agent_model=agent_model,
            runner_adapter=self._runner_adapter,
            credential_resolver=_resolve_creds,
            credential_pool_resolver=_resolve_cred_pool,
            list_agents_fn=_list_callable,
            resolve_agent_fn=_resolve_callable,
            run_deadline_monotonic=time.monotonic() + float(run_timeout_seconds),
            settings=self._settings,
        )

    def _build_extra_tools_for_agent(
        self,
        *,
        app_id: uuid.UUID,
        agent_model: AgentModel,
    ) -> list[Any]:
        """Inject app-scoped ADK tools derived from agent metadata (e.g. Knowledge Bases)."""
        extra: list[Any] = []
        if self._knowledge_service is None:
            return extra
        from saas_agent.memory_engine.knowledge_service import parse_knowledge_base_scope

        raw_kb_ids = (agent_model.config or {}).get("knowledge_base_ids")
        raw_kb_filters = (agent_model.config or {}).get("knowledge_filters")
        if isinstance(raw_kb_ids, list) and raw_kb_ids:
            all_app_kbs, kb_uuids = parse_knowledge_base_scope(raw_kb_ids)
            scoped_kbs: list[uuid.UUID | str] = ["*"] if all_app_kbs else list(kb_uuids)
            if scoped_kbs:
                extra.append(
                    build_knowledge_retrieval_tool(
                        self._knowledge_service,
                        app_id=app_id,
                        kb_ids=scoped_kbs,
                        knowledge_filters=raw_kb_filters,
                    )
                )
        return extra

    async def _emit_run_webhook(
        self,
        *,
        app_id: uuid.UUID,
        event_type: str,
        run_id: uuid.UUID,
        conversation_id: uuid.UUID,
        agent_id: uuid.UUID,
        user_id: uuid.UUID,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        if self._webhook_dispatcher is None:
            return
        payload: dict[str, Any] = {
            "app_id": str(app_id),
            "run_id": str(run_id),
            "conversation_id": str(conversation_id),
            "agent_id": str(agent_id),
            "user_id": str(user_id),
        }
        if extra:
            payload.update(extra)
        try:
            await self._webhook_dispatcher.emit_event(
                app_id=app_id,
                event_type=event_type,
                payload=payload,
            )
        except Exception as exc:
            logger.warning("Failed to enqueue webhook %s for run %s: %s", event_type, run_id, exc)

    @staticmethod
    def _cancel_flag_key(run_id: uuid.UUID) -> str:
        return f"agui:cancel:run:{run_id}"

    async def verify_run_quotas(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Verify app RPM, per-user RPM, TPM, billing, and concurrent Run quotas if configured."""
        if self._rate_limiter is not None:
            await self._rate_limiter.verify_run_quotas(
                db_session, app_id=app_id, user_id=user_id
            )

    async def _hydrate_registered_tools(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        agent_model: AgentModel,
    ) -> AgentModel:
        """Merge registered tools from `tool_registrations` referenced by `config.registered_tool_slugs`."""
        cfg = dict(agent_model.config or {})
        raw_slugs = cfg.get("registered_tool_slugs")
        if not isinstance(raw_slugs, list) or not raw_slugs:
            return agent_model
        slugs = [str(s).strip() for s in raw_slugs if str(s).strip()]
        if not slugs:
            return agent_model
        rows = await ToolRepository(db_session).list_tools_by_slugs(app_id, slugs)
        if not rows:
            return agent_model

        enabled_tools = list(agent_model.enabled_tools or [])
        mcp_servers = list(agent_model.mcp_servers or [])
        skills = list(agent_model.skills or [])
        openapi_tools = list(cfg.get("openapi_tools") or [])

        for row in rows:
            rcfg = dict(row.config or {})
            if row.kind == "builtin":
                tool_name = str(rcfg.get("tool_name") or row.slug)
                if tool_name not in enabled_tools:
                    enabled_tools.append(tool_name)
            elif row.kind == "mcp_server":
                mcp_servers.append({"name": row.slug, **rcfg})
            elif row.kind == "skill":
                skills.append({"name": row.slug, **rcfg})
            elif row.kind == "openapi":
                openapi_tools.append(rcfg)

        if openapi_tools:
            cfg["openapi_tools"] = openapi_tools

        return AgentModel(
            id=agent_model.id,
            app_id=agent_model.app_id,
            slug=agent_model.slug,
            name=agent_model.name,
            description=agent_model.description,
            template_type=agent_model.template_type,
            system_instruction=agent_model.system_instruction,
            model_provider=agent_model.model_provider,
            model_name=agent_model.model_name,
            temperature=agent_model.temperature,
            enabled_tools=enabled_tools,
            mcp_servers=mcp_servers,
            skills=skills,
            plugins=list(agent_model.plugins or []),
            memory_enabled=agent_model.memory_enabled,
            version=agent_model.version,
            publish_status=agent_model.publish_status,
            published_version=agent_model.published_version,
            is_active=agent_model.is_active,
            config=cfg,
            created_at=agent_model.created_at,
            updated_at=agent_model.updated_at,
        )

    async def resolve_app_byok_credential_pool(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        model_provider: str,
        model_name: Optional[str] = None,
    ) -> list[Any]:
        """Resolve ordered active app BYOK failover endpoints for a model provider, enforcing `allowed_models`."""
        if self._credential_vault is None:
            return []
        from saas_agent.agent_runtime.llm_gateway_health import LlmGatewayEndpoint
        from saas_agent.agent_runtime.model_router import (
            normalize_api_base,
            normalize_provider_name,
        )

        raw_provider = (model_provider or "").lower().strip()
        provider_key = normalize_provider_name(model_provider)
        openai_variants = {
            "openai_native",
            "openai_responses",
            "azure_openai_responses",
            "openai_compatible",
            "litellm",
        }
        if provider_key == "custom":
            candidate_providers: tuple[str, ...] = tuple(
                dict.fromkeys((provider_key, "openai_compatible", "openai"))
            )
        elif provider_key in openai_variants:
            candidate_providers = tuple(
                dict.fromkeys((provider_key, raw_provider, "openai"))
            )
        elif provider_key == "anthropic_native":
            candidate_providers = tuple(
                dict.fromkeys((provider_key, raw_provider, "anthropic"))
            )
        else:
            candidate_providers = tuple(dict.fromkeys((provider_key, raw_provider)))

        creds = (
            await db_session.scalars(
                select(AppCredentialModel)
                .where(
                    AppCredentialModel.app_id == app_id,
                    AppCredentialModel.provider.in_(candidate_providers),
                    AppCredentialModel.is_active.is_(True),
                )
                .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.created_at.asc())
            )
        ).all()
        if not creds:
            return []

        rank_by_prov = {p: idx for idx, p in enumerate(candidate_providers)}
        ordered_creds = sorted(
            creds,
            key=lambda c: (
                rank_by_prov.get(normalize_provider_name(c.provider), len(candidate_providers)),
                int(getattr(c, "priority", 100) or 100),
                c.created_at,
            ),
        )

        clean_model = (model_name or "").strip()
        eligible: list[AppCredentialModel] = []
        denied_provider: Optional[str] = None
        for c in ordered_creds:
            allowed = [str(m).strip() for m in (c.allowed_models or []) if str(m).strip()]
            if allowed and clean_model and clean_model not in allowed:
                denied_provider = denied_provider or c.provider
                continue
            eligible.append(c)

        if not eligible:
            raise PermissionDeniedError(
                f"Model '{model_name}' is not permitted by active BYOK credential '{denied_provider}'"
            )

        endpoints: list[LlmGatewayEndpoint] = []
        seen_sigs: set[tuple[str, str, str, str]] = set()
        for c in eligible:
            plain_key = self._credential_vault.decrypt_secret(c.encrypted_api_key)
            eff_base = normalize_api_base(c.api_base)
            raw_map = getattr(c, "model_map", None)
            model_map = raw_map if isinstance(raw_map, dict) else {}
            mapped_model = (
                str(model_map.get(clean_model) or model_map.get("*") or clean_model).strip()
                if clean_model
                else ""
            )
            sig = (provider_key, eff_base or "", plain_key, mapped_model)
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            cred_name = (getattr(c, "name", None) or "").strip() or c.provider
            endpoints.append(
                LlmGatewayEndpoint(
                    channel_id=f"app_cred:{c.id}",
                    channel_name=cred_name,
                    source="app_credential",
                    provider=provider_key,
                    api_key=plain_key,
                    api_base=eff_base,
                    upstream_model_name=mapped_model,
                    priority=int(getattr(c, "priority", 100) or 100),
                    credential_id=str(c.id),
                    used_byok=True,
                )
            )
        return endpoints

    async def resolve_app_byok_credentials(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        model_provider: str,
        model_name: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        """Resolve primary active app BYOK API key and base URL for a model provider, enforcing `allowed_models`."""
        pool = await self.resolve_app_byok_credential_pool(
            db_session,
            app_id=app_id,
            model_provider=model_provider,
            model_name=model_name,
        )
        if not pool:
            return None, None
        return pool[0].api_key, pool[0].api_base

    async def resolve_tree_byok_credentials(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        agent_model: AgentModel,
    ) -> tuple[
        Optional[str],
        Optional[str],
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]],
    ]:
        """Resolve app BYOK credentials & failover pools for root and distinct sub-agent/node providers."""
        from saas_agent.agent_runtime.llm_gateway_health import ProviderCredentialsMap

        root_pool = await self.resolve_app_byok_credential_pool(
            db_session,
            app_id=app_id,
            model_provider=agent_model.model_provider,
            model_name=agent_model.model_name,
        )
        root_key = root_pool[0].api_key if root_pool else None
        root_base = root_pool[0].api_base if root_pool else None
        creds = ProviderCredentialsMap(
            {(agent_model.model_provider, agent_model.model_name): (root_key, root_base)}
        )
        if root_pool:
            creds.set_pool(agent_model.model_provider, agent_model.model_name, root_pool)
        for provider, model_name in collect_agent_provider_targets(
            agent_model,
            default_events_compaction=self._settings.default_events_compaction,
        ):
            key = (provider, model_name)
            if key in creds:
                continue
            target_pool = await self.resolve_app_byok_credential_pool(
                db_session,
                app_id=app_id,
                model_provider=provider,
                model_name=model_name,
            )
            creds[key] = (
                (target_pool[0].api_key, target_pool[0].api_base)
                if target_pool
                else (None, None)
            )
            if target_pool:
                creds.set_pool(provider, model_name, target_pool)
        return root_key, root_base, creds

    async def _apply_primary_byok_fallback_if_needed(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        agent_model: AgentModel,
        root_key: Optional[str],
        root_base: Optional[str],
    ) -> tuple[AgentModel, Optional[str], Optional[str]]:
        """Fallback to the app's primary active BYOK credential when the agent's provider lacks both BYOK and `.env` keys."""
        if (
            root_key is not None
            or self._credential_vault is None
            or platform_has_provider_key(agent_model.model_provider, self._settings)
        ):
            return agent_model, root_key, root_base

        non_llm_providers = (
            "e2b",
            "e2b_sandbox",
            "openai_images",
            "openai_async_videos",
            "openai_videos",
            "apimart_video",
            "apimart",
        )
        primary = await db_session.scalar(
            select(AppCredentialModel)
            .where(
                AppCredentialModel.app_id == app_id,
                AppCredentialModel.is_active.is_(True),
                AppCredentialModel.provider.notin_(non_llm_providers),
            )
            .order_by(
                AppCredentialModel.priority.asc(),
                AppCredentialModel.updated_at.desc(),
                AppCredentialModel.created_at.desc(),
            )
            .limit(1)
        )
        if primary is None:
            return agent_model, None, None

        fallback_provider = normalize_provider_name(primary.provider)
        allowed = [str(m).strip() for m in (primary.allowed_models or []) if str(m).strip()]
        cur_model = (agent_model.model_name or "").strip()
        fallback_model = cur_model if (not allowed or cur_model in allowed) else allowed[0]

        updated_agent = AgentModel(
            id=agent_model.id,
            app_id=agent_model.app_id,
            slug=agent_model.slug,
            name=agent_model.name,
            description=agent_model.description,
            template_type=agent_model.template_type,
            system_instruction=agent_model.system_instruction,
            model_provider=fallback_provider,
            model_name=fallback_model,
            temperature=agent_model.temperature,
            enabled_tools=list(agent_model.enabled_tools or []),
            mcp_servers=list(agent_model.mcp_servers or []),
            skills=list(agent_model.skills or []),
            plugins=list(agent_model.plugins or []),
            memory_enabled=agent_model.memory_enabled,
            version=agent_model.version,
            publish_status=agent_model.publish_status,
            published_version=agent_model.published_version,
            is_active=agent_model.is_active,
            config=dict(agent_model.config or {}),
            created_at=agent_model.created_at,
            updated_at=agent_model.updated_at,
        )
        logger.info(
            "Falling back agent %s (%s) from %s/%s to active BYOK credential %s/%s",
            agent_model.slug,
            agent_model.id,
            agent_model.model_provider,
            agent_model.model_name,
            fallback_provider,
            fallback_model,
        )
        return (
            updated_agent,
            self._credential_vault.decrypt_secret(primary.encrypted_api_key),
            normalize_api_base(primary.api_base),
        )

    async def prepare_agent_runtime_context(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        agent_model: AgentModel,
    ) -> tuple[
        AgentModel,
        Optional[str],
        Optional[str],
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]],
    ]:
        """Hydrate registered tools and resolve app BYOK credentials (root, sub-agent tree, and primary fallback)."""
        agent_model = await self._hydrate_registered_tools(
            db_session, app_id=app_id, agent_model=agent_model
        )
        byok_api_key, byok_api_base, tree_creds = (
            await self.resolve_tree_byok_credentials(
                db_session,
                app_id=app_id,
                agent_model=agent_model,
            )
        )
        agent_model, byok_api_key, byok_api_base = (
            await self._apply_primary_byok_fallback_if_needed(
                db_session,
                app_id=app_id,
                agent_model=agent_model,
                root_key=byok_api_key,
                root_base=byok_api_base,
            )
        )
        if byok_api_key is not None:
            tree_creds[(agent_model.model_provider, agent_model.model_name)] = (
                byok_api_key,
                byok_api_base,
            )
            if hasattr(tree_creds, "get_pool") and not tree_creds.get_pool(
                agent_model.model_provider, agent_model.model_name
            ):
                fallback_pool = await self.resolve_app_byok_credential_pool(
                    db_session,
                    app_id=app_id,
                    model_provider=agent_model.model_provider,
                    model_name=agent_model.model_name,
                )
                if fallback_pool:
                    tree_creds.set_pool(
                        agent_model.model_provider, agent_model.model_name, fallback_pool
                    )
        return agent_model, byok_api_key, byok_api_base, tree_creds

    async def _maybe_enqueue_memory_ingestion(
        self,
        *,
        agent_model: AgentModel,
        session_binding: AdkSessionBindingModel,
        force_memory_enabled: bool = False,
    ) -> None:
        """Enqueue background memory extraction when memory is enabled anywhere in this agent tree."""
        if (
            self._memory_service is None
            or not (force_memory_enabled or tree_has_memory_enabled(agent_model))
        ):
            return
        try:
            from google.adk.sessions.session import Session as ADKSession

            if (
                hasattr(self._memory_service, "enqueue_session_ingestion")
                and self._settings.memory_async_background
                and getattr(self._memory_service, "_redis", None) is not None
                and getattr(self._memory_service, "_session_adapter", None) is not None
            ):
                stub = ADKSession(
                    id=session_binding.adk_session_id,
                    app_name=session_binding.adk_app_name,
                    user_id=session_binding.adk_user_id,
                )
                await self._memory_service.enqueue_session_ingestion(stub)
                return

            adk_sess = await self._session_adapter.adk_db_service.get_session(
                app_name=session_binding.adk_app_name,
                user_id=session_binding.adk_user_id,
                session_id=session_binding.adk_session_id,
                config=None,
            )
            if adk_sess is not None:
                if hasattr(self._memory_service, "enqueue_session_ingestion"):
                    await self._memory_service.enqueue_session_ingestion(adk_sess)
                else:
                    await self._memory_service.add_session_to_memory(adk_sess)
        except Exception as mem_err:
            logger.warning("Failed to enqueue session into memory: %s", mem_err)

    async def open_live_run(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        live_id: str,
        run_config_overrides: Optional[dict[str, Any]] = None,
        include_tree_credentials: bool = False,
    ) -> tuple[Any, ...]:
        """Create and transition a governed `RunModel` for a WebSocket Live BIDI session."""
        async with self._db.session(app_id=app_id) as db_session:
            conv_repo = ConversationRepository(db_session)
            conv = await conv_repo.get_conversation(
                app_id=app_id,
                conversation_id=conversation_id,
                user_id=user_id,
            )
            conv_agent_id = conv.agent_id

        agent_model = await AgentRepository.resolve_effective_agent(
            self._db, app_id=app_id, agent_id=conv_agent_id
        )

        async with self._db.session(app_id=app_id) as db_session:
            agent_model, byok_api_key, byok_api_base, tree_creds = (
                await self.prepare_agent_runtime_context(
                    db_session,
                    app_id=app_id,
                    agent_model=agent_model,
                )
            )
            used_byok = _is_resolved_tree_fully_byok(
                agent_model, byok_api_key, tree_creds
            )
            if self._rate_limiter is not None:
                await self._rate_limiter.verify_run_quotas(
                    db_session,
                    app_id=app_id,
                    user_id=user_id,
                    used_byok=used_byok,
                    model_provider=agent_model.model_provider,
                    model_name=agent_model.model_name,
                    settings=self._settings,
                )
                await self._rate_limiter.verify_live_session_quotas(
                    db_session,
                    app_id=app_id,
                    user_id=user_id,
                    default_max_per_app=self._settings.live_max_concurrent_per_app,
                    default_max_per_user=self._settings.live_max_concurrent_per_user,
                )
            run_repo = RunRepository(db_session)
            binding = await self._session_adapter.ensure_session_for_conversation(
                db_session,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id=conv_agent_id,
                force_rotate=False,
            )
            app_row = await db_session.get(AppModel, app_id)
            custom_timeout = (app_row.settings or {}).get("run_timeout_seconds") if app_row else None
            run_timeout_seconds = max(
                1,
                int(
                    custom_timeout
                    if custom_timeout is not None
                    else self._settings.default_run_execution_timeout_seconds
                ),
            )
            run_id = uuid.uuid4()
            live_architecture = ADKRunnerAdapter.resolve_live_architecture(agent_model)
            await run_repo.create_run(
                run_id=run_id,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id=conv_agent_id,
                adk_session_id=binding.adk_session_id,
                input_payload={
                    "mode": "live_bidi",
                    "live_id": live_id,
                    "live_architecture": live_architecture,
                    "used_byok": used_byok,
                    "run_config": run_config_overrides or {},
                },
                auto_resume_on_crash=False,
            )
            live_run = await run_repo.mark_running(
                app_id=app_id,
                run_id=run_id,
                worker_id=self._settings.worker_id,
                lease_ttl_seconds=self._settings.run_lease_ttl_seconds,
            )
            with suppress(Exception):
                await self._redis.acquire_or_refresh_lease(
                    str(run_id),
                    self._settings.worker_id,
                    self._settings.run_lease_ttl_seconds,
                )
            if include_tree_credentials:
                return live_run, agent_model, binding, byok_api_key, byok_api_base, tree_creds
            return live_run, agent_model, binding, byok_api_key, byok_api_base

    async def resolve_live_idle_timeout(
        self,
        *,
        app_id: uuid.UUID,
        agent_model: AgentModel,
    ) -> float:
        """Resolve effective idle timeout (seconds) bounded by `live_max_idle_timeout_seconds`."""
        agent_live = (agent_model.config or {}).get("live")
        agent_idle = (
            agent_live.get("idle_timeout_seconds")
            if isinstance(agent_live, dict)
            else None
        )
        app_idle: Optional[float] = None
        if agent_idle is None:
            async with self._db.session(app_id=app_id) as db_session:
                app_row = await db_session.get(AppModel, app_id)
                if app_row and isinstance(app_row.settings, dict):
                    app_idle = app_row.settings.get("live_idle_timeout_seconds")
        raw_val = (
            agent_idle
            if agent_idle is not None
            else (
                app_idle
                if app_idle is not None
                else self._settings.live_default_idle_timeout_seconds
            )
        )
        max_cap = float(self._settings.live_max_idle_timeout_seconds)
        return max(0.1, min(float(raw_val), max_cap))

    async def resolve_live_max_session_duration(
        self,
        *,
        app_id: uuid.UUID,
        agent_model: AgentModel,
    ) -> float:
        """Resolve effective max live session duration (seconds) bounded by `live_max_session_duration_seconds`."""
        agent_live = (agent_model.config or {}).get("live")
        agent_max = (
            agent_live.get("max_session_duration_seconds")
            if isinstance(agent_live, dict)
            else None
        )
        app_max: Optional[float] = None
        if agent_max is None:
            async with self._db.session(app_id=app_id) as db_session:
                app_row = await db_session.get(AppModel, app_id)
                if app_row and isinstance(app_row.settings, dict):
                    app_max = app_row.settings.get("live_max_session_duration_seconds")
        max_cap = float(self._settings.live_max_session_duration_seconds)
        raw_val = (
            agent_max
            if agent_max is not None
            else (app_max if app_max is not None else max_cap)
        )
        return max(0.1, min(float(raw_val), max_cap))

    async def live_heartbeat_loop(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        on_external_cancel: Callable[[], None],
    ) -> None:
        """Refresh Redis and PostgreSQL lease for an active Live BIDI Run and watch for external cancel."""
        worker_id = self._settings.worker_id
        ttl = self._settings.run_lease_ttl_seconds
        interval = self._settings.run_heartbeat_interval_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                if await self._redis.client.get(self._cancel_flag_key(run_id)) == "1":
                    on_external_cancel()
                    return
                await self._redis.acquire_or_refresh_lease(str(run_id), worker_id, ttl)
            except asyncio.CancelledError:
                raise
            except Exception as redis_err:
                logger.warning(
                    "Live heartbeat Redis check failed for run %s: %s",
                    run_id,
                    redis_err,
                )

            try:
                async with self._db.session(app_id=app_id) as db_session:
                    repo = RunRepository(db_session)
                    run = await repo.get_run(app_id, run_id)
                    if (
                        run.status == RunStatus.CANCELLING.value
                        or run.cancel_requested_at is not None
                    ):
                        on_external_cancel()
                        return
                    await repo.refresh_lease(
                        app_id=app_id,
                        run_id=run_id,
                        worker_id=worker_id,
                        lease_ttl_seconds=ttl,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as db_err:
                logger.warning(
                    "Live heartbeat DB lease refresh failed for run %s: %s",
                    run_id,
                    db_err,
                )

    async def finalize_live_run(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        agent_model: AgentModel,
        session_binding: AdkSessionBindingModel,
        usage_totals: TokenUsageTotals,
        last_seq: int,
        final_status: str = RunStatus.COMPLETED.value,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        live_metrics: Optional[dict[str, Any]] = None,
    ) -> None:
        """Finalize a WebSocket Live BIDI Run with real token metering and memory ingestion."""
        prompt_toks = usage_totals.prompt_tokens
        completion_toks = usage_totals.completion_tokens
        total_toks = usage_totals.total_tokens
        usage_breakdown = _build_usage_breakdown(agent_model, usage_totals)
        cost_micros = (
            sum(item["cost_usd_micros"] for item in usage_breakdown)
            if usage_breakdown
            else compute_cost_usd_micros(
                model_provider=agent_model.model_provider,
                model_name=agent_model.model_name,
                prompt_tokens=prompt_toks,
                completion_tokens=completion_toks,
            )
        )

        live_trial_owner: Optional[uuid.UUID] = None
        live_is_trial = False
        async with self._db.session(app_id=app_id) as db_session:
            repo = RunRepository(db_session)
            run_row = await repo.get_run(app_id, run_id)
            live_used_byok = bool((run_row.input_payload or {}).get("used_byok", False))
            if live_metrics:
                run_row.input_payload = {
                    **dict(run_row.input_payload or {}),
                    "live_metrics": dict(live_metrics),
                }
            if final_status == RunStatus.FAILED.value:
                await repo.mark_failed(
                    app_id=app_id,
                    run_id=run_id,
                    error_code=error_code or "LIVE_STREAM_ERROR",
                    error_message=error_message or "Live stream failed",
                    last_seq=last_seq,
                )
            elif final_status == RunStatus.CANCELLED.value:
                await repo.mark_cancelled(
                    app_id=app_id,
                    run_id=run_id,
                    last_seq=last_seq,
                    message=error_message or "Live stream closed",
                )
            else:
                await repo.mark_completed(
                    app_id=app_id,
                    run_id=run_id,
                    last_seq=last_seq,
                    prompt_tokens=prompt_toks,
                    completion_tokens=completion_toks,
                )
                await ConversationRepository(db_session).touch_last_message_at(
                    app_id, conversation_id
                )
            if total_toks > 0:
                record_usage_records_and_wallet(
                    db_session,
                    app_id=app_id,
                    user_id=user_id,
                    agent_model=agent_model,
                    conversation_id=conversation_id,
                    run_id=run_id,
                    breakdown=usage_breakdown,
                    total_tokens=total_toks,
                    total_cost_micros=cost_micros,
                )
            if final_status == RunStatus.COMPLETED.value:
                live_trial_owner, live_is_trial = await _deduct_wallet_usage_credits(
                    db_session,
                    app_id=app_id,
                    run_id=run_id,
                    model_name=agent_model.model_name,
                    total_tokens=total_toks,
                    cost_micros=cost_micros,
                    used_byok=live_used_byok,
                )

        with suppress(Exception):
            await self._redis.client.delete(self._redis.lease_key(str(run_id)))

        RUNS_COUNTER.labels(
            app_id=str(app_id),
            model_provider=agent_model.model_provider,
            status=final_status,
        ).inc()
        if live_metrics and isinstance(live_metrics.get("duration_seconds"), (int, float)):
            RUN_DURATION_SECONDS.labels(
                model_provider=agent_model.model_provider,
                status=final_status,
            ).observe(max(0.0, float(live_metrics["duration_seconds"])))
        if total_toks > 0:
            if self._rate_limiter is not None:
                await self._rate_limiter.record_tokens_consumed(
                    app_id=app_id,
                    tokens=total_toks,
                )
                if live_is_trial and live_trial_owner is not None:
                    await self._rate_limiter.record_trial_tokens_consumed(
                        owner_user_id=live_trial_owner,
                        tokens=total_toks,
                    )
            increment_prometheus_token_counters(
                app_id=app_id,
                default_provider=agent_model.model_provider,
                breakdown=usage_breakdown,
            )

        if final_status in (RunStatus.COMPLETED.value, RunStatus.CANCELLED.value):
            await self._maybe_enqueue_memory_ingestion(
                agent_model=agent_model,
                session_binding=session_binding,
            )
        if final_status == RunStatus.COMPLETED.value:
            await self._emit_run_webhook(
                app_id=app_id,
                event_type="run.completed",
                run_id=run_id,
                conversation_id=conversation_id,
                agent_id=agent_model.id,
                user_id=user_id,
                extra={
                    "prompt_tokens": prompt_toks,
                    "completion_tokens": completion_toks,
                    "total_tokens": total_toks,
                    "cost_usd_micros": cost_micros,
                },
            )

    async def start_run(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        user_message: Optional[str] = None,
        state: Optional[dict[str, Any]] = None,
        agui_input: Optional[RunAgentInput] = None,
        forwarded_props: Optional[dict[str, Any]] = None,
        file_ids: Optional[Sequence[uuid.UUID]] = None,
        auto_resume_on_crash: bool = False,
        parent_run_id: Optional[uuid.UUID] = None,
        idempotency_key: Optional[str] = None,
        headless_isolation: Optional[dict[str, Any]] = None,
    ) -> RunModel:
        """Create a Run record in PostgreSQL and launch its decoupled execution task."""
        idem_key = _normalize_idempotency_key(idempotency_key)
        explicit_file_ids = list(dict.fromkeys(file_ids or ()))
        idem_fingerprint: Optional[str] = None
        if idem_key is not None:
            agui_canonical = (
                json.loads(
                    agui_input.model_dump_json(by_alias=True, exclude_none=True)
                )
                if agui_input is not None
                else None
            )
            idem_fingerprint = _compute_idempotency_fingerprint(
                {
                    "op": "start_run",
                    "conversation_id": str(conversation_id),
                    "user_message": user_message,
                    "state": state,
                    "agui_input": agui_canonical,
                    "forwarded_props": forwarded_props,
                    "file_ids": [str(f) for f in explicit_file_ids],
                    "auto_resume_on_crash": bool(auto_resume_on_crash),
                    "parent_run_id": str(parent_run_id) if parent_run_id else None,
                }
            )

        async with self._db.session(app_id=app_id) as db_session:
            run_repo = RunRepository(db_session)
            if idem_key is not None:
                existing_run = await run_repo.find_by_idempotency_key(
                    app_id=app_id,
                    user_id=user_id,
                    idempotency_key=idem_key,
                )
                if existing_run is not None:
                    if existing_run.idempotency_fingerprint != idem_fingerprint:
                        raise ConflictError(
                            f"Idempotency-Key '{idem_key}' was already used with a different request payload"
                        )
                    return existing_run

            conv_repo = ConversationRepository(db_session)
            conv = await conv_repo.get_conversation(
                app_id=app_id,
                conversation_id=conversation_id,
                user_id=user_id,
            )
            used_byok = False
            resolved_provider: Optional[str] = None
            resolved_model_name: Optional[str] = None
            try:
                effective_agent = await AgentRepository.resolve_effective_agent(
                    self._db,
                    app_id=app_id,
                    agent_id=conv.agent_id,
                    db_session=db_session,
                )
                if effective_agent is not None:
                    resolved_agent, byok_key, _byok_base, tree_creds = (
                        await self.prepare_agent_runtime_context(
                            db_session,
                            app_id=app_id,
                            agent_model=effective_agent,
                        )
                    )
                    used_byok = _is_resolved_tree_fully_byok(
                        resolved_agent, byok_key, tree_creds
                    )
                    resolved_provider = resolved_agent.model_provider
                    resolved_model_name = resolved_agent.model_name
            except ResourceNotFoundError:
                pass
            if self._rate_limiter is not None:
                await self._rate_limiter.verify_run_quotas(
                    db_session,
                    app_id=app_id,
                    user_id=user_id,
                    used_byok=used_byok,
                    model_provider=resolved_provider,
                    model_name=resolved_model_name,
                    settings=self._settings,
                )
            binding = await self._session_adapter.ensure_session_for_conversation(
                db_session,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id=conv.agent_id,
                force_rotate=False,
            )

            referenced_fids = _collect_referenced_file_ids(explicit_file_ids, agui_input)
            if referenced_fids:
                owned_fids = set(
                    (
                        await db_session.scalars(
                            select(FileObjectModel.id).where(
                                FileObjectModel.app_id == app_id,
                                FileObjectModel.user_id == user_id,
                                FileObjectModel.id.in_(referenced_fids),
                            )
                        )
                    ).all()
                )
                for fid in referenced_fids:
                    if fid not in owned_fids:
                        raise ResourceNotFoundError("File", str(fid))

            run_id = uuid.uuid4()
            client_thread_id: Optional[str] = None
            client_run_id: Optional[str] = None
            client_parent_run_id: Optional[str] = None
            inherited_inv_id: Optional[str] = None
            linked_paused_run: Optional[RunModel] = None

            if agui_input is not None:
                client_thread_id = agui_input.thread_id
                client_run_id = agui_input.run_id
                client_parent_run_id = agui_input.parent_run_id

                forwarded = dict(forwarded_props) if isinstance(forwarded_props, dict) else {}
                forwarded.update(dict(agui_input.forwarded_props or {}))
                if explicit_file_ids:
                    forwarded["saas_file_ids"] = [str(f) for f in explicit_file_ids]
                if agui_input.resume and parent_run_id is None:
                    first_int_id = str(agui_input.resume[0].interrupt_id)
                    linked_paused_run = await run_repo.find_latest_paused_run(
                        app_id=app_id,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        interrupt_id=first_int_id,
                    )
                    if linked_paused_run is not None:
                        parent_run_id = linked_paused_run.id
                        inherited_inv_id = linked_paused_run.adk_invocation_id
                        if not client_parent_run_id:
                            client_parent_run_id = (
                                linked_paused_run.client_run_id
                                or str(linked_paused_run.id)
                            )
                        matched_reason = _extract_interrupt_reason_for_resume(
                            linked_paused_run.interrupt_payload,
                            list(agui_input.resume),
                        )
                        if matched_reason and "resume_reason" not in forwarded:
                            forwarded["resume_reason"] = matched_reason

                if parent_run_id is None and agui_input.parent_run_id:
                    try:
                        parent_run_id = uuid.UUID(str(agui_input.parent_run_id))
                    except ValueError:
                        pass

                effective_parent_str = (
                    client_parent_run_id
                    or (str(parent_run_id) if parent_run_id else None)
                )
                merged_state = dict(state) if isinstance(state, dict) else {}
                if isinstance(agui_input.state, dict):
                    merged_state.update(agui_input.state)
                updates: dict[str, Any] = {
                    "thread_id": str(conversation_id),
                    "run_id": str(run_id),
                    "parent_run_id": effective_parent_str,
                    "tools": list(agui_input.tools or []),
                    "context": list(agui_input.context or []),
                    "state": merged_state,
                    "forwarded_props": forwarded,
                }
                normalized_input = agui_input.model_copy(update=updates)
            else:
                msg_text = user_message or "Hello"
                if parent_run_id is not None:
                    client_parent_run_id = str(parent_run_id)
                normalized_input = RunAgentInput(
                    thread_id=str(conversation_id),
                    run_id=str(run_id),
                    parent_run_id=str(parent_run_id) if parent_run_id else None,
                    state=dict(state) if isinstance(state, dict) else {},
                    messages=[
                        UserMessage(
                            id=f"msg_{uuid.uuid4().hex[:12]}",
                            role="user",
                            content=msg_text,
                        )
                    ],
                    tools=[],
                    context=[],
                    forwarded_props={
                        **(dict(forwarded_props) if isinstance(forwarded_props, dict) else {}),
                        **(
                            {"saas_file_ids": [str(f) for f in explicit_file_ids]}
                            if explicit_file_ids
                            else {}
                        ),
                    },
                )

            input_dict = json.loads(
                normalized_input.model_dump_json(by_alias=True, exclude_none=True)
            )
            # Never trust any client-injected headless scope marker.
            input_dict.pop("__saas_headless__", None)
            if isinstance(headless_isolation, dict) and headless_isolation.get("headless"):
                input_dict["__saas_headless__"] = {
                    "headless": True,
                    "routine_id": str(headless_isolation.get("routine_id") or ""),
                    "block_ask_verdicts": bool(
                        headless_isolation.get("block_ask_verdicts", True)
                    ),
                    "allowed_secret_keys": [
                        str(k).strip()
                        for k in (headless_isolation.get("allowed_secret_keys") or ())
                        if str(k).strip()
                    ],
                }
            run_record = await run_repo.create_run(
                run_id=run_id,
                parent_run_id=parent_run_id,
                adk_invocation_id=inherited_inv_id,
                client_thread_id=client_thread_id,
                client_run_id=client_run_id,
                client_parent_run_id=client_parent_run_id,
                app_id=app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                agent_id=conv.agent_id,
                adk_session_id=binding.adk_session_id,
                input_payload=input_dict,
                auto_resume_on_crash=auto_resume_on_crash,
                idempotency_key=idem_key,
                idempotency_fingerprint=idem_fingerprint,
            )
            if linked_paused_run is not None:
                linked_paused_run.resumed_by_run_id = run_id
                linked_paused_run.updated_at = utcnow()
                await db_session.flush()

        if self._settings.enable_background_workers:
            self.spawn_worker_task(
                app_id=app_id,
                run_id=run_record.id,
                run_input=normalized_input,
            )
        else:
            await self.enqueue_run_dispatch(
                app_id=app_id,
                run_id=run_record.id,
                kind="run",
            )
        return run_record

    async def _hydrate_multimodal_run_input(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        run_input: RunAgentInput,
    ) -> RunAgentInput:
        """Resolve `/v1/files` references (`saas_file_ids`, `BinaryInputContent.id`, `saasfile://`) into inline AG-UI media parts."""
        forwarded = dict(run_input.forwarded_props or {})
        raw_explicit_ids = forwarded.get("saas_file_ids") or []
        explicit_ids: list[uuid.UUID] = []
        for raw_id in raw_explicit_ids:
            parsed = _parse_saas_file_ref(str(raw_id))
            if parsed is not None:
                explicit_ids.append(parsed)

        all_ids = _collect_referenced_file_ids(explicit_ids, run_input)
        if not all_ids:
            return run_input

        files_by_id: dict[uuid.UUID, tuple[FileObjectModel, bytes]] = {}
        blob_store = None
        async with self._db.session(app_id=app_id) as db_session:
            rows = (
                await db_session.scalars(
                    select(FileObjectModel).where(
                        FileObjectModel.app_id == app_id,
                        FileObjectModel.user_id == user_id,
                        FileObjectModel.id.in_(all_ids),
                    )
                )
            ).all()
            for rec in rows:
                raw_bytes: Optional[bytes] = None
                if rec.storage_backend == "postgres":
                    raw_bytes = rec.content_bytes
                elif rec.storage_key:
                    if blob_store is None:
                        blob_store = create_blob_store(self._settings)
                    if blob_store is not None:
                        raw_bytes = await blob_store.get_bytes(key=rec.storage_key)
                if raw_bytes is not None:
                    files_by_id[rec.id] = (rec, raw_bytes)

        updated_messages: list[Any] = []
        for msg in run_input.messages or ():
            content = getattr(msg, "content", None)
            if isinstance(content, list):
                new_items: list[Any] = []
                changed = False
                for item in content:
                    fid: Optional[uuid.UUID] = None
                    if isinstance(item, BinaryInputContent) and not item.data:
                        fid = _parse_saas_file_ref(item.id) or _parse_saas_file_ref(item.url)
                    elif isinstance(
                        item,
                        (ImageInputContent, AudioInputContent, VideoInputContent, DocumentInputContent),
                    ):
                        src = getattr(item, "source", None)
                        if isinstance(src, InputContentUrlSource) and str(src.value).startswith("saasfile://"):
                            fid = _parse_saas_file_ref(src.value)
                    if fid is not None and fid in files_by_id:
                        rec, raw_bytes = files_by_id[fid]
                        new_items.append(
                            _build_agui_media_part(
                                raw_bytes=raw_bytes,
                                mime_type=rec.content_type,
                                filename=rec.filename,
                            )
                        )
                        changed = True
                    else:
                        new_items.append(item)
                updated_messages.append(
                    msg.model_copy(update={"content": new_items}) if changed else msg
                )
            else:
                updated_messages.append(msg)

        if explicit_ids:
            attached_parts = [
                _build_agui_media_part(
                    raw_bytes=files_by_id[fid][1],
                    mime_type=files_by_id[fid][0].content_type,
                    filename=files_by_id[fid][0].filename,
                )
                for fid in explicit_ids
                if fid in files_by_id
            ]
            if attached_parts:
                for idx in range(len(updated_messages) - 1, -1, -1):
                    msg = updated_messages[idx]
                    if getattr(msg, "role", None) == "user":
                        cur_content = getattr(msg, "content", None)
                        if isinstance(cur_content, str):
                            parts_list: list[Any] = (
                                [TextInputContent(text=cur_content)] if cur_content else []
                            )
                        elif isinstance(cur_content, list):
                            parts_list = list(cur_content)
                        else:
                            parts_list = []
                        parts_list.extend(attached_parts)
                        updated_messages[idx] = msg.model_copy(update={"content": parts_list})
                        break

        return run_input.model_copy(update={"messages": updated_messages})

    async def _run_with_semaphore(self, coro: Awaitable[None]) -> None:
        async with self._run_semaphore:
            await coro

    async def enqueue_run_dispatch(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        kind: str = "run",
        adk_invocation_id: Optional[str] = None,
        parent_run_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Push a lightweight dispatch descriptor to Redis for a dedicated Worker node."""
        payload = {
            "kind": kind,
            "app_id": str(app_id),
            "run_id": str(run_id),
            "adk_invocation_id": adk_invocation_id,
            "parent_run_id": str(parent_run_id) if parent_run_id else None,
        }
        try:
            await self._redis.client.rpush(
                self._redis.RUN_DISPATCH_QUEUE_KEY,
                json.dumps(payload),
            )
        except Exception as exc:
            logger.warning(
                "Failed to enqueue run %s to Redis dispatch queue (PG sweeper will recover): %s",
                run_id,
                exc,
            )

    def start_run_queue_consumer(self) -> None:
        """Start consuming queued Runs dispatched by API-only nodes via Redis."""
        if self._queue_consumer_task is None or self._queue_consumer_task.done():
            self._draining = False
            self._queue_consumer_task = asyncio.create_task(
                self._run_queue_consumer_loop(),
                name="run-dispatch-queue-consumer",
            )

    async def _dispatch_claimed_queued_run(self, payload: dict[str, Any]) -> bool:
        """Atomically claim a queued Run in PostgreSQL and launch it on this Worker."""
        raw_app_id = payload.get("app_id")
        raw_run_id = payload.get("run_id")
        if not raw_app_id or not raw_run_id:
            return False
        app_id = uuid.UUID(str(raw_app_id))
        run_id = uuid.UUID(str(raw_run_id))
        kind = str(payload.get("kind") or "run")
        adk_invocation_id = payload.get("adk_invocation_id")
        raw_parent_id = payload.get("parent_run_id")
        parent_run_id = uuid.UUID(str(raw_parent_id)) if raw_parent_id else None

        async with self._db.session(app_id=app_id) as db_session:
            claimed = await RunRepository(db_session).claim_queued_run(
                app_id=app_id,
                run_id=run_id,
                worker_id=self._settings.worker_id,
                lease_ttl_seconds=self._settings.run_lease_ttl_seconds,
            )
        if claimed is None:
            return False

        if kind == "invocation_resume" and adk_invocation_id:
            self.spawn_invocation_resume_task(
                app_id=app_id,
                run_id=run_id,
                adk_invocation_id=str(adk_invocation_id),
                parent_run_id=parent_run_id,
            )
        else:
            run_input = RunAgentInput.model_validate(claimed.input_payload)
            self.spawn_worker_task(
                app_id=app_id,
                run_id=run_id,
                run_input=run_input,
            )
        return True

    async def _run_queue_consumer_loop(self) -> None:
        while not self._draining:
            try:
                if len(self._active_tasks) >= self._max_concurrent_runs:
                    await asyncio.sleep(0.05)
                    continue
                item = await self._redis.client.blpop(
                    self._redis.RUN_DISPATCH_QUEUE_KEY,
                    timeout=1,
                )
                if not item:
                    continue
                _key, raw = item
                payload = json.loads(raw) if isinstance(raw, str) else json.loads(raw.decode("utf-8"))
                if isinstance(payload, dict):
                    await self._dispatch_claimed_queued_run(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Error in run dispatch queue consumer: %s", exc, exc_info=True)
                await asyncio.sleep(0.5)

    def spawn_worker_task(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        run_input: RunAgentInput,
    ) -> None:
        """Spawn a detached asyncio task for the Run so HTTP/SSE disconnects never kill it."""
        task = asyncio.create_task(
            self._run_with_semaphore(
                self._execute_run_task(
                    app_id=app_id,
                    run_id=run_id,
                    run_input=run_input,
                )
            ),
            name=f"run-worker-{run_id}",
        )
        self._active_tasks[run_id] = task
        task.add_done_callback(lambda _t: self._active_tasks.pop(run_id, None))

    def spawn_invocation_resume_task(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        adk_invocation_id: str,
        parent_run_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Spawn an official ADK `Runner.run_async(..., invocation_id=...)` resumption task."""
        task = asyncio.create_task(
            self._run_with_semaphore(
                self._execute_invocation_resume_task(
                    app_id=app_id,
                    run_id=run_id,
                    adk_invocation_id=adk_invocation_id,
                    parent_run_id=parent_run_id,
                )
            ),
            name=f"run-inv-resume-{run_id}",
        )
        self._active_tasks[run_id] = task
        task.add_done_callback(lambda _t: self._active_tasks.pop(run_id, None))

    async def request_cancel(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> RunModel:
        """Request immediate cancellation of a Run and emit AG-UI 1.0 `RUN_FINISHED(outcome.type='cancelled')`."""
        # Signal cancel immediately in Redis/scope for any active worker loop,
        # while relying on Postgres FOR UPDATE row locking to arbitrate QUEUED vs RUNNING.
        await self._redis.client.set(
            self._cancel_flag_key(run_id),
            "1",
            ex=self._settings.redis_stream_ttl_seconds,
        )
        abort_sig = self._abort_signals.get(run_id)
        scope = self._cancel_scopes.get(run_id)
        self._trigger_cooperative_cancel(run_id, scope, abort_sig)

        emitted_outbox = False
        async with self._db.session(app_id=app_id) as db_session:
            run_repo = RunRepository(db_session)
            updated_run, prev_status, prev_last_seq = await run_repo.request_cancel_atomic(
                app_id=app_id,
                run_id=run_id,
                user_id=user_id,
            )
            conv_id = updated_run.conversation_id

            # If the Run was queued or paused (no active worker loop), append AG-UI 1.0
            # cancelled events in the same transaction as the CANCELLED status transition.
            if prev_status in (RunStatus.QUEUED.value, RunStatus.PAUSED.value):
                if prev_last_seq == 0:
                    start_evt = RunStartedEvent(
                        type=EventType.RUN_STARTED,
                        thread_id=str(conv_id),
                        run_id=str(run_id),
                        parent_run_id=updated_run.client_parent_run_id
                        or (str(updated_run.parent_run_id) if updated_run.parent_run_id else None),
                        protocol_version=PROTOCOL_VERSION,
                    )
                    await run_repo.append_outbox_event(
                        app_id=app_id,
                        conversation_id=conv_id,
                        run_id=run_id,
                        event_type=EventType.RUN_STARTED.value,
                        payload=json.loads(
                            start_evt.model_dump_json(by_alias=True, exclude_none=True)
                        ),
                        is_checkpoint=True,
                        allow_on_cancelled=True,
                    )
                cancel_fin_evt = RunFinishedEvent(
                    type=EventType.RUN_FINISHED,
                    thread_id=str(conv_id),
                    run_id=str(run_id),
                    outcome=RunFinishedCancelledOutcome(type="cancelled"),
                )
                await run_repo.append_outbox_event(
                    app_id=app_id,
                    conversation_id=conv_id,
                    run_id=run_id,
                    event_type=EventType.RUN_FINISHED.value,
                    payload=json.loads(
                        cancel_fin_evt.model_dump_json(by_alias=True, exclude_none=True)
                    ),
                    is_checkpoint=True,
                    allow_on_cancelled=True,
                )
                emitted_outbox = True

        if emitted_outbox:
            await self._event_engine.relay_outbox_for_run(run_id)

        if prev_status == RunStatus.PAUSED.value:
            try:
                async with self._db.session(app_id=app_id) as db_session:
                    binding = await ConversationRepository(
                        db_session
                    ).get_verified_session_binding(
                        app_id=app_id,
                        adk_session_id=updated_run.adk_session_id,
                        user_id=updated_run.user_id,
                    )
                from google.adk.sessions.base_session_service import GetSessionConfig

                guarded_proxy = self._session_adapter.build_guarded_proxy(binding)
                adk_sess = await guarded_proxy.get_session(
                    app_name=binding.adk_app_name,
                    user_id=binding.adk_user_id,
                    session_id=binding.adk_session_id,
                    config=GetSessionConfig(num_recent_events=0),
                )
                if adk_sess is not None and (adk_sess.state or {}).get("_ag_ui_open_interrupts"):
                    from google.adk.events.event import Event as ADKEvent
                    from google.adk.events.event_actions import EventActions

                    await guarded_proxy.append_event(
                        adk_sess,
                        ADKEvent(
                            invocation_id=f"state_update_{uuid.uuid4().hex[:8]}",
                            author="user",
                            actions=EventActions(
                                state_delta={"_ag_ui_open_interrupts": {}}
                            ),
                        ),
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to clear _ag_ui_open_interrupts while cancelling paused run %s: %s",
                    run_id,
                    exc,
                )

        await self._redis.client.publish(
            self._redis.control_channel(str(run_id)),
            "CANCEL",
        )

        async with self._db.session(app_id=app_id) as db_session:
            return await RunRepository(db_session).get_run(app_id, run_id)

    async def resume_paused_run(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        run_id: uuid.UUID,
        confirmed: bool = True,
        payload: Optional[dict[str, Any]] = None,
        interrupt_id: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        resume_status: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> RunModel:
        """Create a NEW resumption Run linked via `parent_run_id` and AG-UI 1.0 `RunAgentInput.resume`."""
        idem_key = _normalize_idempotency_key(idempotency_key)
        idem_fingerprint: Optional[str] = None
        if idem_key is not None:
            idem_fingerprint = _compute_idempotency_fingerprint(
                {
                    "op": "resume_run",
                    "run_id": str(run_id),
                    "confirmed": bool(confirmed),
                    "payload": payload or {},
                    "interrupt_id": interrupt_id,
                    "tool_call_id": tool_call_id,
                    "resume_status": resume_status,
                }
            )

        inv_resume_target: Optional[tuple[uuid.UUID, str, uuid.UUID]] = None
        inv_resumed_run: Optional[RunModel] = None
        async with self._db.session(app_id=app_id) as db_session:
            run_repo = RunRepository(db_session)
            if idem_key is not None:
                existing_run = await run_repo.find_by_idempotency_key(
                    app_id=app_id,
                    user_id=user_id,
                    idempotency_key=idem_key,
                )
                if existing_run is not None:
                    if existing_run.idempotency_fingerprint != idem_fingerprint:
                        raise ConflictError(
                            f"Idempotency-Key '{idem_key}' was already used with a different request payload"
                        )
                    return existing_run
            original_run = await run_repo.get_run(app_id, run_id, user_id=user_id)

            # Case A: Resuming a crashed ADK workflow invocation via `adk_invocation_id`
            if (
                original_run.status == RunStatus.FAILED.value
                and original_run.adk_invocation_id
            ):
                new_run_id = uuid.uuid4()
                prior_input = RunAgentInput.model_validate(original_run.input_payload)
                resumed_input = prior_input.model_copy(
                    update={
                        "thread_id": str(original_run.conversation_id),
                        "run_id": str(new_run_id),
                        "parent_run_id": str(original_run.id),
                    }
                )
                new_run = await run_repo.create_run(
                    run_id=new_run_id,
                    parent_run_id=original_run.id,
                    adk_invocation_id=original_run.adk_invocation_id,
                    app_id=app_id,
                    user_id=user_id,
                    conversation_id=original_run.conversation_id,
                    agent_id=original_run.agent_id,
                    adk_session_id=original_run.adk_session_id,
                    input_payload=json.loads(
                        resumed_input.model_dump_json(by_alias=True, exclude_none=True)
                    ),
                    auto_resume_on_crash=original_run.auto_resume_on_crash,
                    idempotency_key=idem_key,
                    idempotency_fingerprint=idem_fingerprint,
                )
                original_run.resumed_by_run_id = new_run_id
                await db_session.flush()
                inv_resume_target = (
                    new_run.id,
                    original_run.adk_invocation_id,
                    original_run.id,
                )
                inv_resumed_run = new_run
            else:
                # Case B: Resuming a paused AG-UI 1.0 Interrupt Run (HITL confirmation or LRO tool)
                if original_run.status != RunStatus.PAUSED.value:
                    raise InvalidStateTransitionError(
                        f"Cannot resume Run '{run_id}' in status '{original_run.status}' (must be 'paused' or resumable 'failed')"
                    )

                interrupt_data = original_run.interrupt_payload or {}
                interrupts_list: list[dict[str, Any]] = []
                if isinstance(interrupt_data.get("interrupts"), list):
                    interrupts_list = interrupt_data["interrupts"]
                elif interrupt_data:
                    interrupts_list = [interrupt_data]

                first_int = interrupts_list[0] if interrupts_list else {}
                resolved_interrupt_id = (
                    interrupt_id
                    or tool_call_id
                    or first_int.get("id")
                    or first_int.get("toolCallId")
                    or first_int.get("tool_call_id")
                )
                if not resolved_interrupt_id:
                    raise InvalidStateTransitionError(
                        "Paused Run has no interruptId to resume"
                    )

                int_reason = first_int.get("reason", "confirmation")
                entry_status = resume_status or ("resolved" if confirmed else "cancelled")
                if int_reason == "confirmation":
                    entry_payload: Any = {
                        "confirmed": confirmed if entry_status == "resolved" else False,
                        "payload": payload or {},
                    }
                elif int_reason == "confirm_changes":
                    entry_payload = {
                        "accepted": confirmed if entry_status == "resolved" else False,
                        **(payload or {}),
                    }
                elif int_reason == "human_input":
                    entry_payload = payload if payload else {"confirmed": confirmed}
                elif int_reason == "user_choice":
                    if isinstance(payload, dict) and "choice" in payload:
                        entry_payload = payload
                    elif isinstance(payload, dict) and payload:
                        entry_payload = payload
                    else:
                        entry_payload = {"confirmed": confirmed}
                elif int_reason == "credential":
                    entry_payload = payload if isinstance(payload, dict) else {}
                else:
                    entry_payload = (
                        payload
                        if payload
                        else {"status": "completed", "confirmed": confirmed}
                    )

                resume_entry = ResumeEntry(
                    interrupt_id=str(resolved_interrupt_id),
                    status=entry_status,  # type: ignore[arg-type]
                    payload=entry_payload,
                )

                new_run_id = uuid.uuid4()
                prior_input = RunAgentInput.model_validate(original_run.input_payload)
                forwarded = dict(prior_input.forwarded_props or {})
                forwarded["resume_reason"] = int_reason
                resumed_input = prior_input.model_copy(
                    update={
                        "thread_id": str(original_run.conversation_id),
                        "run_id": str(new_run_id),
                        "parent_run_id": str(original_run.id),
                        "resume": [resume_entry],
                        "forwarded_props": forwarded,
                    }
                )

                new_run = await run_repo.create_run(
                    run_id=new_run_id,
                    parent_run_id=original_run.id,
                    client_parent_run_id=str(original_run.id),
                    adk_invocation_id=original_run.adk_invocation_id,
                    app_id=app_id,
                    user_id=user_id,
                    conversation_id=original_run.conversation_id,
                    agent_id=original_run.agent_id,
                    adk_session_id=original_run.adk_session_id,
                    input_payload=json.loads(
                        resumed_input.model_dump_json(by_alias=True, exclude_none=True)
                    ),
                    auto_resume_on_crash=original_run.auto_resume_on_crash,
                    idempotency_key=idem_key,
                    idempotency_fingerprint=idem_fingerprint,
                )
                original_run.resumed_by_run_id = new_run_id
                original_run.updated_at = utcnow()
                await db_session.flush()

        if inv_resume_target is not None and inv_resumed_run is not None:
            if self._settings.enable_background_workers:
                self.spawn_invocation_resume_task(
                    app_id=app_id,
                    run_id=inv_resume_target[0],
                    adk_invocation_id=inv_resume_target[1],
                    parent_run_id=inv_resume_target[2],
                )
            else:
                await self.enqueue_run_dispatch(
                    app_id=app_id,
                    run_id=inv_resume_target[0],
                    kind="invocation_resume",
                    adk_invocation_id=inv_resume_target[1],
                    parent_run_id=inv_resume_target[2],
                )
            return inv_resumed_run

        if self._settings.enable_background_workers:
            self.spawn_worker_task(
                app_id=app_id,
                run_id=new_run.id,
                run_input=resumed_input,
            )
        else:
            await self.enqueue_run_dispatch(
                app_id=app_id,
                run_id=new_run.id,
                kind="run",
            )
        return new_run

    async def _heartbeat_loop(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        cancel_scope: CancelScope,
        abort_signal: Optional[asyncio.Event] = None,
    ) -> None:
        """Refresh Redis and PostgreSQL lease every 5s and watch for cancel requests."""
        worker_id = self._settings.worker_id
        ttl = self._settings.run_lease_ttl_seconds
        interval = self._settings.run_heartbeat_interval_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                if await self._redis.client.get(self._cancel_flag_key(run_id)) == "1":
                    self._trigger_cooperative_cancel(run_id, cancel_scope, abort_signal)
                    return
                await self._redis.acquire_or_refresh_lease(str(run_id), worker_id, ttl)
            except asyncio.CancelledError:
                raise
            except Exception as redis_err:
                logger.warning("Heartbeat Redis check failed for run %s: %s", run_id, redis_err)

            try:
                async with self._db.session(app_id=app_id) as db_session:
                    repo = RunRepository(db_session)
                    run = await repo.get_run(app_id, run_id)
                    if run.status == RunStatus.CANCELLING.value or run.cancel_requested_at is not None:
                        self._trigger_cooperative_cancel(run_id, cancel_scope, abort_signal)
                        return
                    await repo.refresh_lease(
                        app_id=app_id,
                        run_id=run_id,
                        worker_id=worker_id,
                        lease_ttl_seconds=ttl,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as db_err:
                logger.warning("Heartbeat DB lease refresh failed for run %s: %s", run_id, db_err)

    async def _execute_run_task(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        run_input: RunAgentInput,
    ) -> None:
        """Background worker coroutine executing an ADK Run independently of SSE connections."""
        worker_id = self._settings.worker_id
        ttl = self._settings.run_lease_ttl_seconds

        acquired = await self._redis.acquire_or_refresh_lease(
            str(run_id), worker_id, ttl
        )
        if not acquired:
            logger.warning("Run %s already leased by another worker", run_id)
            return

        async with self._db.session(app_id=app_id) as db_session:
            run_repo = RunRepository(db_session)
            conv_repo = ConversationRepository(db_session)

            run = await run_repo.mark_running(
                app_id=app_id,
                run_id=run_id,
                worker_id=worker_id,
                lease_ttl_seconds=ttl,
            )
            if run.status != RunStatus.RUNNING.value:
                await self._redis.release_lease(str(run_id), worker_id)
                return
            session_binding = await conv_repo.get_verified_session_binding(
                app_id=app_id,
                adk_session_id=run.adk_session_id,
                user_id=run.user_id,
            )
            run_agent_id = run.agent_id
            conversation_id = run.conversation_id
            run_user_id = run.user_id
            initial_last_seq = run.last_event_seq
            parent_run_id_str = run.client_parent_run_id or (
                str(run.parent_run_id) if run.parent_run_id else None
            )
            inherited_inv_id = run.adk_invocation_id
            run_input_payload = run.input_payload if isinstance(run.input_payload, dict) else {}
            raw_headless = run_input_payload.get("__saas_headless__")
            headless_meta = (
                raw_headless
                if isinstance(raw_headless, dict) and raw_headless.get("headless")
                else None
            )

        async with self._db.session(app_id=app_id) as db_session:
            agent_model = await AgentRepository.resolve_effective_agent(
                self._db, app_id=app_id, agent_id=run_agent_id, db_session=db_session
            )
            agent_model, byok_api_key, byok_api_base, tree_provider_credentials = (
                await self.prepare_agent_runtime_context(
                    db_session,
                    app_id=app_id,
                    agent_model=agent_model,
                )
            )
            app_row = await db_session.get(AppModel, app_id)
            user_external_sub = await db_session.scalar(
                select(UserModel.external_sub).where(
                    UserModel.id == run_user_id,
                    UserModel.app_id == app_id,
                )
            )
            custom_timeout = (app_row.settings or {}).get("run_timeout_seconds") if app_row else None
            run_timeout_seconds = max(
                1,
                int(
                    custom_timeout
                    if custom_timeout is not None
                    else self._settings.default_run_execution_timeout_seconds
                ),
            )

        allowed_scoped_keys = self._runner_adapter.resolve_allowed_scoped_state_keys(
            agent_model.config or {}
        )
        sanitizer = AGUIEventSanitizer.from_agent_config(
            agent_model.config,
            allowed_scoped_state_keys=allowed_scoped_keys,
        )
        usage_totals = TokenUsageTotals()
        usage_plugin = UsageMeteringPlugin(totals=usage_totals)
        cancel_scope = CancelScope()
        abort_signal = asyncio.Event()
        self._cancel_scopes[run_id] = cancel_scope
        self._abort_signals[run_id] = abort_signal
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(
                app_id=app_id,
                run_id=run_id,
                cancel_scope=cancel_scope,
                abort_signal=abort_signal,
            )
        )

        last_seq = initial_last_seq
        event_pub = self._event_engine.create_run_publisher(
            app_id=app_id,
            conversation_id=conversation_id,
            run_id=run_id,
            initial_last_seq=initial_last_seq,
        )
        paused_interrupt_payload: Optional[dict[str, Any]] = None
        pending_run_finished: Optional[RunFinishedEvent] = None
        saw_terminal_event = False
        saw_error_event: Optional[RunErrorEvent] = None

        cred_inv_id = (
            inherited_inv_id
            if (
                getattr(run_input, "resume", None)
                and isinstance(run_input.forwarded_props, dict)
                and run_input.forwarded_props.get("resume_reason") == "credential"
            )
            else None
        )

        extra_tools = (
            self._build_extra_tools_for_agent(
                app_id=app_id,
                agent_model=agent_model,
            )
            if getattr(self._runner_adapter, "_knowledge_service", None) is None
            else []
        )
        delegation_coordinator = self._build_delegation_coordinator(
            app_id=app_id,
            user_id=run_user_id,
            agent_model=agent_model,
            run_timeout_seconds=run_timeout_seconds,
        )
        try:
            run_started_mono = time.monotonic()
            ttft_recorded = False
            async with AsyncExitStack() as _run_stack:
                await _run_stack.enter_async_context(asyncio.timeout(run_timeout_seconds))
                _run_stack.enter_context(cancel_scope)
                from saas_agent.agent_runtime.a2ui_service import bind_a2ui_run_runtime

                _run_stack.enter_context(
                    bind_a2ui_run_runtime(
                        run_deadline_monotonic=run_started_mono + float(run_timeout_seconds),
                        run_id=str(run_id),
                    )
                )
                _run_stack.enter_context(
                    bind_otel_app_context(
                        app_id=app_id,
                        user_id=run_user_id,
                        run_id=run_id,
                        conversation_id=conversation_id,
                    )
                )
                _run_stack.enter_context(
                    bind_sandbox_runtime(
                        SandboxRuntimeBinding(
                            app_id=app_id,
                            user_id=run_user_id,
                            adk_session_id=session_binding.adk_session_id,
                            conversation_id=conversation_id,
                            agent_id=run_agent_id,
                            run_id=run_id,
                            sandbox_manager=self._sandbox_manager,
                            headless=bool(headless_meta),
                            headless_block_ask=(
                                bool(headless_meta.get("block_ask_verdicts", True))
                                if headless_meta
                                else True
                            ),
                            allowed_secret_keys=(
                                frozenset(
                                    str(k).strip()
                                    for k in (headless_meta.get("allowed_secret_keys") or ())
                                    if str(k).strip()
                                )
                                if headless_meta is not None
                                and "allowed_secret_keys" in headless_meta
                                else None
                            ),
                        )
                    )
                )
                _run_stack.enter_context(bind_delegation_runtime(delegation_coordinator))
                hydrated_run_input = await self._hydrate_multimodal_run_input(
                    app_id=app_id,
                    user_id=run_user_id,
                    run_input=run_input,
                )
                invariant_monitor = RunStreamInvariantMonitor(
                    run_id=run_id,
                    model_provider=agent_model.model_provider,
                    started_mono=run_started_mono,
                )
                async for raw_event in self._runner_adapter.run_agui_stream(
                    agent_model=agent_model,
                    session_binding=session_binding,
                    run_input=hydrated_run_input,
                    api_key=byok_api_key,
                    api_base=byok_api_base,
                    provider_credentials=tree_provider_credentials,
                    extra_tools=extra_tools or None,
                    extra_plugins=[usage_plugin],
                    credential_resume_invocation_id=cred_inv_id,
                    abort_signal=abort_signal,
                    system_state=(
                        {"system:external_sub": str(user_external_sub)}
                        if user_external_sub
                        else None
                    ),
                ):
                    if await self._redis.client.get(self._cancel_flag_key(run_id)) == "1":
                        self._trigger_cooperative_cancel(run_id, cancel_scope, abort_signal)
                        break

                    safe_events = sanitizer.process_event(raw_event)
                    for safe_evt in safe_events:
                        with suppress(Exception):
                            invariant_monitor.observe(safe_evt)
                        if not ttft_recorded:
                            ev_type_val = (
                                safe_evt.type.value
                                if isinstance(safe_evt.type, EventType)
                                else str(getattr(safe_evt, "type", ""))
                            )
                            if ev_type_val in _TTFT_EVENT_TYPES:
                                RUN_TTFT_SECONDS.labels(
                                    model_provider=agent_model.model_provider
                                ).observe(max(0.0, time.monotonic() - run_started_mono))
                                ttft_recorded = True
                        # Attach parentRunId onto RUN_STARTED when this Run is a resume/child Run
                        if (
                            isinstance(safe_evt, RunStartedEvent)
                            and parent_run_id_str
                            and not safe_evt.parent_run_id
                        ):
                            safe_evt = safe_evt.model_copy(
                                update={"parent_run_id": parent_run_id_str}
                            )

                        if isinstance(safe_evt, RunFinishedEvent):
                            outcome_obj = safe_evt.outcome
                            outcome_type = getattr(outcome_obj, "type", None) or (
                                outcome_obj.get("type") if isinstance(outcome_obj, dict) else None
                            )
                            if outcome_type == "interrupt":
                                agui_usage = _build_agui_token_usage(agent_model, usage_totals)
                                if agui_usage is not None and safe_evt.usage is None:
                                    safe_evt = safe_evt.model_copy(update={"usage": agui_usage})
                                latest_inv_id = await self._runner_adapter.extract_latest_invocation_id(
                                    session_binding
                                )
                                if hasattr(outcome_obj, "model_dump"):
                                    paused_interrupt_payload = outcome_obj.model_dump(
                                        by_alias=True, exclude_none=True
                                    )
                                elif isinstance(outcome_obj, dict):
                                    paused_interrupt_payload = outcome_obj

                                async def _finalize_paused(db_sess, seq: int) -> None:
                                    repo = RunRepository(db_sess)
                                    if latest_inv_id:
                                        await repo.set_adk_invocation_id(
                                            app_id=app_id,
                                            run_id=run_id,
                                            adk_invocation_id=latest_inv_id,
                                        )
                                    await repo.mark_paused(
                                        app_id=app_id,
                                        run_id=run_id,
                                        interrupt_payload=paused_interrupt_payload or {},
                                        checkpoint_seq=seq,
                                    )

                                seq_evt = await event_pub.publish(
                                    event=safe_evt,
                                    after_append=_finalize_paused,
                                )
                                last_seq = seq_evt.seq
                                saw_terminal_event = True
                                await self._emit_run_webhook(
                                    app_id=app_id,
                                    event_type="run.paused",
                                    run_id=run_id,
                                    conversation_id=conversation_id,
                                    agent_id=agent_model.id,
                                    user_id=run_user_id,
                                    extra={"interrupt": paused_interrupt_payload or {}},
                                )
                            else:
                                # Defer non-interrupt RUN_FINISHED until loop finishes so
                                # cancellation check, invocation_id, usage, and mark_completed
                                # commit atomically with RUN_FINISHED.
                                pending_run_finished = safe_evt
                            continue

                        if isinstance(safe_evt, RunErrorEvent):
                            agui_usage = _build_agui_token_usage(agent_model, usage_totals)
                            if agui_usage is not None and safe_evt.usage is None:
                                safe_evt = safe_evt.model_copy(update={"usage": agui_usage})
                            saw_error_event = safe_evt
                            latest_inv_id = await self._runner_adapter.extract_latest_invocation_id(
                                session_binding
                            )

                            async def _finalize_stream_error(db_sess, seq: int) -> None:
                                repo = RunRepository(db_sess)
                                if latest_inv_id:
                                    await repo.set_adk_invocation_id(
                                        app_id=app_id,
                                        run_id=run_id,
                                        adk_invocation_id=latest_inv_id,
                                    )
                                await repo.mark_failed(
                                    app_id=app_id,
                                    run_id=run_id,
                                    error_code=safe_evt.code or "AGENT_EXECUTION_ERROR",
                                    error_message=safe_evt.message,
                                    last_seq=seq,
                                )

                            seq_evt = await event_pub.publish(
                                event=safe_evt,
                                after_append=_finalize_stream_error,
                            )
                            last_seq = seq_evt.seq
                            saw_terminal_event = True
                            await self._emit_run_webhook(
                                app_id=app_id,
                                event_type="run.failed",
                                run_id=run_id,
                                conversation_id=conversation_id,
                                agent_id=agent_model.id,
                                user_id=run_user_id,
                                extra={
                                    "error_code": safe_evt.code or "AGENT_EXECUTION_ERROR",
                                    "error_message": safe_evt.message,
                                },
                            )
                            continue

                        seq_evt = await event_pub.publish(
                            event=safe_evt,
                        )
                        last_seq = seq_evt.seq

            # Capture ADK invocation_id from DatabaseSessionService
            latest_inv_id = await self._runner_adapter.extract_latest_invocation_id(
                session_binding
            )

            # 1. Handle Cancellation -> AG-UI 1.0 RunFinishedEvent(outcome=RunFinishedCancelledOutcome(type="cancelled"))
            is_cancelled = (
                cancel_scope.cancel_called
                or await self._redis.client.get(self._cancel_flag_key(run_id)) == "1"
            )
            if is_cancelled:
                if saw_terminal_event:
                    return
                for flush_evt in sanitizer.flush_Before_terminal():
                    seq_evt = await event_pub.publish(
                        event=flush_evt,
                    )
                    last_seq = seq_evt.seq

                agui_usage = _build_agui_token_usage(agent_model, usage_totals)
                cancel_fin_evt = RunFinishedEvent(
                    type=EventType.RUN_FINISHED,
                    thread_id=str(conversation_id),
                    run_id=str(run_id),
                    outcome=RunFinishedCancelledOutcome(type="cancelled"),
                    usage=agui_usage,
                )

                async def _finalize_cancelled(db_sess, seq: int) -> None:
                    repo = RunRepository(db_sess)
                    if latest_inv_id:
                        await repo.set_adk_invocation_id(
                            app_id=app_id,
                            run_id=run_id,
                            adk_invocation_id=latest_inv_id,
                        )
                    await repo.mark_cancelled(
                        app_id=app_id,
                        run_id=run_id,
                        last_seq=seq,
                    )

                seq_evt = await event_pub.publish(
                    event=cancel_fin_evt,
                    after_append=_finalize_cancelled,
                )
                last_seq = seq_evt.seq
                saw_terminal_event = True
                await self._maybe_enqueue_memory_ingestion(
                    agent_model=agent_model,
                    session_binding=session_binding,
                    force_memory_enabled=delegation_coordinator.used_memory,
                )
                await self._emit_run_webhook(
                    app_id=app_id,
                    event_type="run.cancelled",
                    run_id=run_id,
                    conversation_id=conversation_id,
                    agent_id=agent_model.id,
                    user_id=run_user_id,
                )
                return

            # 2. If ADKAgent emitted a RunErrorEvent in-stream, status was already persisted atomically
            if saw_error_event is not None:
                return

            # 3. Handle AG-UI 1.0 Interrupt Pause (already persisted atomically with RUN_FINISHED(interrupt))
            if paused_interrupt_payload is not None:
                await self._maybe_enqueue_memory_ingestion(
                    agent_model=agent_model,
                    session_binding=session_binding,
                    force_memory_enabled=delegation_coordinator.used_memory,
                )
                return

            # 4. Normal Completion
            for flush_evt in sanitizer.flush_Before_terminal():
                seq_evt = await event_pub.publish(
                    event=flush_evt,
                )
                last_seq = seq_evt.seq

            agui_usage = _build_agui_token_usage(agent_model, usage_totals)
            fin_evt = pending_run_finished or RunFinishedEvent(
                type=EventType.RUN_FINISHED,
                thread_id=str(conversation_id),
                run_id=str(run_id),
            )
            if agui_usage is not None and fin_evt.usage is None:
                fin_evt = fin_evt.model_copy(update={"usage": agui_usage})
            if usage_totals.total_tokens > 0:
                prompt_toks = usage_totals.prompt_tokens
                completion_toks = usage_totals.completion_tokens
                total_toks = usage_totals.total_tokens
            else:
                logger.warning(
                    "Run %s completed without UsageMeteringPlugin token usage; recording 0 tokens",
                    run_id,
                )
                prompt_toks = 0
                completion_toks = 0
                total_toks = 0
            usage_breakdown = _build_usage_breakdown(agent_model, usage_totals)
            cost_micros = (
                sum(item["cost_usd_micros"] for item in usage_breakdown)
                if usage_breakdown
                else compute_cost_usd_micros(
                    model_provider=agent_model.model_provider,
                    model_name=agent_model.model_name,
                    prompt_tokens=prompt_toks,
                    completion_tokens=completion_toks,
                )
            )

            async def _finalize_completed(db_sess, seq: int) -> None:
                repo = RunRepository(db_sess)
                if latest_inv_id:
                    await repo.set_adk_invocation_id(
                        app_id=app_id,
                        run_id=run_id,
                        adk_invocation_id=latest_inv_id,
                    )
                await repo.mark_completed(
                    app_id=app_id,
                    run_id=run_id,
                    last_seq=seq,
                    prompt_tokens=prompt_toks,
                    completion_tokens=completion_toks,
                )
                await ConversationRepository(db_sess).touch_last_message_at(
                    app_id, conversation_id
                )
                if total_toks > 0:
                    record_usage_records_and_wallet(
                        db_sess,
                        app_id=app_id,
                        user_id=run_user_id,
                        agent_model=agent_model,
                        conversation_id=conversation_id,
                        run_id=run_id,
                        breakdown=usage_breakdown,
                        total_tokens=total_toks,
                        total_cost_micros=cost_micros,
                    )
                run_used_byok = _is_resolved_tree_fully_byok(
                    agent_model, byok_api_key, tree_provider_credentials
                )
                trial_owner_id, is_trial_run = await _deduct_wallet_usage_credits(
                    db_sess,
                    app_id=app_id,
                    run_id=run_id,
                    model_name=agent_model.model_name,
                    total_tokens=total_toks,
                    cost_micros=cost_micros,
                    used_byok=run_used_byok,
                )
                if is_trial_run and trial_owner_id is not None and total_toks > 0 and self._rate_limiter is not None:
                    with suppress(Exception):
                        await self._rate_limiter.record_trial_tokens_consumed(
                            owner_user_id=trial_owner_id, tokens=total_toks
                        )

            seq_evt = await event_pub.publish(
                event=fin_evt,
                after_append=_finalize_completed,
            )
            last_seq = seq_evt.seq
            saw_terminal_event = True

            RUNS_COUNTER.labels(
                app_id=str(app_id),
                model_provider=agent_model.model_provider,
                status="completed",
            ).inc()
            with suppress(Exception):
                invariant_monitor.finalize(
                    llm_calls=int(getattr(usage_totals, "model_calls", 0) or 0),
                    total_tokens=total_toks,
                    provider_tool_usage=getattr(usage_totals, "provider_tool_usage", None),
                    is_cancelled_or_error=False,
                )
            RUN_DURATION_SECONDS.labels(
                model_provider=agent_model.model_provider,
                status="completed",
            ).observe(max(0.0, time.monotonic() - run_started_mono))
            if total_toks > 0 and self._rate_limiter is not None:
                await self._rate_limiter.record_tokens_consumed(
                    app_id=app_id,
                    tokens=total_toks,
                )
            increment_prometheus_token_counters(
                app_id=app_id,
                default_provider=agent_model.model_provider,
                breakdown=usage_breakdown,
            )

            await self._maybe_enqueue_memory_ingestion(
                agent_model=agent_model,
                session_binding=session_binding,
                force_memory_enabled=delegation_coordinator.used_memory,
            )
            await self._emit_run_webhook(
                app_id=app_id,
                event_type="run.completed",
                run_id=run_id,
                conversation_id=conversation_id,
                agent_id=agent_model.id,
                user_id=run_user_id,
                extra={
                    "prompt_tokens": prompt_toks,
                    "completion_tokens": completion_toks,
                    "total_tokens": total_toks,
                    "cost_usd_micros": cost_micros,
                },
            )

        except Exception as exc:
            err_code = "RUN_TIMEOUT" if isinstance(exc, TimeoutError) else "AGENT_EXECUTION_ERROR"
            err_msg = (
                f"Run exceeded execution timeout ({run_timeout_seconds}s)"
                if isinstance(exc, TimeoutError)
                else str(exc)
            )
            logger.error("Run %s failed (%s): %s", run_id, err_code, err_msg, exc_info=True)
            if not saw_terminal_event:
                latest_inv_id = await self._runner_adapter.extract_latest_invocation_id(
                    session_binding
                )
                for flush_evt in sanitizer.flush_Before_terminal():
                    seq_evt = await event_pub.publish(
                        event=flush_evt,
                    )
                    last_seq = seq_evt.seq

                err_evt = RunErrorEvent(
                    type=EventType.RUN_ERROR,
                    message=f"Agent execution failed: {err_msg}",
                    code=err_code,
                    usage=_build_agui_token_usage(agent_model, usage_totals),
                )

                async def _finalize_exception_failed(db_sess, seq: int) -> None:
                    repo = RunRepository(db_sess)
                    if latest_inv_id:
                        await repo.set_adk_invocation_id(
                            app_id=app_id,
                            run_id=run_id,
                            adk_invocation_id=latest_inv_id,
                        )
                    await repo.mark_failed(
                        app_id=app_id,
                        run_id=run_id,
                        error_code=err_code,
                        error_message=err_msg,
                        last_seq=seq,
                    )

                seq_evt = await event_pub.publish(
                    event=err_evt,
                    after_append=_finalize_exception_failed,
                )
                last_seq = seq_evt.seq
                await self._emit_run_webhook(
                    app_id=app_id,
                    event_type="run.failed",
                    run_id=run_id,
                    conversation_id=conversation_id,
                    agent_id=agent_model.id,
                    user_id=run_user_id,
                    extra={
                        "error_code": err_code,
                        "error_message": err_msg,
                    },
                )
        finally:
            with suppress(Exception):
                await delegation_coordinator.cancel_all_background_subagents()
            run_elapsed_s = time.monotonic() - run_started_mono
            if run_elapsed_s > 200.0:
                logger.warning(
                    "Run %s exceeded slow threshold: %.1fs (>200s)",
                    run_id,
                    run_elapsed_s,
                )
            self._clear_cancel_grace_task(run_id)
            self._cancel_scopes.pop(run_id, None)
            self._abort_signals.pop(run_id, None)
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat_task
            await self._redis.release_lease(str(run_id), worker_id)

    async def _execute_invocation_resume_task(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        adk_invocation_id: str,
        parent_run_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Execute an official ADK `Runner.run_async(..., invocation_id=...)` workflow resumption."""
        worker_id = self._settings.worker_id
        ttl = self._settings.run_lease_ttl_seconds
        await self._redis.acquire_or_refresh_lease(str(run_id), worker_id, ttl)

        async with self._db.session(app_id=app_id) as db_session:
            run_repo = RunRepository(db_session)
            conv_repo = ConversationRepository(db_session)

            run = await run_repo.mark_running(
                app_id=app_id,
                run_id=run_id,
                worker_id=worker_id,
                lease_ttl_seconds=ttl,
            )
            if run.status != RunStatus.RUNNING.value:
                await self._redis.release_lease(str(run_id), worker_id)
                return
            await run_repo.set_adk_invocation_id(
                app_id=app_id,
                run_id=run_id,
                adk_invocation_id=adk_invocation_id,
            )
            session_binding = await conv_repo.get_verified_session_binding(
                app_id=app_id,
                adk_session_id=run.adk_session_id,
                user_id=run.user_id,
            )
            run_agent_id = run.agent_id
            conversation_id = run.conversation_id
            run_user_id = run.user_id
            initial_last_seq = run.last_event_seq

        async with self._db.session(app_id=app_id) as db_session:
            agent_model = await AgentRepository.resolve_effective_agent(
                self._db, app_id=app_id, agent_id=run_agent_id, db_session=db_session
            )
            agent_model, byok_api_key, byok_api_base, tree_provider_credentials = (
                await self.prepare_agent_runtime_context(
                    db_session,
                    app_id=app_id,
                    agent_model=agent_model,
                )
            )
            app_row = await db_session.get(AppModel, app_id)
            custom_timeout = (app_row.settings or {}).get("run_timeout_seconds") if app_row else None
            run_timeout_seconds = max(
                1,
                int(
                    custom_timeout
                    if custom_timeout is not None
                    else self._settings.default_run_execution_timeout_seconds
                ),
            )

        allowed_scoped_keys = self._runner_adapter.resolve_allowed_scoped_state_keys(
            agent_model.config or {}
        )
        sanitizer = AGUIEventSanitizer.from_agent_config(
            agent_model.config,
            allowed_scoped_state_keys=allowed_scoped_keys,
        )
        usage_totals = TokenUsageTotals()
        usage_plugin = UsageMeteringPlugin(totals=usage_totals)
        cancel_scope = CancelScope()
        abort_signal = asyncio.Event()
        self._cancel_scopes[run_id] = cancel_scope
        self._abort_signals[run_id] = abort_signal
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(
                app_id=app_id,
                run_id=run_id,
                cancel_scope=cancel_scope,
                abort_signal=abort_signal,
            )
        )
        last_seq = initial_last_seq
        event_pub = self._event_engine.create_run_publisher(
            app_id=app_id,
            conversation_id=conversation_id,
            run_id=run_id,
            initial_last_seq=initial_last_seq,
        )
        paused_interrupt_payload: Optional[dict[str, Any]] = None
        pending_run_finished: Optional[RunFinishedEvent] = None
        saw_terminal_event = False
        saw_error_event: Optional[RunErrorEvent] = None
        extra_tools = (
            self._build_extra_tools_for_agent(
                app_id=app_id,
                agent_model=agent_model,
            )
            if getattr(self._runner_adapter, "_knowledge_service", None) is None
            else []
        )
        delegation_coordinator = self._build_delegation_coordinator(
            app_id=app_id,
            user_id=run_user_id,
            agent_model=agent_model,
            run_timeout_seconds=run_timeout_seconds,
        )
        try:
            inv_started_mono = time.monotonic()
            inv_ttft_recorded = False
            async with AsyncExitStack() as _inv_stack:
                await _inv_stack.enter_async_context(asyncio.timeout(run_timeout_seconds))
                _inv_stack.enter_context(cancel_scope)
                from saas_agent.agent_runtime.a2ui_service import bind_a2ui_run_runtime

                _inv_stack.enter_context(
                    bind_a2ui_run_runtime(
                        run_deadline_monotonic=inv_started_mono + float(run_timeout_seconds),
                        run_id=str(run_id),
                    )
                )
                _inv_stack.enter_context(
                    bind_otel_app_context(
                        app_id=app_id,
                        user_id=run_user_id,
                        run_id=run_id,
                        conversation_id=conversation_id,
                    )
                )
                _inv_stack.enter_context(
                    bind_sandbox_runtime(
                        SandboxRuntimeBinding(
                            app_id=app_id,
                            user_id=run_user_id,
                            adk_session_id=session_binding.adk_session_id,
                            conversation_id=conversation_id,
                            agent_id=run_agent_id,
                            run_id=run_id,
                            sandbox_manager=self._sandbox_manager,
                        )
                    )
                )
                _inv_stack.enter_context(bind_delegation_runtime(delegation_coordinator))
                inv_invariant_monitor = RunStreamInvariantMonitor(
                    run_id=run_id,
                    model_provider=agent_model.model_provider,
                    started_mono=inv_started_mono,
                )
                async for raw_event in self._runner_adapter.resume_adk_invocation_stream(
                    agent_model=agent_model,
                    session_binding=session_binding,
                    business_thread_id=str(conversation_id),
                    run_id=str(run_id),
                    adk_invocation_id=adk_invocation_id,
                    parent_run_id=str(parent_run_id) if parent_run_id else None,
                    api_key=byok_api_key,
                    api_base=byok_api_base,
                    provider_credentials=tree_provider_credentials,
                    extra_tools=extra_tools or None,
                    extra_plugins=[usage_plugin],
                    abort_signal=abort_signal,
                ):
                    if await self._redis.client.get(self._cancel_flag_key(run_id)) == "1":
                        self._trigger_cooperative_cancel(run_id, cancel_scope, abort_signal)
                        break
                    for safe_evt in sanitizer.process_event(raw_event):
                        with suppress(Exception):
                            inv_invariant_monitor.observe(safe_evt)
                        if not inv_ttft_recorded:
                            ev_type_val = (
                                safe_evt.type.value
                                if isinstance(safe_evt.type, EventType)
                                else str(getattr(safe_evt, "type", ""))
                            )
                            if ev_type_val in _TTFT_EVENT_TYPES:
                                RUN_TTFT_SECONDS.labels(
                                    model_provider=agent_model.model_provider
                                ).observe(max(0.0, time.monotonic() - inv_started_mono))
                                inv_ttft_recorded = True
                        if isinstance(safe_evt, RunFinishedEvent):
                            outcome_obj = safe_evt.outcome
                            outcome_type = getattr(outcome_obj, "type", None) or (
                                outcome_obj.get("type") if isinstance(outcome_obj, dict) else None
                            )
                            if outcome_type == "interrupt":
                                if hasattr(outcome_obj, "model_dump"):
                                    paused_interrupt_payload = outcome_obj.model_dump(
                                        by_alias=True, exclude_none=True
                                    )
                                elif isinstance(outcome_obj, dict):
                                    paused_interrupt_payload = outcome_obj

                                async def _finalize_inv_paused(db_sess, seq: int) -> None:
                                    await RunRepository(db_sess).mark_paused(
                                        app_id=app_id,
                                        run_id=run_id,
                                        interrupt_payload=paused_interrupt_payload or {},
                                        checkpoint_seq=seq,
                                    )

                                seq_evt = await event_pub.publish(
                                    event=safe_evt,
                                    after_append=_finalize_inv_paused,
                                )
                                last_seq = seq_evt.seq
                                saw_terminal_event = True
                                await self._emit_run_webhook(
                                    app_id=app_id,
                                    event_type="run.paused",
                                    run_id=run_id,
                                    conversation_id=conversation_id,
                                    agent_id=agent_model.id,
                                    user_id=run_user_id,
                                    extra={"interrupt": paused_interrupt_payload or {}},
                                )
                            else:
                                pending_run_finished = safe_evt
                            continue

                        if isinstance(safe_evt, RunErrorEvent):
                            saw_error_event = safe_evt

                            async def _finalize_inv_stream_error(db_sess, seq: int) -> None:
                                await RunRepository(db_sess).mark_failed(
                                    app_id=app_id,
                                    run_id=run_id,
                                    error_code=safe_evt.code or "INVOCATION_RESUME_ERROR",
                                    error_message=safe_evt.message,
                                    last_seq=seq,
                                )

                            seq_evt = await event_pub.publish(
                                event=safe_evt,
                                after_append=_finalize_inv_stream_error,
                            )
                            last_seq = seq_evt.seq
                            saw_terminal_event = True
                            await self._emit_run_webhook(
                                app_id=app_id,
                                event_type="run.failed",
                                run_id=run_id,
                                conversation_id=conversation_id,
                                agent_id=agent_model.id,
                                user_id=run_user_id,
                                extra={
                                    "error_code": safe_evt.code or "AGENT_EXECUTION_ERROR",
                                    "error_message": safe_evt.message,
                                },
                            )
                            continue

                        seq_evt = await event_pub.publish(
                            event=safe_evt,
                        )
                        last_seq = seq_evt.seq

            is_cancelled = (
                cancel_scope.cancel_called
                or await self._redis.client.get(self._cancel_flag_key(run_id)) == "1"
            )
            if is_cancelled:
                if saw_terminal_event:
                    return
                for flush_evt in sanitizer.flush_Before_terminal():
                    seq_evt = await event_pub.publish(
                        event=flush_evt,
                    )
                    last_seq = seq_evt.seq

                agui_usage = _build_agui_token_usage(agent_model, usage_totals)
                cancel_fin_evt = RunFinishedEvent(
                    type=EventType.RUN_FINISHED,
                    thread_id=str(conversation_id),
                    run_id=str(run_id),
                    outcome=RunFinishedCancelledOutcome(type="cancelled"),
                    usage=agui_usage,
                )

                async def _finalize_inv_cancelled(db_sess, seq: int) -> None:
                    await RunRepository(db_sess).mark_cancelled(
                        app_id=app_id,
                        run_id=run_id,
                        last_seq=seq,
                    )

                seq_evt = await event_pub.publish(
                    event=cancel_fin_evt,
                    after_append=_finalize_inv_cancelled,
                )
                last_seq = seq_evt.seq
                saw_terminal_event = True
                await self._maybe_enqueue_memory_ingestion(
                    agent_model=agent_model,
                    session_binding=session_binding,
                    force_memory_enabled=delegation_coordinator.used_memory,
                )
                await self._emit_run_webhook(
                    app_id=app_id,
                    event_type="run.cancelled",
                    run_id=run_id,
                    conversation_id=conversation_id,
                    agent_id=agent_model.id,
                    user_id=run_user_id,
                )
                return

            if saw_error_event is not None:
                return
            if paused_interrupt_payload is not None:
                await self._maybe_enqueue_memory_ingestion(
                    agent_model=agent_model,
                    session_binding=session_binding,
                    force_memory_enabled=delegation_coordinator.used_memory,
                )
                return

            for flush_evt in sanitizer.flush_Before_terminal():
                seq_evt = await event_pub.publish(
                    event=flush_evt,
                )
                last_seq = seq_evt.seq

            agui_usage = _build_agui_token_usage(agent_model, usage_totals)
            fin_evt = pending_run_finished or RunFinishedEvent(
                type=EventType.RUN_FINISHED,
                thread_id=str(conversation_id),
                run_id=str(run_id),
            )
            if agui_usage is not None and fin_evt.usage is None:
                fin_evt = fin_evt.model_copy(update={"usage": agui_usage})
            prompt_toks = usage_totals.prompt_tokens
            completion_toks = usage_totals.completion_tokens
            total_toks = usage_totals.total_tokens
            usage_breakdown = _build_usage_breakdown(agent_model, usage_totals)
            cost_micros = (
                sum(item["cost_usd_micros"] for item in usage_breakdown)
                if usage_breakdown
                else compute_cost_usd_micros(
                    model_provider=agent_model.model_provider,
                    model_name=agent_model.model_name,
                    prompt_tokens=prompt_toks,
                    completion_tokens=completion_toks,
                )
            )

            async def _finalize_inv_completed(db_sess, seq: int) -> None:
                await RunRepository(db_sess).mark_completed(
                    app_id=app_id,
                    run_id=run_id,
                    last_seq=seq,
                    prompt_tokens=prompt_toks,
                    completion_tokens=completion_toks,
                )
                await ConversationRepository(db_sess).touch_last_message_at(
                    app_id, conversation_id
                )
                if total_toks > 0:
                    record_usage_records_and_wallet(
                        db_sess,
                        app_id=app_id,
                        user_id=run_user_id,
                        agent_model=agent_model,
                        conversation_id=conversation_id,
                        run_id=run_id,
                        breakdown=usage_breakdown,
                        total_tokens=total_toks,
                        total_cost_micros=cost_micros,
                    )
                inv_used_byok = _is_resolved_tree_fully_byok(
                    agent_model, byok_api_key, tree_provider_credentials
                )
                trial_owner_id, is_trial_run = await _deduct_wallet_usage_credits(
                    db_sess,
                    app_id=app_id,
                    run_id=run_id,
                    model_name=agent_model.model_name,
                    total_tokens=total_toks,
                    cost_micros=cost_micros,
                    used_byok=inv_used_byok,
                )
                if is_trial_run and trial_owner_id is not None and total_toks > 0 and self._rate_limiter is not None:
                    with suppress(Exception):
                        await self._rate_limiter.record_trial_tokens_consumed(
                            owner_user_id=trial_owner_id, tokens=total_toks
                        )

            seq_evt = await event_pub.publish(
                event=fin_evt,
                after_append=_finalize_inv_completed,
            )
            last_seq = seq_evt.seq
            saw_terminal_event = True
            RUNS_COUNTER.labels(
                app_id=str(app_id),
                model_provider=agent_model.model_provider,
                status="completed",
            ).inc()
            with suppress(Exception):
                inv_invariant_monitor.finalize(
                    llm_calls=int(getattr(usage_totals, "model_calls", 0) or 0),
                    total_tokens=total_toks,
                    provider_tool_usage=getattr(usage_totals, "provider_tool_usage", None),
                    is_cancelled_or_error=False,
                )
            RUN_DURATION_SECONDS.labels(
                model_provider=agent_model.model_provider,
                status="completed",
            ).observe(max(0.0, time.monotonic() - inv_started_mono))
            if total_toks > 0:
                if self._rate_limiter is not None:
                    await self._rate_limiter.record_tokens_consumed(
                        app_id=app_id,
                        tokens=total_toks,
                    )
                increment_prometheus_token_counters(
                    app_id=app_id,
                    default_provider=agent_model.model_provider,
                    breakdown=usage_breakdown,
                )
            await self._maybe_enqueue_memory_ingestion(
                agent_model=agent_model,
                session_binding=session_binding,
                force_memory_enabled=delegation_coordinator.used_memory,
            )
            await self._emit_run_webhook(
                app_id=app_id,
                event_type="run.completed",
                run_id=run_id,
                conversation_id=conversation_id,
                agent_id=agent_model.id,
                user_id=run_user_id,
                extra={
                    "prompt_tokens": prompt_toks,
                    "completion_tokens": completion_toks,
                    "total_tokens": total_toks,
                    "cost_usd_micros": cost_micros,
                },
            )
        except Exception as exc:
            err_code = "RUN_TIMEOUT" if isinstance(exc, TimeoutError) else "INVOCATION_RESUME_ERROR"
            err_msg = (
                f"Run exceeded execution timeout ({run_timeout_seconds}s)"
                if isinstance(exc, TimeoutError)
                else f"ADK invocation resume failed: {exc}"
            )
            logger.error("Invocation resume %s failed (%s): %s", run_id, err_code, exc, exc_info=True)
            if not saw_terminal_event:
                for flush_evt in sanitizer.flush_Before_terminal():
                    await event_pub.publish(
                        event=flush_evt,
                    )
                err_evt = RunErrorEvent(
                    type=EventType.RUN_ERROR,
                    message=err_msg,
                    code=err_code,
                )

                async def _finalize_inv_exc_failed(db_sess, seq: int) -> None:
                    await RunRepository(db_sess).mark_failed(
                        app_id=app_id,
                        run_id=run_id,
                        error_code=err_code,
                        error_message=err_msg,
                        last_seq=seq,
                    )

                await event_pub.publish(
                    event=err_evt,
                    after_append=_finalize_inv_exc_failed,
                )
        finally:
            inv_elapsed_s = time.monotonic() - inv_started_mono
            if inv_elapsed_s > 200.0:
                logger.warning(
                    "Run %s (resume) exceeded slow threshold: %.1fs (>200s)",
                    run_id,
                    inv_elapsed_s,
                )
            self._clear_cancel_grace_task(run_id)
            self._cancel_scopes.pop(run_id, None)
            self._abort_signals.pop(run_id, None)
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat_task
            await self._redis.release_lease(str(run_id), worker_id)

    async def shutdown(self, drain_timeout_seconds: Optional[float] = None) -> None:
        self._draining = True
        if self._queue_consumer_task is not None:
            self._queue_consumer_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._queue_consumer_task
            self._queue_consumer_task = None

        timeout = (
            self._shutdown_drain_timeout
            if drain_timeout_seconds is None
            else max(0.0, float(drain_timeout_seconds))
        )
        tasks = [t for t in self._active_tasks.values() if not t.done()]
        if tasks:
            if timeout > 0:
                _done, pending = await asyncio.wait(tasks, timeout=timeout)
            else:
                pending = set(tasks)
            if pending:
                for gt in list(self._cancel_grace_tasks.values()):
                    if not gt.done():
                        gt.cancel()
                self._cancel_grace_tasks.clear()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        for gt in list(self._cancel_grace_tasks.values()):
            if not gt.done():
                gt.cancel()
        self._cancel_grace_tasks.clear()
