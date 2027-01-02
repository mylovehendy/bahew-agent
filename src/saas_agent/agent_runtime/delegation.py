"""Unified Dynamic Multi-Agent Delegation Coordinator & ADK Tools.

Implements both:
- `spawn_subagent`: ephemeral, on-demand sub-agent creation without pre-registration.
- `list_registered_agents` / `call_registered_agent`: runtime discovery and invocation
  of active, published Agents scoped strictly to the caller's App.

Both paths funnel through a single execution manager (`DelegationCoordinator`) backed
by Google ADK's native `ToolContext.run_node(..., use_sub_branch=True)` runtime.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import contextvars
from dataclasses import dataclass, field
import hashlib
import logging
import re
import time
from typing import Any, Awaitable, Callable, Optional
import uuid

from google.adk.agents import LlmAgent
try:
    from google.adk.events._branch_path import BranchPath
except ImportError:
    from google.adk.events._branch_path import _BranchPath as BranchPath
from google.adk.integrations.openai._openai_common import (
    is_reasoning_model,
    supported_efforts,
)
from google.adk.tools.tool_context import ToolContext
from google.adk.workflow._errors import (
    DynamicNodeFailError,
    NodeInterruptedError,
    NodeTimeoutError,
)

from saas_agent.agent_runtime.agent_spec import (
    AgentNodeSpec,
    DelegationConfigSpec,
    sanitize_adk_agent_name,
    tree_has_ephemeral_resources,
)
from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import (
    DomainError,
    PermissionDeniedError,
    QuotaExceededError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import AgentModel

logger = logging.getLogger(__name__)


def _unwrap_domain_cause(exc: Optional[BaseException]) -> Optional[DomainError]:
    """Walk `__cause__` / `__context__` chain to surface DomainError (e.g. QuotaExceededError)."""
    cur: Optional[BaseException] = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, DomainError):
            return cur
        nxt = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
        cur = nxt
    return None

# Built-in tools that require interactive HITL / static tree semantics and must not
# run unguarded inside ephemeral sub-agents.
_INTERACTIVE_OR_STATIC_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "request_sensitive_action_approval",
        "request_input",
        "adk_request_input",
        "get_user_choice",
        "ask_parent",
        "start_long_running_export",
        "generate_video",
        "authenticated_service_echo",
        "exit_loop",
        "transfer_to_agent",
    }
)

_HITL_RESURFACEABLE_TOOLS: frozenset[str] = frozenset(
    {
        "request_sensitive_action_approval",
        "request_input",
        "adk_request_input",
        "get_user_choice",
        "ask_parent",
    }
)
_NON_RESURFACEABLE_STATIC_TOOLS: frozenset[str] = (
    _INTERACTIVE_OR_STATIC_ONLY_TOOLS - _HITL_RESURFACEABLE_TOOLS
)

DELEGATION_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "spawn_subagent",
        "call_registered_agent",
        "list_registered_agents",
        "subagent_status",
        "subagent_wait",
        "subagent_cancel",
        "subagent_list",
    }
)


@dataclass(frozen=True)
class DelegationPolicy:
    """Effective runtime bounds combining per-agent config with server hard ceilings."""

    enabled: bool = True
    max_depth: int = 3
    max_concurrency: int = 4
    max_total_subagents: int = 16
    default_timeout_seconds: float = 60.0
    max_timeout_seconds: float = 300.0
    max_subagent_tokens: int = 20_000
    max_delegation_tokens: int = 100_000
    max_llm_calls_per_subagent: int = 12
    allowed_spawn_tools: Optional[frozenset[str]] = None
    allow_model_override: bool = True
    allowed_models: Optional[frozenset[str]] = None
    inherit_memory: bool = False
    inherit_artifacts: bool = False
    inherit_knowledge_bases: bool = False
    allow_background_subagents: bool = True
    max_background_subagents: int = 8
    allow_hitl_resurface: bool = False

    @classmethod
    def from_agent_and_settings(
        cls,
        agent_model: AgentModel,
        settings: Optional[Settings] = None,
    ) -> DelegationPolicy:
        cfg = settings or get_settings()
        raw_delegation = (agent_model.config or {}).get("delegation")
        spec = (
            raw_delegation
            if isinstance(raw_delegation, DelegationConfigSpec)
            else DelegationConfigSpec.model_validate(raw_delegation or {})
            if isinstance(raw_delegation, dict)
            else DelegationConfigSpec()
        )

        hard_depth = max(1, int(cfg.delegation_hard_max_depth))
        default_depth = min(hard_depth, max(1, int(cfg.delegation_default_max_depth)))
        max_depth = min(hard_depth, spec.max_depth or default_depth)

        hard_conc = max(1, int(cfg.delegation_hard_max_concurrency))
        default_conc = min(hard_conc, max(1, int(cfg.delegation_default_max_concurrency)))
        max_concurrency = min(hard_conc, spec.max_concurrency or default_conc)

        hard_total = max(1, int(cfg.delegation_hard_max_total_per_run))
        default_total = min(hard_total, max(1, int(cfg.delegation_default_max_total_per_run)))
        max_total = min(hard_total, spec.max_total_subagents or default_total)

        hard_timeout = max(1.0, float(cfg.delegation_hard_max_timeout_seconds))
        default_timeout = min(
            hard_timeout,
            float(spec.default_timeout_seconds or cfg.delegation_default_timeout_seconds),
        )

        srv_sub_tokens = max(1, int(cfg.delegation_default_subagent_max_tokens))
        max_sub_tokens = (
            min(srv_sub_tokens, int(spec.max_subagent_tokens))
            if spec.max_subagent_tokens is not None
            else srv_sub_tokens
        )
        srv_run_tokens = max(1, int(cfg.delegation_default_max_tokens_per_run))
        max_run_tokens = (
            min(srv_run_tokens, int(spec.max_delegation_tokens))
            if spec.max_delegation_tokens is not None
            else srv_run_tokens
        )

        max_llm_calls = max(
            1,
            int(
                spec.max_llm_calls_per_subagent
                or cfg.delegation_default_max_llm_calls_per_subagent
            ),
        )

        allowed_spawn_tools = (
            frozenset(str(t).strip() for t in spec.allowed_spawn_tools if str(t).strip())
            if spec.allowed_spawn_tools is not None
            else None
        )
        allowed_models = (
            frozenset(str(m).strip() for m in spec.allowed_models if str(m).strip())
            if spec.allowed_models is not None
            else None
        )

        return cls(
            enabled=bool(cfg.delegation_enabled),
            max_depth=max_depth,
            max_concurrency=max_concurrency,
            max_total_subagents=max_total,
            default_timeout_seconds=default_timeout,
            max_timeout_seconds=hard_timeout,
            max_subagent_tokens=max_sub_tokens,
            max_delegation_tokens=max_run_tokens,
            max_llm_calls_per_subagent=max_llm_calls,
            allowed_spawn_tools=allowed_spawn_tools,
            allow_model_override=bool(spec.allow_model_override),
            allowed_models=allowed_models,
            inherit_memory=bool(spec.inherit_memory),
            inherit_artifacts=bool(spec.inherit_artifacts),
            inherit_knowledge_bases=bool(spec.inherit_knowledge_bases),
            allow_background_subagents=bool(spec.allow_background_subagents),
            max_background_subagents=min(
                max_total,
                max(1, int(spec.max_background_subagents or 8)),
            ),
            allow_hitl_resurface=bool(spec.allow_hitl_resurface),
        )


@dataclass(frozen=True)
class _ActiveSubagentContext:
    coordinator: "DelegationCoordinator"
    is_background: bool
    agent_name: str


_ACTIVE_SUBAGENT_CONTEXT: contextvars.ContextVar[Optional[_ActiveSubagentContext]] = (
    contextvars.ContextVar("saas_active_subagent_context", default=None)
)

_ASK_PARENT_NO_PARENT_NOTE = (
    "No parent is available to answer (background/headless run, resurfacing "
    "disabled, or the single escalation budget for this run was already used). "
    "Make the most reasonable interpretation and note the assumption in your summary."
)


def _extract_parent_answer(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        ans = payload.get("answer") or payload.get("choice")
        if isinstance(ans, str) and ans.strip():
            return ans.strip()
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    return None


@dataclass
class _BranchTokenBudget:
    """Tracks token/LLM-call budget and cumulative usage for a delegated branch."""

    branch: str
    max_tokens: int
    max_llm_calls: int
    used_tokens: int = 0
    llm_calls_used: int = 0
    depth: int = 1
    parent_branch: Optional[str] = None


@dataclass
class _DelegationFrame:
    """Async context frame tracking current delegation depth and branch."""

    depth: int
    branch: Optional[str]
    agent_id: Optional[uuid.UUID]
    enabled_tools: tuple[str, ...]
    model_provider: str
    model_name: str
    artifacts_enabled: bool
    memory_enabled: bool
    knowledge_base_ids: tuple[str, ...] = ()
    knowledge_filters: Optional[dict[str, Any]] = None


_DELEGATION_COORD_CTX: contextvars.ContextVar[Optional["DelegationCoordinator"]] = (
    contextvars.ContextVar("saas_delegation_coordinator", default=None)
)
_DELEGATION_FRAME_CTX: contextvars.ContextVar[Optional[_DelegationFrame]] = (
    contextvars.ContextVar("saas_delegation_frame", default=None)
)


class _DelegationScope:
    """Context manager binding a Run's `DelegationCoordinator` and root frame."""

    def __init__(
        self,
        coordinator: "DelegationCoordinator",
        root_frame: _DelegationFrame,
    ) -> None:
        self._coordinator = coordinator
        self._root_frame = root_frame
        self._coord_tok: Optional[contextvars.Token[Optional[DelegationCoordinator]]] = None
        self._frame_tok: Optional[contextvars.Token[Optional[_DelegationFrame]]] = None

    def __enter__(self) -> "DelegationCoordinator":
        self._coord_tok = _DELEGATION_COORD_CTX.set(self._coordinator)
        self._frame_tok = _DELEGATION_FRAME_CTX.set(self._root_frame)
        return self._coordinator

    def __exit__(self, *_exc: Any) -> None:
        if self._frame_tok is not None:
            _DELEGATION_FRAME_CTX.reset(self._frame_tok)
            self._frame_tok = None
        if self._coord_tok is not None:
            _DELEGATION_COORD_CTX.reset(self._coord_tok)
            self._coord_tok = None


