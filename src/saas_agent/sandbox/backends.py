"""Extensible BaseEnvironment backend adapters for SaaS Sandbox Manager."""

from __future__ import annotations

from abc import ABC, abstractmethod
import inspect
import logging
import math
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Callable, Mapping, Optional

from google.adk.environment import BaseEnvironment, LocalEnvironment
from google.adk.integrations.e2b._e2b_environment import E2BEnvironment
from typing_extensions import override

from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError
from saas_agent.sandbox.policy import SandboxSecurityPolicy

logger = logging.getLogger(__name__)


class SandboxBackendAdapter(ABC):
    """Unified backend adapter wrapping an ADK `BaseEnvironment` for SaaS lifecycle control."""

    backend_type: str

    @property
    @abstractmethod
    def environment(self) -> BaseEnvironment:
        """Underlying ADK `BaseEnvironment` instance."""

    @property
    @abstractmethod
    def external_sandbox_id(self) -> Optional[str]:
        """Remote provider sandbox ID if applicable."""

    @property
    @abstractmethod
    def working_dir(self) -> Path:
        """Workspace root path inside the sandbox."""

    @abstractmethod
    async def start_or_attach(
        self, *, existing_external_id: Optional[str] = None
    ) -> tuple[Optional[str], bool]:
        """Start a new sandbox or reconnect to `existing_external_id`.

        Returns `(external_sandbox_id, recovered)` where `recovered=True` indicates
        an existing sandbox was unreachable/expired and had to be recreated.
        """

    @abstractmethod
    async def is_alive(self) -> bool:
        """Return True if the backing sandbox is currently healthy/running."""

    @abstractmethod
    async def renew_ttl(self, ttl_seconds: int) -> None:
        """Extend the remote sandbox TTL if supported by the backend."""

    @abstractmethod
    async def destroy(self) -> None:
        """Destroy the underlying sandbox/workspace resources."""


class SaasE2BEnvironment(E2BEnvironment):
    """ADK `E2BEnvironment` extension supporting reconnection, resource limits, and network policy."""

    def __init__(
        self,
        *,
        image: str = "base",
        timeout: int = 600,
        api_key: Optional[str] = None,
        env_vars: Optional[dict[str, str]] = None,
        metadata: Optional[dict[str, str]] = None,
        allow_internet_access: bool = True,
        cpu_count: Optional[int] = None,
        memory_mb: Optional[int] = None,
    ) -> None:
        super().__init__(
            image=image,
            timeout=timeout,
            api_key=api_key,
            env_vars=env_vars,
        )
        self._metadata = dict(metadata or {})
        self._allow_internet_access = allow_internet_access
        self._cpu_count = cpu_count
        self._memory_mb = memory_mb
        self.recreated_on_last_ensure = False

    @property
    def external_sandbox_id(self) -> Optional[str]:
        return getattr(self._sandbox, "sandbox_id", None) if self._sandbox is not None else None

    @override
    async def _create_sandbox(self) -> Any:
        try:
            from e2b import AsyncSandbox
        except ImportError as exc:
            raise DomainError(
                "E2BEnvironment requires the 'e2b' package (`e2b>=2.29.5,<3`)."
            ) from exc

        create_kwargs: dict[str, Any] = {
            "template": self._image,
            "timeout": self._timeout,
            "envs": self._env_vars,
            "api_key": self._api_key,
            "allow_internet_access": self._allow_internet_access,
        }
        if self._metadata:
            create_kwargs["metadata"] = self._metadata
        if self._cpu_count is not None:
            create_kwargs["cpu_count"] = int(self._cpu_count)
        if self._memory_mb is not None:
            create_kwargs["memory_mb"] = int(self._memory_mb)

        return await AsyncSandbox.create(**create_kwargs)

    async def attach_or_create(
        self, existing_sandbox_id: Optional[str] = None
    ) -> tuple[str, bool]:
        """Connect to an existing E2B sandbox if alive, otherwise create a fresh one."""
        from e2b import AsyncSandbox

        if self._sandbox is not None:
            if await self._sandbox.is_running():
                await self._sandbox.set_timeout(self._timeout)
                return str(self._sandbox.sandbox_id), False
            self._sandbox = None
            self._is_initialized = False

        recovered = False
        if existing_sandbox_id:
            try:
                sandbox = await AsyncSandbox.connect(
                    existing_sandbox_id,
                    timeout=self._timeout,
                    api_key=self._api_key,
                )
                if await sandbox.is_running():
                    await sandbox.set_timeout(self._timeout)
                    self._sandbox = sandbox
                    self._is_initialized = True
                    return str(sandbox.sandbox_id), False
            except Exception as exc:
                logger.warning(
                    "Failed to reconnect E2B sandbox '%s'; recreating fresh sandbox: %s",
                    existing_sandbox_id,
                    exc,
                )
            recovered = True

        self._sandbox = await self._create_sandbox()
        self._is_initialized = True
        return str(self._sandbox.sandbox_id), recovered

    @override
    async def _ensure_sandbox(self) -> Any:
        self.recreated_on_last_ensure = False
        if self._sandbox is None:
            raise RuntimeError("Sandbox is not started. Call initialize() first.")
        if await self._sandbox.is_running():
            await self._sandbox.set_timeout(self._timeout)
            return self._sandbox
        logger.warning(
            "E2B sandbox '%s' expired; recreating a fresh sandbox.",
            getattr(self._sandbox, "sandbox_id", "unknown"),
        )
        self._sandbox = await self._create_sandbox()
        self.recreated_on_last_ensure = True
        return self._sandbox

    async def is_alive(self) -> bool:
        if self._sandbox is None:
            return False
        try:
            return bool(await self._sandbox.is_running())
        except Exception:
            return False

    async def renew_ttl(self, ttl_seconds: int) -> None:
        self._timeout = int(ttl_seconds)
        if self._sandbox is not None:
            await self._sandbox.set_timeout(self._timeout)

    @override
    async def close(self) -> None:
        if self._sandbox is not None:
            try:
                await self._sandbox.kill()
            except Exception as exc:
                logger.debug("Ignoring E2B kill error during close: %s", exc)
            finally:
                self._sandbox = None
                self._is_initialized = False


