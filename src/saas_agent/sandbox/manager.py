"""SaaS Sandbox Manager: tenant/user/session-isolated lifecycle, TTL renewal, reaping, and recovery."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import contextvars
from dataclasses import dataclass, field
from datetime import timedelta
import logging
from typing import Any, AsyncGenerator, Callable, Mapping, Optional
import uuid

from ag_ui.core import BaseEvent
from sqlalchemy.exc import IntegrityError

from saas_agent.billing.plan_guard import (
    check_sandbox_plan_and_wallet,
    settle_sandbox_usage,
)
from saas_agent.config import Settings, get_settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import (
    DomainError,
    PermissionDeniedError,
    QuotaExceededError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AppCredentialModel,
    AppModel,
    SandboxModel,
    SandboxStatus,
    utcnow,
)
from sqlalchemy import select
from saas_agent.domain.repositories import (
    AuditLogRepository,
    ConversationRepository,
    SandboxRepository,
)
from saas_agent.infra.database import DatabaseManager
from saas_agent.infra.redis_client import RedisManager
from saas_agent.sandbox.backends import SandboxBackendAdapter, create_sandbox_backend
from saas_agent.sandbox.metrics import (
    SANDBOX_ACTIVE_GAUGE,
    SANDBOX_EXECUTIONS_COUNTER,
    SANDBOX_RECOVERIES_COUNTER,
)
from saas_agent.sandbox.policy import (
    SandboxSecurityPolicy,
    redact_command_for_audit,
    resolve_sandbox_policy,
)

logger = logging.getLogger(__name__)

_REDIS_UNLOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


@dataclass
class SandboxRuntimeBinding:
    """Per-run runtime context binding a sandbox execution to verified App/User/Session IDs."""

    app_id: uuid.UUID
    user_id: uuid.UUID
    adk_session_id: str
    conversation_id: Optional[uuid.UUID] = None
    agent_id: Optional[uuid.UUID] = None
    run_id: Optional[uuid.UUID] = None
    sandbox_manager: Optional["SandboxManager"] = None
    emit_agui_event: Optional[Callable[[BaseEvent], Any]] = None
    pending_events: list[BaseEvent] = field(default_factory=list)
    headless: bool = False
    headless_block_ask: bool = True
    allowed_secret_keys: Optional[frozenset[str]] = None


_SANDBOX_RUNTIME_CTX: contextvars.ContextVar[Optional[SandboxRuntimeBinding]] = (
    contextvars.ContextVar("saas_sandbox_runtime_ctx", default=None)
)


class _SandboxRuntimeScope:
    def __init__(self, binding: SandboxRuntimeBinding) -> None:
        self._binding = binding
        self._token: Optional[contextvars.Token[Optional[SandboxRuntimeBinding]]] = None

    def __enter__(self) -> SandboxRuntimeBinding:
        self._token = _SANDBOX_RUNTIME_CTX.set(self._binding)
        return self._binding

    def __exit__(self, *_exc: Any) -> None:
        if self._token is not None:
            _SANDBOX_RUNTIME_CTX.reset(self._token)
            self._token = None


def bind_sandbox_runtime(binding: SandboxRuntimeBinding) -> _SandboxRuntimeScope:
    """Bind verified App/User/Session/Run metadata onto the active async context."""
    return _SandboxRuntimeScope(binding)


def get_current_sandbox_runtime() -> Optional[SandboxRuntimeBinding]:
    """Return the active `SandboxRuntimeBinding` if inside an execution context."""
    return _SANDBOX_RUNTIME_CTX.get()


class SandboxManager:
    """Authoritative coordinator for multi-tenant sandbox creation, reuse, renewal, closing, and recovery."""

    def __init__(
        self,
        *,
        db_manager: DatabaseManager,
        redis_manager: Optional[RedisManager] = None,
        settings: Optional[Settings] = None,
        credential_vault: Optional[CredentialVault] = None,
    ) -> None:
        self._db = db_manager
        self._redis = redis_manager
        self._settings = settings or get_settings()
        self._credential_vault = credential_vault
        self._adapters: dict[uuid.UUID, SandboxBackendAdapter] = {}
        self._local_locks: dict[str, asyncio.Lock] = {}
        self._reaper_task: Optional[asyncio.Task[None]] = None

    async def _resolve_e2b_api_key(
        self,
        db_session: Any,
        *,
        app_id: uuid.UUID,
        env_spec: Optional[Mapping[str, Any]] = None,
    ) -> tuple[Optional[str], bool]:
        """Resolve E2B API key precedence: explicit spec -> App BYOK ('e2b') -> platform setting.

        Returns `(api_key, used_byok)`.
        """
        raw_spec_key = (env_spec or {}).get("api_key")
        if raw_spec_key and str(raw_spec_key).strip():
            return str(raw_spec_key).strip(), True
        if self._credential_vault is not None:
            cred = await db_session.scalar(
                select(AppCredentialModel)
                .where(
                    AppCredentialModel.app_id == app_id,
                    AppCredentialModel.provider.in_(("e2b", "e2b_sandbox")),
                    AppCredentialModel.is_active.is_(True),
                )
                .order_by(AppCredentialModel.priority.asc(), AppCredentialModel.updated_at.desc())
                .limit(1)
            )
            if cred is not None:
                plain = self._credential_vault.decrypt_secret(cred.encrypted_api_key)
                if plain and plain.strip():
                    return plain.strip(), True
        return self._settings.e2b_api_key, False

    def _get_local_lock(self, lock_key: str) -> asyncio.Lock:
        lock = self._local_locks.get(lock_key)
        if lock is None:
            lock = self._local_locks[lock_key] = asyncio.Lock()
        return lock

    @asynccontextmanager
    async def _acquire_scope_lock(
        self, lock_key: str, *, ttl_seconds: int = 30
    ) -> AsyncGenerator[None, None]:
        local_lock = self._get_local_lock(lock_key)
        async with local_lock:
            redis_client = self._redis.client if self._redis is not None else None
            if redis_client is None:
                yield
                return

            redis_key = f"saas:sandbox:lock:{lock_key}"
            token = uuid.uuid4().hex
            acquired = False
            for _ in range(100):
                try:
                    if await redis_client.set(redis_key, token, ex=ttl_seconds, nx=True):
                        acquired = True
                        break
                except Exception as exc:
                    logger.warning("Redis sandbox lock unavailable (%s); using local lock", exc)
                    yield
                    return
                await asyncio.sleep(0.05)

            if not acquired:
                raise DomainError(
                    "Timed out waiting for concurrent sandbox initialization lock",
                    code="SANDBOX_LOCK_TIMEOUT",
                )
            try:
                yield
            finally:
                with suppress(Exception):
                    await redis_client.eval(_REDIS_UNLOCK_LUA, 1, redis_key, token)

    def _track_adapter(self, sandbox_id: uuid.UUID, adapter: SandboxBackendAdapter) -> None:
        if sandbox_id not in self._adapters:
            SANDBOX_ACTIVE_GAUGE.labels(backend=adapter.backend_type).inc()
        self._adapters[sandbox_id] = adapter

    def _untrack_adapter(self, sandbox_id: uuid.UUID) -> Optional[SandboxBackendAdapter]:
        adapter = self._adapters.pop(sandbox_id, None)
        if adapter is not None:
            SANDBOX_ACTIVE_GAUGE.labels(backend=adapter.backend_type).dec()
        return adapter

    async def _verify_session_ownership(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        adk_session_id: str,
    ) -> tuple[Optional[uuid.UUID], Optional[uuid.UUID], Optional[dict[str, Any]]]:
        async with self._db.session(app_id=app_id) as db_session:
            binding = await ConversationRepository(db_session).get_verified_session_binding(
                app_id=app_id,
                adk_session_id=adk_session_id,
                user_id=user_id,
            )
            app_row = await db_session.get(AppModel, app_id)
            app_settings = dict(app_row.settings or {}) if app_row else {}
            return binding.conversation_id, binding.agent_id, app_settings

    async def get_or_create_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        adk_session_id: str,
        env_spec: Optional[Mapping[str, Any]] = None,
        conversation_id: Optional[uuid.UUID] = None,
        agent_id: Optional[uuid.UUID] = None,
        verify_session_binding: bool = True,
    ) -> tuple[SandboxModel, SandboxBackendAdapter, SandboxSecurityPolicy, str, bool]:
        """Resolve an existing isolated sandbox or create/recover one.

        Returns `(sandbox_model, adapter, policy, action, recovered)` where `action` is
        `'created'`, `'reused'`, or `'recovered'`.
        """
        spec = dict(env_spec or {})
        scope = str(spec.get("scope") or "session").strip().lower()
        if scope not in ("session", "user"):
            raise DomainError(f"Unsupported sandbox scope '{scope}'; expected 'session' or 'user'")
        env_key = str(spec.get("env_key") or spec.get("name") or "default").strip()[:64] or "default"
        backend_type = str(
            spec.get("type") or self._settings.sandbox_default_backend or "e2b"
        ).strip().lower()

        app_settings: dict[str, Any] = {}
        if verify_session_binding:
            bound_conv_id, bound_agent_id, app_settings = await self._verify_session_ownership(
                app_id=app_id,
                user_id=user_id,
                adk_session_id=adk_session_id,
            )
            conversation_id = conversation_id or bound_conv_id
            agent_id = agent_id or bound_agent_id
        else:
            async with self._db.session(app_id=app_id) as db_session:
                app_row = await db_session.get(AppModel, app_id)
                app_settings = dict(app_row.settings or {}) if app_row else {}

        policy = resolve_sandbox_policy(
            spec,
            settings=self._settings,
            app_settings=app_settings,
        )
        scope_id = adk_session_id if scope == "session" else str(user_id)
        lock_key = f"{app_id}:{user_id}:{scope}:{scope_id}:{env_key}"

        async with self._acquire_scope_lock(lock_key):
            now = utcnow()
            prior_recovery_count = 0
            existing: Optional[SandboxModel] = None

            async with self._db.session(app_id=app_id) as db_session:
                repo = SandboxRepository(db_session)
                existing = await repo.get_active_for_scope(
                    app_id,
                    user_id=user_id,
                    adk_session_id=adk_session_id,
                    scope=scope,
                    env_key=env_key,
                )

                if existing is not None and existing.expires_at <= now:
                    prior_recovery_count = int(existing.recovery_count or 0) + 1
                    stale_adapter = self._untrack_adapter(existing.id)
                    if stale_adapter is not None:
                        with suppress(Exception):
                            await stale_adapter.destroy()
                    await settle_sandbox_usage(
                        db_session,
                        sandbox_row=existing,
                        closed_at=now,
                        settings=self._settings,
                    )
                    await repo.update_sandbox(
                        app_id,
                        existing.id,
                        status=SandboxStatus.EXPIRED.value,
                        closed_at=now,
                        last_error="Sandbox TTL expired before reuse; replaced automatically",
                    )
                    await AuditLogRepository(db_session).record_event(
                        app_id=app_id,
                        actor_user_id=user_id,
                        action="sandbox.expire",
                        resource_type="sandbox",
                        resource_id=str(existing.id),
                        details={"adk_session_id": adk_session_id, "reason": "ttl_expired"},
                    )
                    existing = None

            if existing is not None:
                adapter = self._adapters.get(existing.id)
                if adapter is None:
                    reuse_spec = dict(spec)
                    reuse_spec["image"] = existing.image or spec.get("image")
                    if existing.backend_type == "e2b":
                        async with self._db.session(app_id=app_id) as db_session:
                            e2b_key, _used_byok = await self._resolve_e2b_api_key(
                                db_session, app_id=app_id, env_spec=spec
                            )
                        if e2b_key:
                            reuse_spec["api_key"] = e2b_key
                    elif existing.backend_type == "opensandbox" and existing.external_sandbox_id:
                        reuse_spec["sandbox_id"] = existing.external_sandbox_id
                    adapter = create_sandbox_backend(
                        existing.backend_type,
                        app_id=str(app_id),
                        user_id=str(user_id),
                        scope_id=scope_id,
                        env_key=env_key,
                        env_spec=reuse_spec,
                        policy=policy,
                        settings=self._settings,
                    )
                    ext_id, recovered = await adapter.start_or_attach(
                        existing_external_id=existing.external_sandbox_id
                    )
                else:
                    if await adapter.is_alive():
                        await adapter.renew_ttl(policy.ttl_seconds)
                        ext_id = adapter.external_sandbox_id or existing.external_sandbox_id
                        recovered = False
                    else:
                        ext_id, recovered = await adapter.start_or_attach(
                            existing_external_id=existing.external_sandbox_id
                        )
                        recovered = True

                self._track_adapter(existing.id, adapter)
                new_expires = utcnow() + timedelta(seconds=policy.ttl_seconds)
                async with self._db.session(app_id=app_id) as db_session:
                    repo = SandboxRepository(db_session)
                    updated = await repo.update_sandbox(
                        app_id,
                        existing.id,
                        status=SandboxStatus.ACTIVE.value,
                        external_sandbox_id=ext_id,
                        working_dir=str(adapter.working_dir),
                        ttl_seconds=policy.ttl_seconds,
                        expires_at=new_expires,
                        last_active_at=utcnow(),
                        increment_recovery=recovered,
                        clear_error=True,
                    )
                    if recovered:
                        SANDBOX_RECOVERIES_COUNTER.labels(
                            app_id=str(app_id),
                            backend=existing.backend_type,
                        ).inc()
                        await AuditLogRepository(db_session).record_event(
                            app_id=app_id,
                            actor_user_id=user_id,
                            action="sandbox.recover",
                            resource_type="sandbox",
                            resource_id=str(updated.id),
                            details={
                                "backend": updated.backend_type,
                                "external_sandbox_id": ext_id,
                                "adk_session_id": adk_session_id,
                                "recovery_count": updated.recovery_count,
                            },
                        )
                    return (
                        updated,
                        adapter,
                        policy,
                        "recovered" if recovered else "reused",
                        recovered,
                    )

            # Enforce per-app and per-user active sandbox quotas before creating a new sandbox
            sbx_cfg = dict(app_settings.get("sandbox") or {}) if isinstance(app_settings.get("sandbox"), dict) else {}
            max_app = min(
                int(self._settings.sandbox_max_active_per_app),
                int(sbx_cfg.get("max_active_per_app") or self._settings.sandbox_max_active_per_app),
            )
            max_user = min(
                int(self._settings.sandbox_max_active_per_user),
                int(sbx_cfg.get("max_active_per_user") or self._settings.sandbox_max_active_per_user),
            )
            resolved_e2b_key: Optional[str] = None
            used_byok = False
            async with self._db.session(app_id=app_id) as db_session:
                if backend_type == "e2b":
                    resolved_e2b_key, used_byok = await self._resolve_e2b_api_key(
                        db_session, app_id=app_id, env_spec=spec
                    )
                await check_sandbox_plan_and_wallet(
                    db_session,
                    app_id=app_id,
                    used_byok=used_byok,
                    settings=self._settings,
                    backend_type=backend_type,
                )
                repo = SandboxRepository(db_session)
                app_active = await repo.count_active_sandboxes(app_id)
                if app_active >= max_app:
                    raise QuotaExceededError(
                        f"Active sandbox quota exceeded for app ({app_active}/{max_app})"
                    )
                user_active = await repo.count_active_sandboxes(app_id, user_id=user_id)
                if user_active >= max_user:
                    raise QuotaExceededError(
                        f"Active sandbox quota exceeded for user ({user_active}/{max_user})"
                    )

            effective_spec = dict(spec)
            if backend_type == "e2b" and resolved_e2b_key:
                effective_spec["api_key"] = resolved_e2b_key

            adapter = create_sandbox_backend(
                backend_type,
                app_id=str(app_id),
                user_id=str(user_id),
                scope_id=scope_id,
                env_key=env_key,
                env_spec=effective_spec,
                policy=policy,
                settings=self._settings,
            )
            ext_id, _ = await adapter.start_or_attach(existing_external_id=None)
            expires_at = utcnow() + timedelta(seconds=policy.ttl_seconds)

            try:
                async with self._db.session(app_id=app_id) as db_session:
                    repo = SandboxRepository(db_session)
                    snap = policy.to_snapshot()
                    snap["used_byok"] = used_byok
                    created = await repo.create_sandbox(
                        app_id=app_id,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        agent_id=agent_id,
                        adk_session_id=adk_session_id,
                        scope=scope,
                        env_key=env_key,
                        backend_type=backend_type,
                        external_sandbox_id=ext_id,
                        image=str(spec.get("image") or self._settings.sandbox_default_image),
                        working_dir=str(adapter.working_dir),
                        status=SandboxStatus.ACTIVE.value,
                        ttl_seconds=policy.ttl_seconds,
                        expires_at=expires_at,
                        resource_limits={
                            "cpu_count": policy.cpu_count,
                            "memory_mb": policy.memory_mb,
                            "command_timeout_seconds": policy.command_timeout_seconds,
                            "max_output_chars": policy.max_output_chars,
                            "max_file_bytes": policy.max_file_bytes,
                        },
                        policy_snapshot=snap,
                        metadata_json={"env_key": env_key},
                        used_byok=used_byok,
                    )
                    if prior_recovery_count > 0:
                        created = await repo.update_sandbox(
                            app_id,
                            created.id,
                            increment_recovery=True,
                        )
                        if prior_recovery_count > 1:
                            created.recovery_count = prior_recovery_count
                            await db_session.flush()
                    action_name = "sandbox.recover" if prior_recovery_count > 0 else "sandbox.create"
                    await AuditLogRepository(db_session).record_event(
                        app_id=app_id,
                        actor_user_id=user_id,
                        action=action_name,
                        resource_type="sandbox",
                        resource_id=str(created.id),
                        details={
                            "backend": backend_type,
                            "external_sandbox_id": ext_id,
                            "adk_session_id": adk_session_id,
                            "scope": scope,
                            "ttl_seconds": policy.ttl_seconds,
                            "recovered_from_expired": prior_recovery_count > 0,
                        },
                    )
            except IntegrityError:
                with suppress(Exception):
                    await adapter.destroy()
                raise
            except Exception:
                with suppress(Exception):
                    await adapter.destroy()
                raise

            self._track_adapter(created.id, adapter)
            if prior_recovery_count > 0:
                SANDBOX_RECOVERIES_COUNTER.labels(
                    app_id=str(app_id),
                    backend=backend_type,
                ).inc()
                return created, adapter, policy, "recovered", True
            return created, adapter, policy, "created", False

    async def sync_recovered_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        sandbox_id: uuid.UUID,
        new_external_id: Optional[str],
        ttl_seconds: int,
        reason: str = "midflight_recovery",
    ) -> SandboxModel:
        """Persist a new external sandbox ID when a backend recovers mid-flight."""
        async with self._db.session(app_id=app_id) as db_session:
            repo = SandboxRepository(db_session)
            updated = await repo.update_sandbox(
                app_id,
                sandbox_id,
                status=SandboxStatus.ACTIVE.value,
                external_sandbox_id=new_external_id,
                expires_at=utcnow() + timedelta(seconds=ttl_seconds),
                last_active_at=utcnow(),
                increment_recovery=True,
                clear_error=True,
            )
            SANDBOX_RECOVERIES_COUNTER.labels(
                app_id=str(app_id),
                backend=updated.backend_type,
            ).inc()
            await AuditLogRepository(db_session).record_event(
                app_id=app_id,
                actor_user_id=user_id,
                action="sandbox.recover",
                resource_type="sandbox",
                resource_id=str(sandbox_id),
                details={
                    "reason": reason,
                    "external_sandbox_id": new_external_id,
                    "recovery_count": updated.recovery_count,
                },
            )
            return updated

    async def touch_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        sandbox_id: uuid.UUID,
        ttl_seconds: int,
    ) -> None:
        """Refresh `last_active_at` and `expires_at` after successful tool usage."""
        now = utcnow()
        async with self._db.session(app_id=app_id) as db_session:
            await SandboxRepository(db_session).update_sandbox(
                app_id,
                sandbox_id,
                last_active_at=now,
                expires_at=now + timedelta(seconds=ttl_seconds),
            )

    async def get_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        sandbox_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> SandboxModel:
        async with self._db.session(app_id=app_id) as db_session:
            return await SandboxRepository(db_session).get_sandbox(
                app_id, sandbox_id, user_id=user_id
            )

    async def list_sandboxes(
        self,
        *,
        app_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        conversation_id: Optional[uuid.UUID] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[SandboxModel]:
        async with self._db.session(app_id=app_id) as db_session:
            rows = await SandboxRepository(db_session).list_sandboxes(
                app_id,
                user_id=user_id,
                conversation_id=conversation_id,
                status=status,
                limit=limit,
                offset=offset,
            )
            return list(rows)

    async def renew_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        sandbox_id: uuid.UUID,
        actor_user_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        ttl_seconds: Optional[int] = None,
    ) -> SandboxModel:
        """Extend sandbox TTL both on the remote provider and in PostgreSQL."""
        async with self._db.session(app_id=app_id) as db_session:
            repo = SandboxRepository(db_session)
            row = await repo.get_sandbox(app_id, sandbox_id, user_id=user_id)
            if row.status in (SandboxStatus.CLOSED.value, SandboxStatus.EXPIRED.value):
                raise DomainError(
                    f"Cannot renew sandbox '{sandbox_id}' in status '{row.status}'",
                    code="SANDBOX_NOT_ACTIVE",
                )
            app_row = await db_session.get(AppModel, app_id)
            app_settings = dict(app_row.settings or {}) if app_row else {}
            policy = resolve_sandbox_policy(
                row.policy_snapshot,
                settings=self._settings,
                app_settings=app_settings,
            )
            effective_ttl = policy.clamp_ttl(ttl_seconds or row.ttl_seconds)

        adapter = self._adapters.get(sandbox_id)
        if adapter is None and row.backend_type == "e2b" and row.external_sandbox_id:
            renew_spec: dict[str, Any] = {"image": row.image}
            async with self._db.session(app_id=app_id) as db_session:
                e2b_key, _ = await self._resolve_e2b_api_key(db_session, app_id=app_id)
            if e2b_key:
                renew_spec["api_key"] = e2b_key
            adapter = create_sandbox_backend(
                row.backend_type,
                app_id=str(row.app_id),
                user_id=str(row.user_id),
                scope_id=row.adk_session_id,
                env_key=row.env_key,
                env_spec=renew_spec,
                policy=policy,
                settings=self._settings,
            )
            await adapter.start_or_attach(existing_external_id=row.external_sandbox_id)
            self._track_adapter(sandbox_id, adapter)
        elif adapter is not None:
            await adapter.renew_ttl(effective_ttl)

        now = utcnow()
        async with self._db.session(app_id=app_id) as db_session:
            updated = await SandboxRepository(db_session).update_sandbox(
                app_id,
                sandbox_id,
                ttl_seconds=effective_ttl,
                expires_at=now + timedelta(seconds=effective_ttl),
                last_active_at=now,
            )
            await AuditLogRepository(db_session).record_event(
                app_id=app_id,
                actor_user_id=actor_user_id,
                action="sandbox.renew",
                resource_type="sandbox",
                resource_id=str(sandbox_id),
                details={"ttl_seconds": effective_ttl},
            )
            return updated

    async def _destroy_remote_sandbox_by_row(self, row: SandboxModel) -> None:
        """Best-effort remote teardown when closing or reaping a sandbox owned by another worker."""
        if not row.external_sandbox_id:
            return
        if row.backend_type == "e2b":
            async with self._db.session(app_id=row.app_id) as db_session:
                api_key, _ = await self._resolve_e2b_api_key(db_session, app_id=row.app_id)
            if api_key:
                with suppress(Exception):
                    from e2b import AsyncSandbox

                    sbx = await AsyncSandbox.connect(
                        row.external_sandbox_id, api_key=api_key
                    )
                    await sbx.kill()
        elif row.backend_type == "opensandbox":
            with suppress(Exception):
                from google.adk.integrations.opensandbox._opensandbox_environment import (
                    OpenSandboxEnvironment,
                )

                env = OpenSandboxEnvironment(sandbox_id=row.external_sandbox_id)
                await env.initialize()
                env._owns_sandbox = True
                await env.close()
        elif row.backend_type == "daytona":
            with suppress(Exception):
                from daytona import AsyncDaytona, DaytonaConfig

                snap = row.policy_snapshot if isinstance(row.policy_snapshot, dict) else {}
                api_key = snap.get("api_key")
                api_url = snap.get("api_url")
                cfg = DaytonaConfig(api_key=api_key, api_url=api_url) if (api_key or api_url) else None
                client = AsyncDaytona(cfg) if cfg is not None else AsyncDaytona()
                try:
                    sbx = await client.get(row.external_sandbox_id)
                    await sbx.delete()
                finally:
                    with suppress(Exception):
                        await client.close()

    async def close_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        sandbox_id: uuid.UUID,
        actor_user_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        reason: str = "manual_close",
    ) -> SandboxModel:
        """Close and destroy a sandbox, enforcing App/User isolation."""
        async with self._db.session(app_id=app_id) as db_session:
            row = await SandboxRepository(db_session).get_sandbox(
                app_id, sandbox_id, user_id=user_id
            )
            if row.status == SandboxStatus.CLOSED.value:
                return row

        adapter = self._untrack_adapter(sandbox_id)
        if adapter is not None:
            with suppress(Exception):
                await adapter.destroy()
        elif row.external_sandbox_id:
            await self._destroy_remote_sandbox_by_row(row)

        now = utcnow()
        async with self._db.session(app_id=app_id) as db_session:
            repo = SandboxRepository(db_session)
            srow = await repo.get_sandbox(app_id, sandbox_id, user_id=user_id)
            metered_seconds, cost_micros = await settle_sandbox_usage(
                db_session,
                sandbox_row=srow,
                closed_at=now,
                settings=self._settings,
            )
            updated = await repo.update_sandbox(
                app_id,
                sandbox_id,
                status=SandboxStatus.CLOSED.value,
                closed_at=now,
            )
            await AuditLogRepository(db_session).record_event(
                app_id=app_id,
                actor_user_id=actor_user_id or row.user_id,
                action="sandbox.close",
                resource_type="sandbox",
                resource_id=str(sandbox_id),
                details={
                    "reason": reason,
                    "backend": row.backend_type,
                    "used_byok": bool(srow.used_byok),
                    "metered_seconds": metered_seconds,
                    "cost_usd_micros": cost_micros,
                },
            )
            return updated

    async def close_conversation_sandboxes(
        self,
        *,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        reason: str = "conversation_closed",
    ) -> int:
        rows = await self.list_sandboxes(
            app_id=app_id,
            user_id=user_id,
            conversation_id=conversation_id,
            limit=50,
        )
        closed_count = 0
        for row in rows:
            if row.status in (SandboxStatus.CREATING.value, SandboxStatus.ACTIVE.value, SandboxStatus.RECOVERING.value):
                await self.close_sandbox(
                    app_id=app_id,
                    sandbox_id=row.id,
                    actor_user_id=user_id or row.user_id,
                    user_id=user_id,
                    reason=reason,
                )
                closed_count += 1
        return closed_count

    async def release_scope_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        scope: str,
        adk_session_id: Optional[str],
        env_key: str,
        reason: str = "environment_release",
    ) -> int:
        """Close active sandboxes matching `(app_id, user_id, scope, adk_session_id, env_key)`."""
        async with self._db.session(app_id=app_id) as db_session:
            rows = list(
                await SandboxRepository(db_session).list_sandboxes(
                    app_id,
                    user_id=user_id,
                    adk_session_id=adk_session_id if scope == "session" else None,
                    limit=50,
                )
            )

        closed_count = 0
        active_statuses = {
            SandboxStatus.CREATING.value,
            SandboxStatus.ACTIVE.value,
            SandboxStatus.RECOVERING.value,
        }
        for row in rows:
            if (
                row.scope == scope
                and row.env_key == env_key
                and row.status in active_statuses
            ):
                await self.close_sandbox(
                    app_id=app_id,
                    sandbox_id=row.id,
                    actor_user_id=user_id,
                    user_id=user_id,
                    reason=reason,
                )
                closed_count += 1
        return closed_count

    async def reap_expired_sandboxes(self) -> list[uuid.UUID]:
        """Reap active sandboxes whose `expires_at` has elapsed."""
        now = utcnow()
        async with self._db.session(system=True) as db_session:
            expired_rows = list(
                await SandboxRepository(db_session).list_expired_active_sandboxes(now=now)
            )

        reaped: list[uuid.UUID] = []
        for row in expired_rows:
            adapter = self._untrack_adapter(row.id)
            if adapter is not None:
                with suppress(Exception):
                    await adapter.destroy()
            elif row.external_sandbox_id:
                await self._destroy_remote_sandbox_by_row(row)

            async with self._db.session(app_id=row.app_id) as db_session:
                repo = SandboxRepository(db_session)
                srow = await repo.get_sandbox(row.app_id, row.id)
                metered_seconds, cost_micros = await settle_sandbox_usage(
                    db_session,
                    sandbox_row=srow,
                    closed_at=now,
                    settings=self._settings,
                )
                await repo.update_sandbox(
                    row.app_id,
                    row.id,
                    status=SandboxStatus.EXPIRED.value,
                    closed_at=now,
                    last_error="Reaped after TTL expiration",
                )
                await AuditLogRepository(db_session).record_event(
                    app_id=row.app_id,
                    actor_user_id=row.user_id,
                    action="sandbox.expire",
                    resource_type="sandbox",
                    resource_id=str(row.id),
                    details={
                        "backend": row.backend_type,
                        "reaped_by": "background_reaper",
                        "used_byok": bool(srow.used_byok),
                        "metered_seconds": metered_seconds,
                        "cost_usd_micros": cost_micros,
                    },
                )
            reaped.append(row.id)
        return reaped

    async def record_tool_audit(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        sandbox_id: Optional[uuid.UUID],
        action: str,
        backend_type: str,
        tool_name: str,
        status: str,
        details: dict[str, Any],
    ) -> None:
        SANDBOX_EXECUTIONS_COUNTER.labels(
            app_id=str(app_id),
            backend=backend_type,
            tool_name=tool_name,
            status=status,
        ).inc()
        sanitized = dict(details)
        if isinstance(sanitized.get("command"), str):
            sanitized["command"] = redact_command_for_audit(sanitized["command"])
        try:
            async with self._db.session(app_id=app_id) as db_session:
                await AuditLogRepository(db_session).record_event(
                    app_id=app_id,
                    actor_user_id=user_id,
                    action=action,
                    resource_type="sandbox",
                    resource_id=str(sandbox_id or "unassigned"),
                    details=sanitized,
                )
        except Exception as exc:
            logger.warning("Failed to record sandbox audit log (%s): %s", action, exc)

    def start_reaper(self) -> None:
        if self._reaper_task is None:
            self._reaper_task = asyncio.create_task(
                self._reaper_loop(), name="sandbox-ttl-reaper"
            )

    async def _reaper_loop(self) -> None:
        interval = max(5, int(self._settings.sandbox_reaper_interval_seconds))
        lock_owner = f"{self._settings.worker_id}:{uuid.uuid4().hex[:8]}"
        while True:
            await asyncio.sleep(interval)
            try:
                if not await self._redis.try_acquire_task_lock(
                    "sandbox_reaper", lock_owner, interval
                ):
                    continue
                try:
                    await self.reap_expired_sandboxes()
                finally:
                    await self._redis.release_task_lock("sandbox_reaper", lock_owner)
            except Exception as exc:
                logger.error("Error in SandboxManager reaper loop: %s", exc, exc_info=True)

    async def shutdown(self) -> None:
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._reaper_task
            self._reaper_task = None
        # Release local adapter references on worker shutdown (active remote sandboxes remain
        # reconnectable via PostgreSQL `external_sandbox_id` until TTL expiration).
        for sid in list(self._adapters.keys()):
            self._untrack_adapter(sid)