def bind_delegation_runtime(
    coordinator: "DelegationCoordinator",
) -> _DelegationScope:
    """Bind `DelegationCoordinator` and root agent frame onto the active async context."""
    root = coordinator.root_agent_model
    root_cfg = root.config or {}
    root_frame = _DelegationFrame(
        depth=0,
        branch=None,
        agent_id=root.id,
        enabled_tools=tuple(str(t) for t in (root.enabled_tools or [])),
        model_provider=str(root.model_provider),
        model_name=str(root.model_name),
        artifacts_enabled=bool(root_cfg.get("artifacts_enabled", False)),
        memory_enabled=bool(root.memory_enabled),
        knowledge_base_ids=tuple(
            str(k) for k in (root_cfg.get("knowledge_base_ids") or []) if k
        ),
        knowledge_filters=(
            dict(root_cfg["knowledge_filters"])
            if isinstance(root_cfg.get("knowledge_filters"), dict)
            else None
        ),
    )
    return _DelegationScope(coordinator, root_frame)


def get_current_delegation_coordinator() -> Optional["DelegationCoordinator"]:
    """Return the active Run's `DelegationCoordinator` if bound."""
    return _DELEGATION_COORD_CTX.get()


@dataclass
class DelegationOutcome:
    """Normalized structured outcome returned to the calling LLM."""

    status: str
    mode: str
    agent_name: str
    output: Any = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    subagent_branch: Optional[str] = None
    depth: int = 1
    tokens_used: int = 0
    duration_ms: int = 0

    def to_tool_result(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "mode": self.mode,
            "agent": self.agent_name,
            "depth": self.depth,
            "tokens_used": self.tokens_used,
            "duration_ms": self.duration_ms,
        }
        if self.subagent_branch:
            payload["branch"] = self.subagent_branch
        if self.status == "completed":
            payload["output"] = self.output
        else:
            payload["error_code"] = self.error_code or "DELEGATION_FAILED"
            payload["error"] = self.error or "Delegated execution failed"
        return payload


@dataclass
class _BackgroundSubagentRecord:
    """Tracks an asynchronous background sub-agent launched within the parent Run."""

    job_id: str
    role: str
    agent_name: str
    branch: str
    depth: int
    status: str
    created_at_mono: float
    task: "asyncio.Task[DelegationOutcome]"
    finished_at_mono: Optional[float] = None
    outcome: Optional["DelegationOutcome"] = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)

    def to_summary(self, *, include_output: bool = False) -> dict[str, Any]:
        end_mono = self.finished_at_mono if self.finished_at_mono is not None else time.monotonic()
        elapsed_ms = max(0, int((end_mono - self.created_at_mono) * 1000))
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "role": self.role,
            "agent": self.agent_name,
            "branch": self.branch,
            "depth": self.depth,
            "status": self.status,
            "duration_ms": (
                self.outcome.duration_ms if self.outcome is not None else elapsed_ms
            ),
            "tokens_used": (
                self.outcome.tokens_used if self.outcome is not None else 0
            ),
        }
        if self.outcome is not None:
            if self.outcome.status == "completed":
                if include_output:
                    payload["output"] = self.outcome.output
            else:
                payload["error_code"] = self.outcome.error_code or "DELEGATION_FAILED"
                payload["error"] = self.outcome.error or "Delegated execution failed"
        return payload


CredentialResolverFn = Callable[[str, Optional[str]], Awaitable[tuple[Optional[str], Optional[str]]]]
CredentialPoolResolverFn = Callable[[str, Optional[str]], Awaitable[list[Any]]]
CallableAgentListerFn = Callable[[Optional[str], int, Optional[uuid.UUID]], Awaitable[list[AgentModel]]]
CallableAgentResolverFn = Callable[[str], Awaitable[AgentModel]]