class E2BSandboxAdapter(SandboxBackendAdapter):
    """`SandboxBackendAdapter` backed by `SaasE2BEnvironment`."""

    backend_type = "e2b"

    def __init__(
        self,
        *,
        env_spec: Mapping[str, Any],
        policy: SandboxSecurityPolicy,
        settings: Settings,
        metadata: Optional[dict[str, str]] = None,
    ) -> None:
        api_key = env_spec.get("api_key") or settings.e2b_api_key
        if not api_key:
            raise DomainError(
                "E2B sandbox requires platform e2b_api_key (/admin/platform-gateways) or spec.api_key"
            )
        image = str(env_spec.get("image") or settings.sandbox_default_image or "base")
        env_vars = dict(env_spec.get("env_vars") or {}) or None
        self._env = SaasE2BEnvironment(
            image=image,
            timeout=policy.ttl_seconds,
            api_key=str(api_key),
            env_vars=env_vars,
            metadata=metadata,
            allow_internet_access=policy.allow_network,
            cpu_count=policy.cpu_count,
            memory_mb=policy.memory_mb,
        )

    @property
    @override
    def environment(self) -> BaseEnvironment:
        return self._env

    @property
    @override
    def external_sandbox_id(self) -> Optional[str]:
        return self._env.external_sandbox_id

    @property
    @override
    def working_dir(self) -> Path:
        return self._env.working_dir

    @override
    async def start_or_attach(
        self, *, existing_external_id: Optional[str] = None
    ) -> tuple[Optional[str], bool]:
        sandbox_id, recovered = await self._env.attach_or_create(existing_external_id)
        return sandbox_id, recovered

    @override
    async def is_alive(self) -> bool:
        return await self._env.is_alive()

    @override
    async def renew_ttl(self, ttl_seconds: int) -> None:
        await self._env.renew_ttl(ttl_seconds)

    @override
    async def destroy(self) -> None:
        await self._env.close()


