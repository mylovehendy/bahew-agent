"""ADK BaseEnvironment bridge integrating SandboxManager, security policy, audit, and AG-UI events."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import replace as dataclass_replace
import logging
import os
from pathlib import Path
import re
import shlex
import time
from typing import Any, Mapping, Optional, TYPE_CHECKING
import uuid

from ag_ui.core import CustomEvent, EventType
from google.adk.environment import BaseEnvironment, EnvironmentScope, ExecutionResult
from typing_extensions import override

from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.sandbox.backends import (
    SaasE2BEnvironment,
    SandboxBackendAdapter,
    resolve_local_workspace_dir,
)
from saas_agent.sandbox.manager import (
    SandboxManager,
    SandboxRuntimeBinding,
    get_current_sandbox_runtime,
)
from saas_agent.sandbox.policy import (
    SANDBOX_OVERFLOW_SUBDIR,
    SandboxSecurityPolicy,
    format_overflow_output,
    make_output_preview,
    redact_command_for_audit,
    redact_secret_values,
    resolve_sandbox_policy,
)

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

if TYPE_CHECKING:
    from google.adk.agents.context import Context

logger = logging.getLogger(__name__)


class SaasManagedEnvironment(BaseEnvironment):
    """ADK `BaseEnvironment` delegating lifecycle, isolation, policy, and telemetry to `SandboxManager`.

    - Declares `EnvironmentScope.SESSION` (or `EnvironmentScope.USER`) so ADK serializes
      concurrent tool calls per session/user while running separate sessions/tenants concurrently.
    - `close()` is a local handle release only (`Runner.close()` runs at the end of every turn),
      keeping the sandbox alive across multi-turn conversations until TTL expiration or explicit close.
    """

    def __init__(
        self,
        *,
        env_spec: Mapping[str, Any],
        sandbox_manager: Optional[SandboxManager] = None,
        runtime_binding: Optional[SandboxRuntimeBinding] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self._env_spec = dict(env_spec or {})
        self._explicit_manager = sandbox_manager
        self._explicit_binding = runtime_binding
        self._settings = settings or get_settings()
        self._scope = (
            EnvironmentScope.USER
            if str(self._env_spec.get("scope") or "session").strip().lower() == "user"
            else EnvironmentScope.SESSION
        )
        self._fallback_policy = resolve_sandbox_policy(self._env_spec, settings=self._settings)
        # Cached per-scope bindings for the lifetime of this toolset instance
        self._session_sandboxes: dict[
            tuple[str, str, str],
            tuple[uuid.UUID, SandboxBackendAdapter, SandboxSecurityPolicy],
        ] = {}
        self._announced_runs: set[tuple[str, str]] = set()

    @property
    @override
    def scope(self) -> EnvironmentScope:
        return self._scope

    @property
    @override
    def working_dir(self) -> Path:
        if self._session_sandboxes:
            _, adapter, _ = next(iter(self._session_sandboxes.values()))
            return adapter.working_dir
        backend = str(
            self._env_spec.get("type") or self._settings.sandbox_default_backend or "e2b"
        ).strip().lower()
        if backend == "e2b":
            return Path("/home/user")
        if backend == "local":
            binding = self._explicit_binding or get_current_sandbox_runtime()
            if binding is not None and self._settings.allow_local_environment:
                scope_id = (
                    binding.adk_session_id
                    if self._scope == EnvironmentScope.SESSION
                    else str(binding.user_id)
                )
                env_key = str(self._env_spec.get("env_key") or self._env_spec.get("name") or "default").strip()[:64] or "default"
                return resolve_local_workspace_dir(
                    app_id=str(binding.app_id),
                    user_id=str(binding.user_id),
                    scope_id=scope_id,
                    env_key=env_key,
                    env_spec=self._env_spec,
                    settings=self._settings,
                )
            return Path(".")
        return Path("/workspace")

    def _resolve_runtime(
        self, ctx: Optional[Context]
    ) -> tuple[SandboxManager, SandboxRuntimeBinding, tuple[str, str, str]]:
        binding = self._explicit_binding or get_current_sandbox_runtime()
        manager = self._explicit_manager or (binding.sandbox_manager if binding else None)
        if binding is None or manager is None:
            raise RuntimeError(
                "SaasManagedEnvironment requires an active SandboxManager runtime binding."
            )

        ctx_session = getattr(ctx, "session", None) if ctx is not None else None
        if ctx_session is not None:
            sess_id = str(getattr(ctx_session, "id", "") or "")
            if sess_id and sess_id != binding.adk_session_id:
                raise PermissionDeniedError(
                    f"Cross-session sandbox access denied: '{sess_id}' != '{binding.adk_session_id}'"
                )
            sess_user = str(getattr(ctx_session, "user_id", "") or "")
            if sess_user and binding.user_id.hex not in sess_user and sess_user != str(binding.user_id):
                raise PermissionDeniedError(
                    f"Cross-user sandbox access denied for '{sess_user}'"
                )
            sess_app = str(getattr(ctx_session, "app_name", "") or "")
            if sess_app and binding.app_id.hex not in sess_app and sess_app != str(binding.app_id):
                raise PermissionDeniedError(
                    f"Cross-app sandbox access denied for '{sess_app}'"
                )

        scope_key = (
            str(binding.app_id),
            str(binding.user_id),
            binding.adk_session_id if self._scope == EnvironmentScope.SESSION else str(binding.user_id),
        )
        return manager, binding, scope_key

    async def _emit_agui_custom(
        self,
        binding: SandboxRuntimeBinding,
        *,
        name: str,
        value: dict[str, Any],
    ) -> None:
        evt = CustomEvent(
            type=EventType.CUSTOM,
            name=name,
            value=value,
        )
        if binding.emit_agui_event is not None:
            res = binding.emit_agui_event(evt)
            if hasattr(res, "__await__"):
                await res
        else:
            binding.pending_events.append(evt)

    async def _ensure_bound(
        self, ctx: Optional[Context]
    ) -> tuple[
        SandboxManager,
        SandboxRuntimeBinding,
        uuid.UUID,
        SandboxBackendAdapter,
        SandboxSecurityPolicy,
    ]:
        manager, binding, scope_key = self._resolve_runtime(ctx)
        cached = self._session_sandboxes.get(scope_key)
        if cached is not None:
            sbx_id, adapter, policy = cached
            if await adapter.is_alive():
                return manager, binding, sbx_id, adapter, policy

        model, adapter, policy, action, recovered = await manager.get_or_create_sandbox(
            app_id=binding.app_id,
            user_id=binding.user_id,
            adk_session_id=binding.adk_session_id,
            env_spec=self._env_spec,
            conversation_id=binding.conversation_id,
            agent_id=binding.agent_id,
        )
        self._session_sandboxes[scope_key] = (model.id, adapter, policy)

        run_marker = (str(binding.run_id or "direct"), str(model.id))
        if action != "reused" or run_marker not in self._announced_runs:
            self._announced_runs.add(run_marker)
            await self._emit_agui_custom(
                binding,
                name="adk_sandbox_lifecycle",
                value={
                    "sandbox_id": str(model.id),
                    "external_sandbox_id": model.external_sandbox_id,
                    "backend": model.backend_type,
                    "scope": model.scope,
                    "action": action,
                    "recovered": recovered,
                    "recovery_count": model.recovery_count,
                    "working_dir": model.working_dir,
                    "expires_at": model.expires_at.isoformat(),
                },
            )
        return manager, binding, model.id, adapter, policy

    @override
    async def initialize(self, *, ctx: Context | None = None) -> None:
        await self._ensure_bound(ctx)
        self._is_initialized = True

    @override
    async def close(self) -> None:
        # Deliberately keep remote/persistent session sandboxes alive across Runner.close()
        # so multi-turn conversations reuse the same workspace until TTL or explicit close.
        self._is_initialized = False

    async def release(self, ctx: Context) -> None:
        """Explicitly destroy the persistent sandbox bound to `ctx` (ADK `BaseEnvironment.release`)."""
        manager, binding, scope_key = self._resolve_runtime(ctx)
        cached = self._session_sandboxes.pop(scope_key, None)
        env_key = (
            str(self._env_spec.get("env_key") or self._env_spec.get("name") or "default").strip()[:64]
            or "default"
        )
        if cached is not None:
            sbx_id, _, _ = cached
            closed_model = await manager.close_sandbox(
                app_id=binding.app_id,
                sandbox_id=sbx_id,
                actor_user_id=binding.user_id,
                user_id=binding.user_id,
                reason="environment_release",
            )
            await self._emit_agui_custom(
                binding,
                name="adk_sandbox_lifecycle",
                value={
                    "sandbox_id": str(closed_model.id),
                    "external_sandbox_id": closed_model.external_sandbox_id,
                    "backend": closed_model.backend_type,
                    "scope": closed_model.scope,
                    "action": "released",
                    "recovered": False,
                    "recovery_count": closed_model.recovery_count,
                    "working_dir": closed_model.working_dir,
                    "expires_at": closed_model.expires_at.isoformat(),
                },
            )
        else:
            released_count = await manager.release_scope_sandbox(
                app_id=binding.app_id,
                user_id=binding.user_id,
                scope=self._scope.value,
                adk_session_id=binding.adk_session_id,
                env_key=env_key,
                reason="environment_release",
            )
            if released_count > 0:
                await self._emit_agui_custom(
                    binding,
                    name="adk_sandbox_lifecycle",
                    value={
                        "backend": str(
                            self._env_spec.get("type")
                            or self._settings.sandbox_default_backend
                            or "e2b"
                        ),
                        "scope": self._scope.value,
                        "env_key": env_key,
                        "action": "released",
                        "recovered": False,
                        "released_count": released_count,
                    },
                )

        if not self._session_sandboxes:
            self._is_initialized = False

    async def _format_stream_with_overflow(
        self,
        text: str,
        *,
        stream: str,
        max_chars: int,
        adapter: SandboxBackendAdapter,
        policy: SandboxSecurityPolicy,
        ctx: Optional[Context],
    ) -> tuple[str, bool, Optional[str]]:
        if not text:
            return "", False, None
        _, needs_truncate = make_output_preview(text, max_chars=max_chars)
        if not needs_truncate:
            return text, False, None

        overflow_path: Optional[str] = None
        if len(text.encode("utf-8")) <= policy.max_file_bytes:
            rel_path = f"{SANDBOX_OVERFLOW_SUBDIR}/{stream}-{uuid.uuid4().hex[:12]}.txt"
            try:
                checked_path = policy.validate_file_path(
                    rel_path, working_dir=adapter.working_dir
                )
                target_arg: Any = (
                    checked_path if adapter.backend_type == "e2b" else Path(checked_path)
                )
                await adapter.environment.write_file(target_arg, text, ctx=ctx)
                overflow_path = rel_path
            except Exception as exc:
                logger.warning(
                    "Failed spilling oversized sandbox %s output to '%s'; degrading to preview: %s",
                    stream,
                    rel_path,
                    exc,
                )

        formatted, truncated = format_overflow_output(
            text,
            max_chars=max_chars,
            overflow_path=overflow_path,
        )
        return formatted, truncated, overflow_path

    @override
    async def execute(
        self,
        command: str,
        *,
        timeout: float | None = None,
        ctx: Context | None = None,
    ) -> ExecutionResult:
        manager, binding, sbx_id, adapter, policy = await self._ensure_bound(ctx)
        started = time.monotonic()
        safe_cmd = redact_command_for_audit(command)

        is_headless = bool(getattr(binding, "headless", False))
        headless_block_ask = bool(getattr(binding, "headless_block_ask", True))
        allowed_secret_keys = getattr(binding, "allowed_secret_keys", None)
        effective_policy = (
            dataclass_replace(policy, block_ask_verdicts=True)
            if is_headless and headless_block_ask and not policy.block_ask_verdicts
            else policy
        )
        try:
            effective_policy.validate_command(command)
        except PermissionDeniedError as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            await manager.record_tool_audit(
                app_id=binding.app_id,
                user_id=binding.user_id,
                sandbox_id=sbx_id,
                action="sandbox.policy_denied",
                backend_type=adapter.backend_type,
                tool_name="Execute",
                status="denied",
                details={
                    "command": safe_cmd,
                    "reason": exc.message,
                    "adk_session_id": binding.adk_session_id,
                    "run_id": str(binding.run_id) if binding.run_id else None,
                },
            )
            await self._emit_agui_custom(
                binding,
                name="adk_sandbox_execution",
                value={
                    "sandbox_id": str(sbx_id),
                    "backend": adapter.backend_type,
                    "tool_name": "Execute",
                    "command": safe_cmd,
                    "stdout": "",
                    "stderr": exc.message,
                    "exit_code": -1,
                    "timed_out": False,
                    "status": "policy_denied",
                    "policy_denied": True,
                    "duration_ms": duration_ms,
                    "error": exc.message,
                },
            )
            raise

        effective_timeout = effective_policy.resolve_command_timeout(timeout)
        exec_command = command
        injected_secrets: list[str] = []
        secret_map = self._env_spec.get("secret_env_credentials")
        if isinstance(secret_map, Mapping) and secret_map:
            inv_ctx = getattr(ctx, "_invocation_context", None) if ctx is not None else None
            cred_svc = getattr(inv_ctx, "credential_service", None)
            exports: list[str] = []
            for env_name_raw, cred_key_raw in secret_map.items():
                env_name = str(env_name_raw).strip()
                if not _ENV_VAR_NAME_RE.match(env_name):
                    raise PermissionDeniedError(
                        f"Invalid sandbox secret environment variable name: '{env_name}'"
                    )
                cred_key = str(cred_key_raw or "").strip()
                if not cred_key:
                    continue
                if (
                    allowed_secret_keys is not None
                    and cred_key not in allowed_secret_keys
                ):
                    raise PermissionDeniedError(
                        f"Secret credential '{cred_key}' is not permitted in headless routine scope"
                    )
                if cred_svc is None:
                    continue
                from saas_agent.agent_runtime.oauth_negotiation import (
                    build_lookup_auth_config,
                    resolve_bearer_token_from_credential_service,
                )

                token = await resolve_bearer_token_from_credential_service(
                    cred_svc,
                    build_lookup_auth_config(cred_key),
                    ctx,
                )
                if token:
                    injected_secrets.append(token)
                    exports.append(f"export {env_name}={shlex.quote(token)}")
            if exports:
                exec_command = "; ".join(exports) + "; " + command
        try:
            res = await adapter.environment.execute(
                exec_command, timeout=effective_timeout, ctx=ctx
            )
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            safe_err = redact_secret_values(str(exc), injected_secrets)
            await manager.record_tool_audit(
                app_id=binding.app_id,
                user_id=binding.user_id,
                sandbox_id=sbx_id,
                action="sandbox.execute",
                backend_type=adapter.backend_type,
                tool_name="Execute",
                status="error",
                details={
                    "command": safe_cmd,
                    "error": safe_err,
                    "duration_ms": duration_ms,
                    "adk_session_id": binding.adk_session_id,
                    "run_id": str(binding.run_id) if binding.run_id else None,
                },
            )
            await self._emit_agui_custom(
                binding,
                name="adk_sandbox_execution",
                value={
                    "sandbox_id": str(sbx_id),
                    "backend": adapter.backend_type,
                    "tool_name": "Execute",
                    "command": safe_cmd,
                    "stdout": "",
                    "stderr": safe_err,
                    "exit_code": -1,
                    "timed_out": False,
                    "status": "error",
                    "duration_ms": duration_ms,
                    "error": safe_err,
                },
            )
            raise

        # Sync mid-flight recovery if E2BEnvironment transparently recreated an expired sandbox
        if isinstance(adapter.environment, SaasE2BEnvironment) and adapter.environment.recreated_on_last_ensure:
            updated = await manager.sync_recovered_sandbox(
                app_id=binding.app_id,
                user_id=binding.user_id,
                sandbox_id=sbx_id,
                new_external_id=adapter.external_sandbox_id,
                ttl_seconds=policy.ttl_seconds,
            )
            await self._emit_agui_custom(
                binding,
                name="adk_sandbox_lifecycle",
                value={
                    "sandbox_id": str(updated.id),
                    "external_sandbox_id": updated.external_sandbox_id,
                    "backend": updated.backend_type,
                    "scope": updated.scope,
                    "action": "recovered",
                    "recovered": True,
                    "recovery_count": updated.recovery_count,
                    "working_dir": updated.working_dir,
                    "expires_at": updated.expires_at.isoformat(),
                },
            )
        else:
            await manager.touch_sandbox(
                app_id=binding.app_id,
                sandbox_id=sbx_id,
                ttl_seconds=policy.ttl_seconds,
            )

        duration_ms = int((time.monotonic() - started) * 1000)
        status_str = "timed_out" if res.timed_out else ("ok" if res.exit_code == 0 else "error")
        max_chars = policy.max_output_chars
        stdout_raw = redact_secret_values(res.stdout or "", injected_secrets)
        stderr_raw = redact_secret_values(res.stderr or "", injected_secrets)
        stdout_out, stdout_truncated, stdout_overflow_path = (
            await self._format_stream_with_overflow(
                stdout_raw,
                stream="stdout",
                max_chars=max_chars,
                adapter=adapter,
                policy=policy,
                ctx=ctx,
            )
        )
        stderr_out, stderr_truncated, stderr_overflow_path = (
            await self._format_stream_with_overflow(
                stderr_raw,
                stream="stderr",
                max_chars=max_chars,
                adapter=adapter,
                policy=policy,
                ctx=ctx,
            )
        )
        truncated = bool(stdout_truncated or stderr_truncated)

        await manager.record_tool_audit(
            app_id=binding.app_id,
            user_id=binding.user_id,
            sandbox_id=sbx_id,
            action="sandbox.execute",
            backend_type=adapter.backend_type,
            tool_name="Execute",
            status=status_str,
            details={
                "command": safe_cmd,
                "exit_code": res.exit_code,
                "timed_out": res.timed_out,
                "duration_ms": duration_ms,
                "adk_session_id": binding.adk_session_id,
                "run_id": str(binding.run_id) if binding.run_id else None,
            },
        )
        event_value: dict[str, Any] = {
            "sandbox_id": str(sbx_id),
            "backend": adapter.backend_type,
            "tool_name": "Execute",
            "command": safe_cmd,
            "stdout": stdout_out,
            "stderr": stderr_out,
            "exit_code": res.exit_code,
            "timed_out": res.timed_out,
            "status": status_str,
            "truncated": truncated,
            "duration_ms": duration_ms,
        }
        if stdout_overflow_path is not None:
            event_value["stdout_overflow_path"] = stdout_overflow_path
        if stderr_overflow_path is not None:
            event_value["stderr_overflow_path"] = stderr_overflow_path
        await self._emit_agui_custom(
            binding,
            name="adk_sandbox_execution",
            value=event_value,
        )
        return ExecutionResult(
            exit_code=res.exit_code,
            stdout=stdout_out,
            stderr=stderr_out,
            timed_out=res.timed_out,
        )

    @override
    async def read_file(
        self,
        path: str | os.PathLike[str],
        *,
        ctx: Context | None = None,
    ) -> bytes:
        manager, binding, sbx_id, adapter, policy = await self._ensure_bound(ctx)
        checked_path = policy.validate_file_path(path, working_dir=adapter.working_dir)
        target_arg: Any = checked_path if adapter.backend_type == "e2b" else Path(checked_path)
        data = await adapter.environment.read_file(target_arg, ctx=ctx)
        if len(data) > policy.max_file_bytes:
            from saas_agent.sandbox.policy import SandboxPolicyViolationError

            raise SandboxPolicyViolationError(
                f"File '{path}' exceeds max_file_bytes ({len(data)} > {policy.max_file_bytes})"
            )
        await manager.touch_sandbox(
            app_id=binding.app_id, sandbox_id=sbx_id, ttl_seconds=policy.ttl_seconds
        )
        await manager.record_tool_audit(
            app_id=binding.app_id,
            user_id=binding.user_id,
            sandbox_id=sbx_id,
            action="sandbox.file_read",
            backend_type=adapter.backend_type,
            tool_name="ReadFile",
            status="ok",
            details={"path": checked_path, "bytes": len(data)},
        )
        return data

    @override
    async def read_file_stream(
        self,
        path: str | os.PathLike[str],
        *,
        ctx: Context | None = None,
    ) -> AsyncGenerator[bytes, None]:
        manager, binding, sbx_id, adapter, policy = await self._ensure_bound(ctx)
        checked_path = policy.validate_file_path(path, working_dir=adapter.working_dir)
        target_arg: Any = checked_path if adapter.backend_type == "e2b" else Path(checked_path)
        total = 0
        async for chunk in adapter.environment.read_file_stream(target_arg, ctx=ctx):
            total += len(chunk)
            if total > policy.max_file_bytes:
                from saas_agent.sandbox.policy import SandboxPolicyViolationError

                raise SandboxPolicyViolationError(
                    f"File '{path}' exceeds max_file_bytes ({total} > {policy.max_file_bytes})"
                )
            yield chunk
        await manager.touch_sandbox(
            app_id=binding.app_id, sandbox_id=sbx_id, ttl_seconds=policy.ttl_seconds
        )
        await manager.record_tool_audit(
            app_id=binding.app_id,
            user_id=binding.user_id,
            sandbox_id=sbx_id,
            action="sandbox.file_read",
            backend_type=adapter.backend_type,
            tool_name="ReadFile",
            status="ok",
            details={"path": checked_path, "bytes": total},
        )

    @override
    async def write_file(
        self,
        path: str | os.PathLike[str],
        content: str | bytes,
        *,
        ctx: Context | None = None,
    ) -> None:
        manager, binding, sbx_id, adapter, policy = await self._ensure_bound(ctx)
        checked_path = policy.validate_file_path(path, working_dir=adapter.working_dir)
        size = len(content.encode("utf-8")) if isinstance(content, str) else len(content)
        if size > policy.max_file_bytes:
            from saas_agent.sandbox.policy import SandboxPolicyViolationError

            raise SandboxPolicyViolationError(
                f"Write to '{path}' exceeds max_file_bytes ({size} > {policy.max_file_bytes})"
            )
        target_arg: Any = checked_path if adapter.backend_type == "e2b" else Path(checked_path)
        await adapter.environment.write_file(target_arg, content, ctx=ctx)
        await manager.touch_sandbox(
            app_id=binding.app_id, sandbox_id=sbx_id, ttl_seconds=policy.ttl_seconds
        )
        await manager.record_tool_audit(
            app_id=binding.app_id,
            user_id=binding.user_id,
            sandbox_id=sbx_id,
            action="sandbox.file_write",
            backend_type=adapter.backend_type,
            tool_name="WriteFile",
            status="ok",
            details={"path": checked_path, "bytes": size},
        )