class DelegationCoordinator:
    """Unified execution manager for `spawn_subagent` and `call_registered_agent`.

    Owns per-Run recursion depth tracking, deadlock-free concurrency slotting,
    total spawn counts, execution timeouts, per-branch & Run-wide token budgets,
    tenant/app-scoped target resolution, and ADK `ctx.run_node` invocation.
    """

    def __init__(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        root_agent_model: AgentModel,
        runner_adapter: Any,
        credential_resolver: Optional[CredentialResolverFn] = None,
        credential_pool_resolver: Optional[CredentialPoolResolverFn] = None,
        list_agents_fn: Optional[CallableAgentListerFn] = None,
        resolve_agent_fn: Optional[CallableAgentResolverFn] = None,
        run_deadline_monotonic: Optional[float] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self.app_id = app_id
        self.user_id = user_id
        self.root_agent_model = root_agent_model
        self.runner_adapter = runner_adapter
        self._settings = settings or get_settings()
        self.policy = DelegationPolicy.from_agent_and_settings(
            root_agent_model, settings=self._settings
        )
        self._credential_resolver = credential_resolver
        self._credential_pool_resolver = credential_pool_resolver
        self._list_agents_fn = list_agents_fn
        self._resolve_agent_fn = resolve_agent_fn
        self._run_deadline_monotonic = run_deadline_monotonic

        # Run-wide state guarded by asyncio Condition / Counter
        self._slot_cond = asyncio.Condition()
        self._active_slots: int = 0
        self._holding_branches: set[str] = set()
        self._paused_waiters: dict[str, int] = {}
        self._seq_counter: int = 0
        self._total_delegations: int = 0
        self._total_delegation_tokens: int = 0
        self._branch_budgets: dict[str, _BranchTokenBudget] = {}
        self._used_subagent_names: set[str] = set()
        self._delegation_memory_used: bool = False
        self.suppressed_interrupt_ids: set[str] = set()
        self._bg_jobs: dict[str, _BackgroundSubagentRecord] = {}
        self._hitl_resurfaced_count: int = 0

    @property
    def used_memory(self) -> bool:
        """Return True if any delegated node executed with `memory_enabled=True`."""
        return self._delegation_memory_used

    def _next_seq(self) -> int:
        self._seq_counter += 1
        return self._seq_counter

    def _resolve_unique_subagent_name(self, role: Optional[str], *, seq: int) -> str:
        """Produce a readable, collision-free ADK agent identifier even for non-ASCII roles."""
        raw_role = (role or "").strip()
        root_sanitized = sanitize_adk_agent_name(self.root_agent_model.slug)
        base = sanitize_adk_agent_name(raw_role or f"subagent_{seq}")
        lost_non_ascii = any(ord(ch) > 127 for ch in raw_role) or not base.replace("_", "")
        if lost_non_ascii or base == root_sanitized or base in self._used_subagent_names:
            ascii_stem = re.sub(r"_+", "_", re.sub(r"[^a-zA-Z0-9_]", "_", raw_role)).strip("_")
            digest = hashlib.sha1(raw_role.encode("utf-8")).hexdigest()[:4] if raw_role else f"{seq:04x}"
            if ascii_stem and not lost_non_ascii and base != root_sanitized:
                candidate = sanitize_adk_agent_name(f"{ascii_stem}_{seq}")
            elif ascii_stem:
                candidate = sanitize_adk_agent_name(f"{ascii_stem}_{seq}_{digest}")
            else:
                candidate = sanitize_adk_agent_name(f"subagent_{seq}_{digest}")
        else:
            candidate = base
        while candidate == root_sanitized or candidate in self._used_subagent_names:
            candidate = sanitize_adk_agent_name(f"{candidate}_{seq}")
        self._used_subagent_names.add(candidate)
        return candidate

    def _remaining_run_timeout(self) -> Optional[float]:
        if self._run_deadline_monotonic is None:
            return None
        return max(0.05, self._run_deadline_monotonic - time.monotonic())

    async def _acquire_slot(
        self,
        *,
        branch: str,
        parent_branch: Optional[str],
        release_parent_slot: bool = True,
    ) -> None:
        """Acquire a concurrency slot, optionally releasing the parent slot to prevent deadlocks."""
        async with self._slot_cond:
            if release_parent_slot and parent_branch is not None:
                if parent_branch in self._holding_branches:
                    self._holding_branches.remove(parent_branch)
                    self._active_slots = max(0, self._active_slots - 1)
                    self._paused_waiters[parent_branch] = (
                        self._paused_waiters.get(parent_branch, 0) + 1
                    )
                    self._slot_cond.notify_all()
                elif parent_branch in self._paused_waiters:
                    self._paused_waiters[parent_branch] += 1

            while self._active_slots >= self.policy.max_concurrency:
                await self._slot_cond.wait()

            self._active_slots += 1
            self._holding_branches.add(branch)

    async def _release_slot(
        self,
        *,
        branch: str,
        parent_branch: Optional[str],
        reacquire_parent: bool = True,
        release_parent_slot: bool = True,
    ) -> None:
        """Release the child branch's slot and restore the parent branch's slot when all sibling children exit."""
        async with self._slot_cond:
            if branch in self._holding_branches:
                self._holding_branches.remove(branch)
                self._active_slots = max(0, self._active_slots - 1)
                self._slot_cond.notify_all()

            if release_parent_slot and parent_branch is not None and parent_branch in self._paused_waiters:
                remaining = self._paused_waiters[parent_branch] - 1
                if remaining > 0:
                    self._paused_waiters[parent_branch] = remaining
                    return
                del self._paused_waiters[parent_branch]
                if reacquire_parent:
                    while self._active_slots >= self.policy.max_concurrency:
                        await self._slot_cond.wait()
                    self._active_slots += 1
                    self._holding_branches.add(parent_branch)

    def check_token_budget_for_branch(self, branch: Optional[str]) -> Optional[str]:
        """Return an error reason if `branch` or the Run delegation budget/call-limit is exhausted."""
        if not branch:
            return None
        cur: Optional[str] = branch
        matched_any = False
        while cur:
            budget = self._branch_budgets.get(cur)
            if budget is not None:
                matched_any = True
                if budget.used_tokens >= budget.max_tokens:
                    return (
                        f"Delegated sub-agent token budget ({budget.max_tokens} tokens) "
                        f"exceeded on branch '{cur}' (used={budget.used_tokens})."
                    )
                if budget.llm_calls_used >= budget.max_llm_calls:
                    return (
                        f"Delegated sub-agent max_llm_calls ({budget.max_llm_calls}) "
                        f"exceeded on branch '{cur}' (calls={budget.llm_calls_used})."
                    )
            cur = cur.rsplit(".", 1)[0] if "." in cur else None
        if matched_any and self._total_delegation_tokens >= self.policy.max_delegation_tokens:
            return (
                f"Run delegation total token budget ({self.policy.max_delegation_tokens} tokens) "
                f"exceeded (used={self._total_delegation_tokens})."
            )
        return None

    def record_llm_call_for_branch(self, branch: Optional[str]) -> None:
        """Record an outgoing model call on `branch` (and exact owning budget)."""
        if not branch:
            return
        cur: Optional[str] = branch
        while cur:
            budget = self._branch_budgets.get(cur)
            if budget is not None:
                budget.llm_calls_used += 1
                break
            cur = cur.rsplit(".", 1)[0] if "." in cur else None

    def record_tokens_for_branch(self, branch: Optional[str], tokens: int) -> None:
        """Attribute consumed tokens to `branch` and all ancestor delegated branches."""
        if not branch or tokens <= 0:
            return
        cur: Optional[str] = branch
        matched_any = False
        while cur:
            budget = self._branch_budgets.get(cur)
            if budget is not None:
                matched_any = True
                budget.used_tokens += tokens
            cur = cur.rsplit(".", 1)[0] if "." in cur else None
        if matched_any:
            self._total_delegation_tokens += tokens

    def _allowed_spawn_tool_set(
        self,
        parent_frame: _DelegationFrame,
        next_depth: int,
        *,
        is_background: bool = False,
    ) -> set[str]:
        """Compute the exact tool names an ephemeral sub-agent is allowed to receive."""
        parent_tools = set(parent_frame.enabled_tools)
        if self.policy.allowed_spawn_tools is not None:
            candidate = set(self.policy.allowed_spawn_tools)
        else:
            candidate = set(parent_tools)

        # Strip interactive HITL, static transfer, and explicitly restricted tools.
        # Blocking foreground children may selectively retain HITL-resurfaceable tools
        # when `allow_hitl_resurface=True` and already granted to the parent/allowlist.
        if self.policy.allow_hitl_resurface and not is_background:
            candidate -= _NON_RESURFACEABLE_STATIC_TOOLS
        else:
            candidate -= _INTERACTIVE_OR_STATIC_ONLY_TOOLS

        # Remove delegation tools when reaching max_depth or when parent lacks them.
        if next_depth >= self.policy.max_depth:
            candidate -= DELEGATION_TOOL_NAMES
        else:
            for d_name in DELEGATION_TOOL_NAMES:
                if d_name not in parent_tools:
                    candidate.discard(d_name)
        return candidate

    def _validate_spawn_tools(
        self,
        requested_tools: Optional[list[str]],
        *,
        parent_frame: _DelegationFrame,
        next_depth: int,
        is_background: bool = False,
    ) -> list[str]:
        if requested_tools is None:
            # Least-privilege default: omit tools unless explicitly requested by the caller.
            return []
        allowed = self._allowed_spawn_tool_set(
            parent_frame, next_depth, is_background=is_background
        )

        validated: list[str] = []
        for raw_name in requested_tools:
            name = str(raw_name).strip()
            if not name:
                continue
            if name not in allowed:
                raise PermissionDeniedError(
                    f"Tool '{name}' is not permitted for spawn_subagent at depth {next_depth}. "
                    f"Allowed tools: {sorted(allowed)}"
                )
            if name not in validated:
                validated.append(name)
        return validated

    async def _resolve_credentials(
        self,
        provider: str,
        model_name: Optional[str],
    ) -> tuple[Optional[str], Optional[str]]:
        if self._credential_resolver is None:
            return None, None
        return await self._credential_resolver(provider, model_name)

    async def _resolve_credential_pool(
        self,
        provider: str,
        model_name: Optional[str],
    ) -> list[Any]:
        if self._credential_pool_resolver is None:
            return []
        return await self._credential_pool_resolver(provider, model_name)

    async def list_registered_agents(
        self,
        *,
        query: Optional[str] = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Discover active, published Agents accessible to the current App."""
        if not self.policy.enabled:
            raise PermissionDeniedError("Dynamic agent delegation is disabled by server policy")
        if self._list_agents_fn is None:
            raise DomainError("Registered agent discovery is not configured in this runtime")

        frame = _DELEGATION_FRAME_CTX.get()
        exclude_id = frame.agent_id if frame is not None else self.root_agent_model.id
        agents = await self._list_agents_fn(query, limit, exclude_id)
        items = [
            {
                "slug": ag.slug,
                "name": ag.name,
                "description": ag.description or "",
                "template_type": ag.template_type,
                "model_provider": ag.model_provider,
                "model_name": ag.model_name,
                "enabled_tools": list(ag.enabled_tools or []),
            }
            for ag in agents
        ]
        return {
            "status": "ok",
            "count": len(items),
            "agents": items,
        }

    async def spawn_subagent(
        self,
        *,
        tool_context: ToolContext,
        role: str,
        instruction: str,
        task: str,
        context: Optional[str] = None,
        tools: Optional[list[str]] = None,
        model_provider: Optional[str] = None,
        model_name: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """Dynamically construct and run a temporary isolated `LlmAgent` via `ctx.run_node`."""
        started_at = time.monotonic()
        parent_frame = _DELEGATION_FRAME_CTX.get()
        if parent_frame is None:
            raise DomainError("Delegation frame missing in runtime context")
        next_depth = parent_frame.depth + 1
        seq = self._next_seq()
        safe_role = self._resolve_unique_subagent_name(role, seq=seq)
        is_bg = bool(background)

        try:
            self._preflight_check(next_depth=next_depth, tool_context=tool_context)
            if is_bg:
                if not self.policy.allow_background_subagents:
                    raise PermissionDeniedError(
                        "Background sub-agents are disabled by agent delegation policy"
                    )
                running_bg = sum(1 for r in self._bg_jobs.values() if r.status == "running")
                if running_bg >= self.policy.max_background_subagents:
                    raise QuotaExceededError(
                        f"Maximum concurrent background sub-agents ({self.policy.max_background_subagents}) reached"
                    )

            target_provider = (
                str(model_provider).strip()
                if model_provider
                else parent_frame.model_provider
            )
            if model_name:
                target_model_name = str(model_name).strip()
            elif target_provider == parent_frame.model_provider:
                target_model_name = parent_frame.model_name
            elif target_provider == self._settings.default_model_provider:
                target_model_name = self._settings.default_model_name
            else:
                raise DomainError(
                    f"spawn_subagent requires 'model_name' when switching model_provider to '{target_provider}'"
                )
            if (
                model_provider is not None or model_name is not None
            ) and not self.policy.allow_model_override:
                raise PermissionDeniedError(
                    "Model override is disabled by agent delegation policy"
                )
            if self.policy.allowed_models is not None and target_model_name not in self.policy.allowed_models:
                raise PermissionDeniedError(
                    f"Model '{target_model_name}' is not in delegation allowed_models"
                )

            validated_tools = self._validate_spawn_tools(
                tools,
                parent_frame=parent_frame,
                next_depth=next_depth,
                is_background=is_bg,
            )
            cred_pool = await self._resolve_credential_pool(
                target_provider, target_model_name
            )
            if cred_pool:
                api_key, api_base = cred_pool[0].api_key, cred_pool[0].api_base
            else:
                api_key, api_base = await self._resolve_credentials(
                    target_provider, target_model_name
                )

            effective_max_output_tokens: Optional[int] = None
            if max_output_tokens is not None:
                parsed_out_tokens = int(max_output_tokens)
                if parsed_out_tokens <= 0:
                    raise DomainError("max_output_tokens must be a positive integer")
                effective_max_output_tokens = parsed_out_tokens

            subagent_model_cfg: Optional[dict[str, Any]] = None
            sub_effort = (self._settings.delegation_default_reasoning_effort or "").strip().lower()
            prov_norm = target_provider.lower().strip()
            if sub_effort and is_reasoning_model(target_model_name):
                if prov_norm in ("openai_responses", "openai-responses", "azure_openai_responses", "azure-openai-responses"):
                    efforts = supported_efforts(target_model_name, "responses")
                    if not efforts or sub_effort in efforts:
                        reasoning_cfg: dict[str, Any] = {"effort": sub_effort}
                        if self._settings.default_reasoning_summary:
                            reasoning_cfg["summary"] = self._settings.default_reasoning_summary
                        subagent_model_cfg = {"reasoning": reasoning_cfg}
                elif prov_norm in ("openai_native", "openai-native", "openai", "openai_compatible", "custom"):
                    efforts = supported_efforts(target_model_name, "chat")
                    if not efforts or sub_effort in efforts:
                        subagent_model_cfg = {"reasoning_effort": sub_effort}

            inherited_kbs = (
                list(parent_frame.knowledge_base_ids)
                if self.policy.inherit_knowledge_bases and parent_frame.knowledge_base_ids
                else []
            )
            inherited_kb_filters = (
                dict(parent_frame.knowledge_filters)
                if inherited_kbs and isinstance(parent_frame.knowledge_filters, dict)
                else None
            )
            spec = AgentNodeSpec(
                name=safe_role,
                description=f"Dynamic subagent ({role}): {task[:120]}",
                instruction=instruction.strip() or "Complete the assigned sub-task accurately and concisely.",
                model_provider=target_provider,
                model_name=target_model_name,
                model_config=subagent_model_cfg,
                generate_content_config=(
                    {"max_output_tokens": effective_max_output_tokens}
                    if effective_max_output_tokens is not None
                    else None
                ),
                enabled_tools=validated_tools,
                artifacts_enabled=bool(
                    self.policy.inherit_artifacts and parent_frame.artifacts_enabled
                ),
                memory_enabled=bool(
                    self.policy.inherit_memory and parent_frame.memory_enabled
                ),
                knowledge_base_ids=inherited_kbs,
                knowledge_filters=inherited_kb_filters,
                enable_agui_frontend_tools=False,
                mode="single_turn",
            )
            node = self.runner_adapter.build_ephemeral_llm_node(
                spec,
                root_agent_model=self.root_agent_model,
                api_key=api_key,
                api_base=api_base,
                gateway_endpoints=cred_pool or None,
            )

            node_input = self._format_task_input(task=task, context=context)
            child_frame = _DelegationFrame(
                depth=next_depth,
                branch=None,  # populated with exact child branch in execute_delegated_node
                agent_id=None,
                enabled_tools=tuple(validated_tools),
                model_provider=target_provider,
                model_name=target_model_name,
                artifacts_enabled=spec.artifacts_enabled,
                memory_enabled=spec.memory_enabled,
                knowledge_base_ids=tuple(inherited_kbs),
                knowledge_filters=inherited_kb_filters,
            )
            if is_bg:
                job_id = f"bg_{seq}_{uuid.uuid4().hex[:8]}"
                bg_branch = f"bg:{safe_role}:{job_id}"
                record_holder: dict[str, _BackgroundSubagentRecord] = {}

                async def _run_bg() -> DelegationOutcome:
                    try:
                        outcome = await self._execute_delegated_node(
                            mode="spawn_subagent_background",
                            agent_name=safe_role,
                            node=node,
                            node_input=node_input,
                            tool_context=tool_context,
                            parent_frame=parent_frame,
                            child_frame=child_frame,
                            seq=seq,
                            timeout_seconds=timeout_seconds,
                            max_tokens=None,
                            is_cached_blueprint=False,
                            is_background=True,
                        )
                        rec = record_holder.get("rec")
                        if rec is not None:
                            rec.outcome = outcome
                            if outcome.subagent_branch:
                                rec.branch = outcome.subagent_branch
                            if outcome.status == "completed":
                                rec.status = "completed"
                            elif outcome.error_code == "SUBAGENT_TIMEOUT":
                                rec.status = "timeout"
                            else:
                                rec.status = "error"
                        return outcome
                    except asyncio.CancelledError:
                        rec = record_holder.get("rec")
                        if rec is not None:
                            rec.status = "cancelled"
                            rec.outcome = DelegationOutcome(
                                status="cancelled",
                                mode="spawn_subagent_background",
                                agent_name=safe_role,
                                error_code="SUBAGENT_CANCELLED",
                                error=f"Background sub-agent '{safe_role}' was cancelled.",
                                subagent_branch=child_frame.branch,
                                depth=next_depth,
                                duration_ms=int((time.monotonic() - started_at) * 1000),
                            )
                        raise
                    except Exception as exc:
                        err_outcome = DelegationOutcome(
                            status="error",
                            mode="spawn_subagent_background",
                            agent_name=safe_role,
                            error_code=getattr(exc, "code", None) or type(exc).__name__,
                            error=str(exc),
                            subagent_branch=child_frame.branch,
                            depth=next_depth,
                            duration_ms=int((time.monotonic() - started_at) * 1000),
                        )
                        rec = record_holder.get("rec")
                        if rec is not None:
                            rec.status = "error"
                            rec.outcome = err_outcome
                        return err_outcome
                    finally:
                        rec = record_holder.get("rec")
                        if rec is not None:
                            rec.finished_at_mono = time.monotonic()
                            rec.done_event.set()

                bg_task = asyncio.create_task(_run_bg(), name=f"saas-bg-subagent-{job_id}")
                rec = _BackgroundSubagentRecord(
                    job_id=job_id,
                    role=role,
                    agent_name=safe_role,
                    branch=bg_branch,
                    depth=next_depth,
                    status="running",
                    created_at_mono=started_at,
                    task=bg_task,
                )
                record_holder["rec"] = rec
                self._bg_jobs[job_id] = rec
                return {
                    "status": "running",
                    "mode": "spawn_subagent_background",
                    "job_id": job_id,
                    "agent": safe_role,
                    "depth": next_depth,
                }

            outcome = await self._execute_delegated_node(
                mode="spawn_subagent",
                agent_name=safe_role,
                node=node,
                node_input=node_input,
                tool_context=tool_context,
                parent_frame=parent_frame,
                child_frame=child_frame,
                seq=seq,
                timeout_seconds=timeout_seconds,
                max_tokens=None,
                is_cached_blueprint=False,
                is_background=False,
            )
            return outcome.to_tool_result()
        except (DomainError, PermissionDeniedError, QuotaExceededError, ResourceNotFoundError) as exc:
            return DelegationOutcome(
                status="error",
                mode="spawn_subagent",
                agent_name=safe_role,
                error_code=getattr(exc, "code", None) or type(exc).__name__,
                error=str(exc),
                depth=next_depth,
                duration_ms=int((time.monotonic() - started_at) * 1000),
            ).to_tool_result()

    async def call_registered_agent(
        self,
        *,
        tool_context: ToolContext,
        agent_slug: str,
        task: str,
        context: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> dict[str, Any]:
        """Resolve an active, published App Agent by slug and run it via the unified engine."""
        started_at = time.monotonic()
        parent_frame = _DELEGATION_FRAME_CTX.get()
        if parent_frame is None:
            raise DomainError("Delegation frame missing in runtime context")
        next_depth = parent_frame.depth + 1
        seq = self._next_seq()
        norm_slug = (agent_slug or "").strip()

        try:
            self._preflight_check(next_depth=next_depth, tool_context=tool_context)
            if self._resolve_agent_fn is None:
                raise DomainError("Registered agent resolution is not configured in this runtime")

            target_model = await self._resolve_agent_fn(norm_slug)
            if parent_frame.agent_id is not None and target_model.id == parent_frame.agent_id:
                raise PermissionDeniedError(
                    f"Self-delegation to currently executing agent '{norm_slug}' is denied"
                )
            if self.policy.allowed_models is not None and target_model.model_name not in self.policy.allowed_models:
                raise PermissionDeniedError(
                    f"Target agent model '{target_model.model_name}' is not permitted by delegation policy"
                )

            # Enforce depth ceiling on registered targets by stripping delegation tools at max_depth.
            effective_target = target_model
            if next_depth >= self.policy.max_depth:
                filtered_tools = [
                    t
                    for t in (target_model.enabled_tools or [])
                    if t not in DELEGATION_TOOL_NAMES
                ]
                if len(filtered_tools) != len(target_model.enabled_tools or []):
                    effective_target = AgentModel(
                        id=target_model.id,
                        app_id=target_model.app_id,
                        slug=target_model.slug,
                        name=target_model.name,
                        description=target_model.description,
                        template_type=target_model.template_type,
                        system_instruction=target_model.system_instruction,
                        model_provider=target_model.model_provider,
                        model_name=target_model.model_name,
                        temperature=target_model.temperature,
                        enabled_tools=filtered_tools,
                        mcp_servers=list(target_model.mcp_servers or []),
                        skills=list(target_model.skills or []),
                        plugins=list(target_model.plugins or []),
                        memory_enabled=target_model.memory_enabled,
                        version=target_model.version,
                        publish_status=target_model.publish_status,
                        published_version=target_model.published_version,
                        is_active=target_model.is_active,
                        config=dict(target_model.config or {}),
                        created_at=target_model.created_at,
                        updated_at=target_model.updated_at,
                    )

            from saas_agent.agent_runtime.llm_gateway_health import ProviderCredentialsMap

            target_creds = ProviderCredentialsMap()
            root_pool = await self._resolve_credential_pool(
                effective_target.model_provider, effective_target.model_name
            )
            if root_pool:
                api_key, api_base = root_pool[0].api_key, root_pool[0].api_base
                target_creds.set_pool(
                    effective_target.model_provider, effective_target.model_name, root_pool
                )
            else:
                api_key, api_base = await self._resolve_credentials(
                    effective_target.model_provider, effective_target.model_name
                )
            target_creds[(effective_target.model_provider, effective_target.model_name)] = (
                api_key,
                api_base,
            )
            from saas_agent.agent_runtime.agent_spec import collect_agent_provider_targets

            for prov, mname in collect_agent_provider_targets(
                effective_target,
                default_events_compaction=self._settings.default_events_compaction,
            ):
                if (prov, mname) not in target_creds:
                    sub_pool = await self._resolve_credential_pool(prov, mname)
                    if sub_pool:
                        target_creds[(prov, mname)] = (sub_pool[0].api_key, sub_pool[0].api_base)
                        target_creds.set_pool(prov, mname, sub_pool)
                    else:
                        target_creds[(prov, mname)] = await self._resolve_credentials(prov, mname)

            cached_node = self.runner_adapter.build_adk_agent_tree(
                effective_target,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=target_creds,
                include_agui_toolset=False,
            )
            target_node = cached_node
            root_sanitized = sanitize_adk_agent_name(self.root_agent_model.slug)
            desired_name: Optional[str] = None
            if getattr(target_node, "name", None) == root_sanitized:
                desired_name = sanitize_adk_agent_name(f"reg_{effective_target.slug}_{seq}")

            if isinstance(target_node, LlmAgent) and getattr(target_node, "mode", None) in (None, "chat"):
                updates: dict[str, Any] = {"mode": "single_turn"}
                if desired_name:
                    updates["name"] = desired_name
                target_node = target_node.clone(update=updates)
            elif desired_name and hasattr(target_node, "model_copy"):
                target_node = target_node.model_copy(update={"name": desired_name})

            node_input = self._format_task_input(task=task, context=context)
            target_cfg = effective_target.config or {}
            child_frame = _DelegationFrame(
                depth=next_depth,
                branch=None,
                agent_id=effective_target.id,
                enabled_tools=tuple(str(t) for t in (effective_target.enabled_tools or [])),
                model_provider=str(effective_target.model_provider),
                model_name=str(effective_target.model_name),
                artifacts_enabled=bool(target_cfg.get("artifacts_enabled", False)),
                memory_enabled=bool(effective_target.memory_enabled),
                knowledge_base_ids=tuple(
                    str(k) for k in (target_cfg.get("knowledge_base_ids") or []) if k
                ),
                knowledge_filters=(
                    dict(target_cfg["knowledge_filters"])
                    if isinstance(target_cfg.get("knowledge_filters"), dict)
                    else None
                ),
            )
            is_cached = not tree_has_ephemeral_resources(effective_target)
            outcome = await self._execute_delegated_node(
                mode="call_registered_agent",
                agent_name=str(getattr(target_node, "name", effective_target.slug)),
                node=target_node,
                node_input=node_input,
                tool_context=tool_context,
                parent_frame=parent_frame,
                child_frame=child_frame,
                seq=seq,
                timeout_seconds=timeout_seconds,
                max_tokens=max_tokens,
                lease_node=cached_node if is_cached else None,
                is_cached_blueprint=is_cached,
            )
            return outcome.to_tool_result()
        except (DomainError, PermissionDeniedError, QuotaExceededError, ResourceNotFoundError) as exc:
            return DelegationOutcome(
                status="error",
                mode="call_registered_agent",
                agent_name=norm_slug or "unknown",
                error_code=getattr(exc, "code", None) or type(exc).__name__,
                error=str(exc),
                depth=next_depth,
                duration_ms=int((time.monotonic() - started_at) * 1000),
            ).to_tool_result()

    def _preflight_check(self, *, next_depth: int, tool_context: ToolContext) -> None:
        if not self.policy.enabled:
            raise PermissionDeniedError("Dynamic agent delegation is disabled by server policy")
        inv_ctx = getattr(tool_context, "_invocation_context", None)
        run_cfg = getattr(inv_ctx, "run_config", None) if inv_ctx is not None else None
        if getattr(getattr(run_cfg, "streaming_mode", None), "name", None) == "BIDI":
            raise DomainError(
                "Dynamic delegation tools are not supported in Live BIDI streaming mode"
            )
        if next_depth > self.policy.max_depth:
            raise QuotaExceededError(
                f"Maximum delegation recursion depth ({self.policy.max_depth}) exceeded"
            )
        if self._total_delegations >= self.policy.max_total_subagents:
            raise QuotaExceededError(
                f"Maximum total delegated sub-agents per run ({self.policy.max_total_subagents}) exceeded"
            )
        if self._total_delegation_tokens >= self.policy.max_delegation_tokens:
            raise QuotaExceededError(
                f"Run delegation token quota ({self.policy.max_delegation_tokens}) exceeded"
            )

    @staticmethod
    def _format_task_input(*, task: str, context: Optional[str] = None) -> str:
        task_text = (task or "").strip()
        ctx_text = (context or "").strip()
        if ctx_text:
            return f"Task:\n{task_text}\n\nProvided Context:\n{ctx_text}"
        return task_text

    async def _execute_delegated_node(
        self,
        *,
        mode: str,
        agent_name: str,
        node: Any,
        node_input: str,
        tool_context: ToolContext,
        parent_frame: _DelegationFrame,
        child_frame: _DelegationFrame,
        seq: int,
        timeout_seconds: Optional[float],
        max_tokens: Optional[int],
        is_cached_blueprint: bool,
        lease_node: Optional[Any] = None,
        is_background: bool = False,
    ) -> DelegationOutcome:
        """Unified execution path driving ADK `tool_context.run_node(..., use_sub_branch=True)`."""
        started_at = time.monotonic()
        self._total_delegations += 1
        if child_frame.memory_enabled:
            self._delegation_memory_used = True

        inv_ctx = getattr(tool_context, "_invocation_context", None)
        base_branch = getattr(inv_ctx, "branch", None) if inv_ctx is not None else parent_frame.branch
        fc_id = str(getattr(tool_context, "function_call_id", None) or uuid.uuid4().hex[:8])
        short_fc = "".join(ch for ch in fc_id if ch.isalnum() or ch == "_")[:16] or uuid.uuid4().hex[:8]
        dlg_run_id = f"dlg_{seq}_{short_fc}"
        iso_scope = f"sub:{seq}:{short_fc}"

        node_name = str(getattr(node, "name", None) or agent_name)
        expected_branch = BranchPath.create_sub_branch(
            base_branch, name=node_name, run_id=dlg_run_id
        )
        child_frame.branch = expected_branch

        effective_max_tokens = (
            min(self.policy.max_subagent_tokens, int(max_tokens))
            if max_tokens is not None and int(max_tokens) > 0
            else self.policy.max_subagent_tokens
        )
        budget = _BranchTokenBudget(
            branch=expected_branch,
            max_tokens=effective_max_tokens,
            max_llm_calls=self.policy.max_llm_calls_per_subagent,
            depth=child_frame.depth,
            parent_branch=base_branch,
        )
        self._branch_budgets[expected_branch] = budget

        req_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None and float(timeout_seconds) > 0
            else self.policy.default_timeout_seconds
        )
        effective_timeout = min(req_timeout, self.policy.max_timeout_seconds)
        rem_run = self._remaining_run_timeout()
        if rem_run is not None:
            effective_timeout = min(effective_timeout, rem_run)

        lease_stack = ExitStack()
        if is_cached_blueprint:
            lease_stack.enter_context(
                self.runner_adapter.acquire_blueprint_lease(lease_node if lease_node is not None else node)
            )

        slot_acquired = False
        cancelled = False
        frame_token: Optional[contextvars.Token[Optional[_DelegationFrame]]] = None
        sub_ctx_token: Optional[contextvars.Token[Optional[_ActiveSubagentContext]]] = None
        exec_node = node
        if (
            effective_timeout > 0
            and hasattr(node, "model_copy")
            and "timeout" in getattr(type(node), "model_fields", {})
        ):
            exec_node = node.model_copy(update={"timeout": float(effective_timeout)})
        try:
            await self._acquire_slot(
                branch=expected_branch,
                parent_branch=base_branch,
                release_parent_slot=not is_background,
            )
            slot_acquired = True
            frame_token = _DELEGATION_FRAME_CTX.set(child_frame)
            sub_ctx_token = _ACTIVE_SUBAGENT_CONTEXT.set(
                _ActiveSubagentContext(
                    coordinator=self,
                    is_background=is_background,
                    agent_name=agent_name,
                )
            )

            async with asyncio.timeout(effective_timeout + 5.0):
                raw_output = await tool_context.run_node(
                    exec_node,
                    node_input=node_input,
                    run_id=dlg_run_id,
                    use_sub_branch=True,
                    override_isolation_scope=iso_scope,
                    raise_on_wait=True,
                )

            return DelegationOutcome(
                status="completed",
                mode=mode,
                agent_name=agent_name,
                output=raw_output if raw_output is not None else "",
                subagent_branch=expected_branch,
                depth=child_frame.depth,
                tokens_used=budget.used_tokens,
                duration_ms=int((time.monotonic() - started_at) * 1000),
            )
        except (NodeTimeoutError, TimeoutError):
            return DelegationOutcome(
                status="error",
                mode=mode,
                agent_name=agent_name,
                error_code="SUBAGENT_TIMEOUT",
                error=(
                    f"Sub-agent '{agent_name}' exceeded timeout of "
                    f"{effective_timeout:.1f}s"
                ),
                subagent_branch=expected_branch,
                depth=child_frame.depth,
                tokens_used=budget.used_tokens,
                duration_ms=int((time.monotonic() - started_at) * 1000),
            )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except NodeInterruptedError as exc:
            if (
                self.policy.allow_hitl_resurface
                and not is_background
                and self._hitl_resurfaced_count < 1
            ):
                self._hitl_resurfaced_count += 1
                logger.info(
                    "Resurfacing interactive interrupt(s) %s from sub-agent '%s' to parent run",
                    sorted(exc.interrupt_ids),
                    agent_name,
                )
                raise
            suppressed = {str(i) for i in exc.interrupt_ids if i}
            self.suppressed_interrupt_ids.update(suppressed)
            if suppressed:
                ctx_int = getattr(tool_context, "_interrupt_ids", None)
                if isinstance(ctx_int, set):
                    ctx_int.difference_update(suppressed)
                inv_int = getattr(inv_ctx, "_interrupt_ids", None)
                if isinstance(inv_int, set):
                    inv_int.difference_update(suppressed)
                sched_state = getattr(
                    getattr(inv_ctx, "_dynamic_node_scheduler", None),
                    "_state",
                    None,
                )
                sched_ints = getattr(sched_state, "interrupt_ids", None)
                if isinstance(sched_ints, set):
                    sched_ints.difference_update(suppressed)
                wf_sched_state = getattr(
                    getattr(tool_context, "_workflow_scheduler", None),
                    "_state",
                    None,
                )
                wf_sched_ints = getattr(wf_sched_state, "interrupt_ids", None)
                if isinstance(wf_sched_ints, set):
                    wf_sched_ints.difference_update(suppressed)
            return DelegationOutcome(
                status="error",
                mode=mode,
                agent_name=agent_name,
                error_code="SUBAGENT_INTERRUPTED",
                error=(
                    f"Sub-agent '{agent_name}' attempted an interactive pause/interrupt "
                    f"({sorted(exc.interrupt_ids)}), which is not supported inside dynamic sub-agents."
                ),
                subagent_branch=expected_branch,
                depth=child_frame.depth,
                tokens_used=budget.used_tokens,
                duration_ms=int((time.monotonic() - started_at) * 1000),
            )
        except DynamicNodeFailError as exc:
            inner_err = getattr(exc, "error", None)
            domain_cause = _unwrap_domain_cause(inner_err) or _unwrap_domain_cause(exc)
            err_msg = str(domain_cause) if domain_cause else (str(inner_err) if inner_err else str(exc))
            if isinstance(inner_err, (NodeTimeoutError, TimeoutError)):
                err_code = "SUBAGENT_TIMEOUT"
            elif domain_cause is not None:
                err_code = getattr(domain_cause, "code", None) or type(domain_cause).__name__
            else:
                err_code = getattr(inner_err, "code", None) or "SUBAGENT_FAILED"
            return DelegationOutcome(
                status="error",
                mode=mode,
                agent_name=agent_name,
                error_code=str(err_code),
                error=err_msg,
                subagent_branch=expected_branch,
                depth=child_frame.depth,
                tokens_used=budget.used_tokens,
                duration_ms=int((time.monotonic() - started_at) * 1000),
            )
        except Exception as exc:
            domain_cause = _unwrap_domain_cause(exc)
            logger.warning(
                "Delegated sub-agent '%s' failed (%s): %s",
                agent_name,
                type(domain_cause or exc).__name__,
                domain_cause or exc,
                exc_info=True,
            )
            eff_exc = domain_cause or exc
            return DelegationOutcome(
                status="error",
                mode=mode,
                agent_name=agent_name,
                error_code=getattr(eff_exc, "code", None) or type(eff_exc).__name__,
                error=str(eff_exc),
                subagent_branch=expected_branch,
                depth=child_frame.depth,
                tokens_used=budget.used_tokens,
                duration_ms=int((time.monotonic() - started_at) * 1000),
            )
        finally:
            if sub_ctx_token is not None:
                _ACTIVE_SUBAGENT_CONTEXT.reset(sub_ctx_token)
            if frame_token is not None:
                _DELEGATION_FRAME_CTX.reset(frame_token)
            if slot_acquired:
                await self._release_slot(
                    branch=expected_branch,
                    parent_branch=base_branch,
                    reacquire_parent=(not cancelled and not is_background),
                    release_parent_slot=not is_background,
                )
            if not is_cached_blueprint:
                await self.runner_adapter.close_unpooled_node_toolsets(node)
            lease_stack.close()

    # -----------------------------------------------------------------------
    # Background Sub-Agent Fleet Management
    # -----------------------------------------------------------------------

    def subagent_status(self, job_id: str, *, include_output: bool = True) -> dict[str, Any]:
        """Return current status (and output when finished) for a background sub-agent job."""
        rec = self._bg_jobs.get((job_id or "").strip())
        if rec is None:
            return {
                "status": "error",
                "error_code": "SUBAGENT_NOT_FOUND",
                "error": f"Background sub-agent job '{job_id}' not found.",
            }
        return rec.to_summary(include_output=include_output)

    def subagent_list(self, *, include_completed: bool = True) -> dict[str, Any]:
        """List background sub-agent jobs spawned during the active Run."""
        jobs = [
            rec.to_summary(include_output=False)
            for rec in self._bg_jobs.values()
            if include_completed or rec.status == "running"
        ]
        running_count = sum(1 for r in self._bg_jobs.values() if r.status == "running")
        return {
            "status": "ok",
            "total": len(jobs),
            "running": running_count,
            "jobs": jobs,
        }

    async def subagent_wait(
        self,
        *,
        job_ids: Optional[list[str]] = None,
        timeout_seconds: float = 30.0,
        wait_all: bool = True,
    ) -> dict[str, Any]:
        """Wait for one or more background sub-agent jobs to complete or timeout."""
        if job_ids:
            targets = [
                self._bg_jobs[jid.strip()]
                for jid in job_ids
                if jid and jid.strip() in self._bg_jobs
            ]
            missing = [
                jid for jid in job_ids if not jid or jid.strip() not in self._bg_jobs
            ]
        else:
            targets = list(self._bg_jobs.values())
            missing = []

        if not targets:
            return {
                "status": "ok",
                "timed_out": False,
                "completed_count": 0,
                "still_running": 0,
                "missing_job_ids": missing,
                "jobs": [],
            }

        eff_timeout = max(0.05, float(timeout_seconds))
        rem_run = self._remaining_run_timeout()
        if rem_run is not None:
            eff_timeout = min(eff_timeout, rem_run)

        pending_waiters: dict[asyncio.Task[bool], _BackgroundSubagentRecord] = {
            asyncio.create_task(rec.done_event.wait()): rec
            for rec in targets
            if not rec.done_event.is_set()
        }
        timed_out = False
        if pending_waiters:
            return_when = asyncio.ALL_COMPLETED if wait_all else asyncio.FIRST_COMPLETED
            _done, still_pending = await asyncio.wait(
                pending_waiters.keys(),
                timeout=eff_timeout,
                return_when=return_when,
            )
            timed_out = bool(still_pending) and wait_all or (not _done and bool(still_pending))
            for waiter in still_pending:
                waiter.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)

        summaries = [rec.to_summary(include_output=True) for rec in targets]
        completed_count = sum(1 for rec in targets if rec.done_event.is_set())
        still_running = sum(1 for rec in targets if rec.status == "running")
        payload: dict[str, Any] = {
            "status": "timeout" if timed_out else "ok",
            "timed_out": timed_out,
            "completed_count": completed_count,
            "still_running": still_running,
            "jobs": summaries,
        }
        if missing:
            payload["missing_job_ids"] = missing
        return payload

    async def subagent_cancel(self, job_id: str) -> dict[str, Any]:
        """Cancel a running background sub-agent job."""
        rec = self._bg_jobs.get((job_id or "").strip())
        if rec is None:
            return {
                "status": "error",
                "error_code": "SUBAGENT_NOT_FOUND",
                "error": f"Background sub-agent job '{job_id}' not found.",
            }
        if rec.status == "running" and not rec.task.done():
            rec.task.cancel()
            try:
                await rec.task
            except (asyncio.CancelledError, Exception):
                pass
            if rec.status == "running":
                rec.status = "cancelled"
                rec.finished_at_mono = time.monotonic()
                rec.done_event.set()
        return rec.to_summary(include_output=False)

    async def cancel_all_background_subagents(self) -> int:
        """Cancel and await all still-running background sub-agent tasks for this Run."""
        running_tasks: list[asyncio.Task[DelegationOutcome]] = []
        for rec in self._bg_jobs.values():
            if not rec.task.done():
                rec.task.cancel()
                running_tasks.append(rec.task)
        if not running_tasks:
            return 0
        await asyncio.gather(*running_tasks, return_exceptions=True)
        for rec in self._bg_jobs.values():
            if rec.status == "running":
                rec.status = "cancelled"
                rec.finished_at_mono = time.monotonic()
                rec.done_event.set()
        return len(running_tasks)


# ---------------------------------------------------------------------------
# ADK Built-in Function Tools
# ---------------------------------------------------------------------------


async def spawn_subagent(
    role: str,
    instruction: str,
    task: str,
    context: Optional[str] = None,
    tools: Optional[list[str]] = None,
    model_provider: Optional[str] = None,
    model_name: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
    max_output_tokens: Optional[int] = None,
    background: bool = False,
    *,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Dynamically spawn a temporary isolated sub-agent to execute a focused sub-task.

    Args:
        role: Concise identifier/role name for the sub-agent (e.g. "researcher", "data_analyst").
        instruction: System instruction defining how this temporary sub-agent should behave.
        task: Self-contained description of the task to complete and expected output format.
        context: Optional focused background context passed to the sub-agent (isolated from full chat history).
        tools: Optional list of allowed built-in tool names for this sub-agent.
            Defaults to an empty list `[]` (no tools). Explicitly pass only the exact
            tools required for this sub-task (e.g. `["calculate_math"]`).
        model_provider: Optional model provider override if permitted by policy.
        model_name: Optional model name override if permitted by policy.
        timeout_seconds: Optional execution timeout cap in seconds.
        max_output_tokens: Optional maximum output tokens per model response (mapped to ADK
            GenerateContentConfig.max_output_tokens / GPT max_output_tokens or max_completion_tokens).
            Does not restrict the branch total token budget; leave unset unless capping reply length.
        background: If True, launch the sub-agent asynchronously and return a `job_id` immediately.
            Use `subagent_status`, `subagent_wait`, `subagent_cancel`, or `subagent_list` to manage it.
    """
    coord = get_current_delegation_coordinator()
    if coord is None:
        return {
            "status": "error",
            "error_code": "DELEGATION_UNAVAILABLE",
            "error": "Delegation coordinator is not bound to the active run.",
        }
    return await coord.spawn_subagent(
        tool_context=tool_context,
        role=role,
        instruction=instruction,
        task=task,
        context=context,
        tools=tools,
        model_provider=model_provider,
        model_name=model_name,
        timeout_seconds=timeout_seconds,
        max_output_tokens=max_output_tokens,
        background=background,
    )


async def list_registered_agents(
    query: Optional[str] = None,
    limit: int = 20,
    *,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Discover active, published specialist Agents registered in the current App.

    Args:
        query: Optional keyword to filter agents by slug, name, or description.
        limit: Maximum number of agents to return (1-100).
    """
    del tool_context
    coord = get_current_delegation_coordinator()
    if coord is None:
        return {
            "status": "error",
            "error_code": "DELEGATION_UNAVAILABLE",
            "error": "Delegation coordinator is not bound to the active run.",
        }
    return await coord.list_registered_agents(query=query, limit=limit)


async def call_registered_agent(
    agent_slug: str,
    task: str,
    context: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
    max_tokens: Optional[int] = None,
    *,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Invoke a published specialist Agent in the current App by its slug.

    Args:
        agent_slug: The slug of the published Agent to invoke (use list_registered_agents to discover).
        task: Clear, self-contained task input for the specialist Agent.
        context: Optional focused background context to pass along with the task.
        timeout_seconds: Optional execution timeout cap in seconds.
        max_tokens: Optional token budget cap for this delegated invocation.
    """
    coord = get_current_delegation_coordinator()
    if coord is None:
        return {
            "status": "error",
            "error_code": "DELEGATION_UNAVAILABLE",
            "error": "Delegation coordinator is not bound to the active run.",
        }
    return await coord.call_registered_agent(
        tool_context=tool_context,
        agent_slug=agent_slug,
        task=task,
        context=context,
        timeout_seconds=timeout_seconds,
        max_tokens=max_tokens,
    )


async def subagent_status(
    job_id: str,
    *,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Check the status and result of a background sub-agent launched via `spawn_subagent(background=True)`.

    Args:
        job_id: The `job_id` returned when the background sub-agent was launched.
    """
    del tool_context
    coord = get_current_delegation_coordinator()
    if coord is None:
        return {
            "status": "error",
            "error_code": "DELEGATION_UNAVAILABLE",
            "error": "Delegation coordinator is not bound to the active run.",
        }
    return coord.subagent_status(job_id)


async def subagent_wait(
    job_ids: Optional[list[str]] = None,
    timeout_seconds: float = 30.0,
    wait_all: bool = True,
    *,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Wait for one or more background sub-agents to finish.

    Args:
        job_ids: Optional list of specific `job_id`s to wait for; defaults to all background jobs.
        timeout_seconds: Maximum seconds to wait before returning current progress.
        wait_all: If True, wait for all target jobs; if False, return when any target job completes.
    """
    del tool_context
    coord = get_current_delegation_coordinator()
    if coord is None:
        return {
            "status": "error",
            "error_code": "DELEGATION_UNAVAILABLE",
            "error": "Delegation coordinator is not bound to the active run.",
        }
    return await coord.subagent_wait(
        job_ids=job_ids,
        timeout_seconds=timeout_seconds,
        wait_all=wait_all,
    )


async def subagent_cancel(
    job_id: str,
    *,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Cancel a running background sub-agent job by its `job_id`.

    Args:
        job_id: The `job_id` returned when the background sub-agent was launched.
    """
    del tool_context
    coord = get_current_delegation_coordinator()
    if coord is None:
        return {
            "status": "error",
            "error_code": "DELEGATION_UNAVAILABLE",
            "error": "Delegation coordinator is not bound to the active run.",
        }
    return await coord.subagent_cancel(job_id)


async def subagent_list(
    include_completed: bool = True,
    *,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """List background sub-agent jobs spawned during the current Run.

    Args:
        include_completed: Include completed, failed, and cancelled jobs in the list.
    """
    del tool_context
    coord = get_current_delegation_coordinator()
    if coord is None:
        return {
            "status": "error",
            "error_code": "DELEGATION_UNAVAILABLE",
            "error": "Delegation coordinator is not bound to the active run.",
        }
    return coord.subagent_list(include_completed=include_completed)


async def ask_parent(
    question: str,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Escalate one blocking decision to the parent/user and return its answer.

    Reuses the active Run's single `allow_hitl_resurface` bubble budget when
    running inside a foreground blocking sub-agent. In background, headless, or
    budget-exhausted contexts, returns a graceful note instead of hanging.

    Args:
        question: The decision needed, phrased so a brief reply unblocks you.
    """
    if not question or not str(question).strip():
        return {"success": False, "error": "Question text is required."}
    clean_question = str(question).strip()

    tc = getattr(tool_context, "tool_confirmation", None)
    if tc is not None:
        if not bool(getattr(tc, "confirmed", False)):
            return {"answer": None, "note": "The parent declined to answer."}
        return {"answer": _extract_parent_answer(getattr(tc, "payload", None))}

    from saas_agent.sandbox.manager import get_current_sandbox_runtime

    sbx_binding = get_current_sandbox_runtime()
    if sbx_binding is not None and bool(getattr(sbx_binding, "headless", False)):
        return {"answer": None, "note": _ASK_PARENT_NO_PARENT_NOTE}

    sub_ctx = _ACTIVE_SUBAGENT_CONTEXT.get()
    if sub_ctx is not None:
        if (
            sub_ctx.is_background
            or not sub_ctx.coordinator.policy.allow_hitl_resurface
            or sub_ctx.coordinator._hitl_resurfaced_count >= 1
        ):
            return {"answer": None, "note": _ASK_PARENT_NO_PARENT_NOTE}

    tool_context.request_confirmation(
        hint=clean_question,
        payload={"kind": "ask_parent", "question": clean_question},
    )
    return {
        "status": "awaiting_parent",
        "summary": f"Escalated to parent: {clean_question}",
    }