class SaasLocalEnvironment(LocalEnvironment):
    """Gated `LocalEnvironment` scoped to an isolated per-tenant/user/session workspace dir."""

    def __init__(
        self,
        *,
        working_dir: Path,
        env_vars: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(working_dir=working_dir, env_vars=env_vars)

    async def destroy_workspace(self) -> None:
        wd = self.working_dir
        await self.close()
        if wd and wd.exists():
            shutil.rmtree(wd, ignore_errors=True)


def resolve_local_workspace_dir(
    *,
    app_id: str,
    user_id: str,
    scope_id: str,
    env_key: str,
    env_spec: Mapping[str, Any],
    settings: Settings,
) -> Path:
    root_base = (
        Path(settings.sandbox_local_root).resolve()
        if settings.sandbox_local_root
        else Path(tempfile.gettempdir()) / "saas_agent_sandboxes"
    )
    raw_dir = env_spec.get("working_dir")
    if raw_dir:
        target = Path(str(raw_dir)).resolve()
        if not target.is_relative_to(root_base):
            raise PermissionDeniedError(
                f"Environment working_dir '{raw_dir}' escapes configured sandbox_local_root"
            )
        return target
    safe_scope = "".join(c if c.isalnum() or c in "-_" else "_" for c in scope_id)
    safe_key = "".join(c if c.isalnum() or c in "-_" else "_" for c in env_key)
    return (root_base / app_id / user_id / safe_scope / safe_key).resolve()


class LocalSandboxAdapter(SandboxBackendAdapter):
    """`SandboxBackendAdapter` backed by gated `SaasLocalEnvironment`."""

    backend_type = "local"

    def __init__(
        self,
        *,
        app_id: str,
        user_id: str,
        scope_id: str,
        env_key: str,
        env_spec: Mapping[str, Any],
        settings: Settings,
    ) -> None:
        if not settings.allow_local_environment:
            raise PermissionDeniedError(
                "LocalEnvironment is disabled for multi-app safety "
                "(set SAAS_AGENT_ALLOW_LOCAL_ENVIRONMENT=true to allow)."
            )
        target = resolve_local_workspace_dir(
            app_id=app_id,
            user_id=user_id,
            scope_id=scope_id,
            env_key=env_key,
            env_spec=env_spec,
            settings=settings,
        )

        self._external_id = f"local:{app_id}:{user_id}:{scope_id}:{env_key}"
        self._env = SaasLocalEnvironment(
            working_dir=target,
            env_vars=dict(env_spec.get("env_vars") or {}) or None,
        )

    @property
    @override
    def environment(self) -> BaseEnvironment:
        return self._env

    @property
    @override
    def external_sandbox_id(self) -> Optional[str]:
        return self._external_id

    @property
    @override
    def working_dir(self) -> Path:
        wd = self._env.working_dir
        assert wd is not None
        return wd

    @override
    async def start_or_attach(
        self, *, existing_external_id: Optional[str] = None
    ) -> tuple[Optional[str], bool]:
        wd = self.working_dir
        existed = wd.exists()
        await self._env.initialize()
        recovered = bool(existing_external_id and not existed)
        return self._external_id, recovered

    @override
    async def is_alive(self) -> bool:
        wd = self._env.working_dir
        return bool(self._env.is_initialized and wd is not None and wd.exists())

    @override
    async def renew_ttl(self, ttl_seconds: int) -> None:
        del ttl_seconds
        return None

    @override
    async def destroy(self) -> None:
        await self._env.destroy_workspace()


class GenericBaseEnvironmentAdapter(SandboxBackendAdapter):
    """Extensible wrapper for additional ADK `BaseEnvironment` backends (Daytona, AgentEngine, OpenSandbox)."""

    def __init__(
        self,
        *,
        backend_type: str,
        environment: BaseEnvironment,
        external_id_prefix: Optional[str] = None,
    ) -> None:
        self.backend_type = backend_type
        self._env = environment
        self._external_id_prefix = external_id_prefix

    @property
    @override
    def environment(self) -> BaseEnvironment:
        return self._env

    @property
    @override
    def external_sandbox_id(self) -> Optional[str]:
        return (
            getattr(self._env, "sandbox_name", None)
            or getattr(self._env, "sandbox_id", None)
            or getattr(getattr(self._env, "_sandbox", None), "id", None)
            or self._external_id_prefix
        )

    @property
    @override
    def working_dir(self) -> Path:
        fallback = Path("/workspaces") if self.backend_type == "daytona" else Path("/workspace")
        return self._env.working_dir or fallback

    @override
    async def start_or_attach(
        self, *, existing_external_id: Optional[str] = None
    ) -> tuple[Optional[str], bool]:
        del existing_external_id
        await self._env.initialize()
        return self.external_sandbox_id, False

    @override
    async def is_alive(self) -> bool:
        return bool(self._env.is_initialized)

    @override
    async def renew_ttl(self, ttl_seconds: int) -> None:
        del ttl_seconds
        return None

    @override
    async def destroy(self) -> None:
        await self._env.close()


BackendFactory = Callable[..., SandboxBackendAdapter]
SANDBOX_BACKEND_REGISTRY: dict[str, BackendFactory] = {}


def register_sandbox_backend(backend_type: str, factory: BackendFactory) -> None:
    """Register a `SandboxBackendAdapter` factory for `BaseEnvironment` extensibility."""
    key = backend_type.strip().lower()
    if not key:
        raise ValueError("backend_type must not be empty")
    SANDBOX_BACKEND_REGISTRY[key] = factory


def _build_e2b_adapter(
    *,
    app_id: str,
    user_id: str,
    scope_id: str,
    env_key: str,
    env_spec: Mapping[str, Any],
    policy: SandboxSecurityPolicy,
    settings: Settings,
    **_extra: Any,
) -> SandboxBackendAdapter:
    metadata = {
        "saas_app_id": app_id,
        "saas_user_id": user_id,
        "saas_scope_id": scope_id,
        "saas_env_key": env_key,
    }
    return E2BSandboxAdapter(
        env_spec=env_spec,
        policy=policy,
        settings=settings,
        metadata=metadata,
    )


def _build_local_adapter(
    *,
    app_id: str,
    user_id: str,
    scope_id: str,
    env_key: str,
    env_spec: Mapping[str, Any],
    settings: Settings,
    **_extra: Any,
) -> SandboxBackendAdapter:
    return LocalSandboxAdapter(
        app_id=app_id,
        user_id=user_id,
        scope_id=scope_id,
        env_key=env_key,
        env_spec=env_spec,
        settings=settings,
    )


def _build_daytona_adapter(
    *,
    env_spec: Mapping[str, Any],
    policy: SandboxSecurityPolicy,
    **_extra: Any,
) -> SandboxBackendAdapter:
    try:
        from google.adk.integrations.daytona._daytona_environment import DaytonaEnvironment
    except ImportError as exc:
        raise DomainError("DaytonaEnvironment requires optional dependency 'daytona'.") from exc
    api_url = env_spec.get("api_url")
    if isinstance(api_url, str) and api_url.strip():
        from saas_agent.agent_runtime.mcp_skills import (
            resolve_effective_allow_private,
            validate_remote_url,
        )

        cfg = _extra.get("settings") or get_settings()
        server_allow_private = bool(
            getattr(cfg, "allow_private_mcp_urls", False)
            or not getattr(cfg, "is_production", False)
        )
        api_url = validate_remote_url(
            api_url,
            allow_private=resolve_effective_allow_private(
                env_spec,
                server_allow_private=server_allow_private,
                default_when_allowed=False,
            ),
        )
    env = DaytonaEnvironment(
        image=env_spec.get("image"),
        timeout=policy.ttl_seconds,
        api_key=env_spec.get("api_key"),
        api_url=api_url,
        env_vars=dict(env_spec.get("env_vars") or {}) or None,
    )
    return GenericBaseEnvironmentAdapter(backend_type="daytona", environment=env)


def _build_opensandbox_adapter(
    *,
    env_spec: Mapping[str, Any],
    policy: SandboxSecurityPolicy,
    **_extra: Any,
) -> SandboxBackendAdapter:
    try:
        from google.adk.integrations.opensandbox._opensandbox_environment import (
            OpenSandboxEnvironment,
        )
    except ImportError as exc:
        raise DomainError(
            "OpenSandboxEnvironment requires optional dependency 'opensandbox'."
        ) from exc
    if env_spec.get("sandbox_id"):
        env = OpenSandboxEnvironment(sandbox_id=str(env_spec["sandbox_id"]))
    else:
        env = OpenSandboxEnvironment(
            image=env_spec.get("image"),
            snapshot_id=env_spec.get("snapshot_id"),
            timeout=max(60, policy.ttl_seconds),
            env_vars=dict(env_spec.get("env_vars") or {}) or None,
        )
    return GenericBaseEnvironmentAdapter(backend_type="opensandbox", environment=env)


def build_agent_engine_environment_kwargs(
    env_spec: Mapping[str, Any],
    *,
    ttl_seconds: Optional[int],
    init_cls: Any,
) -> dict[str, Any]:
    """Build validated kwargs for ADK `AgentEngineEnvironment`, including opt-in `idle_pause_seconds`."""
    kwargs: dict[str, Any] = {
        "project_id": env_spec.get("project_id"),
        "location": str(env_spec.get("location") or "us-central1"),
        "agent_engine_name": env_spec.get("agent_engine_name"),
        "sandbox_name": env_spec.get("sandbox_name"),
        "sandbox_template_name": env_spec.get("sandbox_template_name"),
        "sandbox_ttl_seconds": (
            int(env_spec["sandbox_ttl_seconds"])
            if env_spec.get("sandbox_ttl_seconds") is not None
            else ttl_seconds
        ),
    }
    raw_idle = env_spec.get("idle_pause_seconds")
    if raw_idle is not None:
        if isinstance(raw_idle, bool) or not isinstance(raw_idle, (int, float)):
            raise DomainError(
                "AgentEngineEnvironment 'idle_pause_seconds' must be a non-negative finite number."
            )
        idle_val = float(raw_idle)
        if not math.isfinite(idle_val) or idle_val < 0:
            raise DomainError(
                "AgentEngineEnvironment 'idle_pause_seconds' must be a non-negative finite number."
            )
        init_params = inspect.signature(init_cls.__init__).parameters
        if "idle_pause_seconds" not in init_params:
            raise DomainError(
                "AgentEngineEnvironment.idle_pause_seconds requires a newer google-adk version."
            )
        kwargs["idle_pause_seconds"] = idle_val
    return kwargs


def _build_agent_engine_adapter(
    *,
    env_spec: Mapping[str, Any],
    policy: SandboxSecurityPolicy,
    **_extra: Any,
) -> SandboxBackendAdapter:
    try:
        from google.adk.integrations.vmaas._agent_engine_environment import (
            AgentEngineEnvironment,
        )
    except ImportError as exc:
        raise DomainError(
            "AgentEngineEnvironment requires Google Cloud Agent Platform SDK dependencies."
        ) from exc
    env = AgentEngineEnvironment(
        **build_agent_engine_environment_kwargs(
            env_spec,
            ttl_seconds=policy.ttl_seconds,
            init_cls=AgentEngineEnvironment,
        )
    )
    return GenericBaseEnvironmentAdapter(backend_type="agent_engine", environment=env)


register_sandbox_backend("e2b", _build_e2b_adapter)
register_sandbox_backend("local", _build_local_adapter)
register_sandbox_backend("daytona", _build_daytona_adapter)
register_sandbox_backend("opensandbox", _build_opensandbox_adapter)
register_sandbox_backend("agent_engine", _build_agent_engine_adapter)
register_sandbox_backend("vmaas", _build_agent_engine_adapter)


def create_sandbox_backend(
    backend_type: str,
    *,
    app_id: str,
    user_id: str,
    scope_id: str,
    env_key: str,
    env_spec: Mapping[str, Any],
    policy: SandboxSecurityPolicy,
    settings: Optional[Settings] = None,
) -> SandboxBackendAdapter:
    """Instantiate a `SandboxBackendAdapter` for the requested `BaseEnvironment` backend."""
    cfg = settings or get_settings()
    key = backend_type.strip().lower()
    factory = SANDBOX_BACKEND_REGISTRY.get(key)
    if factory is None:
        raise DomainError(f"Unsupported sandbox backend type: '{backend_type}'")
    return factory(
        app_id=app_id,
        user_id=user_id,
        scope_id=scope_id,
        env_key=env_key,
        env_spec=env_spec,
        policy=policy,
        settings=cfg,
    )
