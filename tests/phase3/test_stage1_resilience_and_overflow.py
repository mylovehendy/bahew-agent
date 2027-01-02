"""Stage 1 verification: PostgreSQL connection resilience & sandbox output overflow."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import uuid

import asyncpg
from google.adk.environment import ExecutionResult
from google.adk.models.llm_request import LlmRequest
from google.genai import types
import pytest
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError as SATimeoutError

from saas_agent.agent_runtime.guardrails import (
    PRUNE_MARKER,
    ToolOutputPruningPlugin,
    _extract_overflow_paths,
)
from saas_agent.agent_runtime.session_adapter import (
    AppBoundA2aSessionService,
    GuardedSessionServiceProxy,
    format_adk_app_name,
    format_adk_user_id,
)
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.infra.database import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_POOL_RECYCLE_SECONDS,
    DEFAULT_POOL_TIMEOUT_SECONDS,
    is_postgres_url,
    is_transient_disconnect,
    resilient_engine_kwargs,
    retry_on_disconnect,
)
from saas_agent.sandbox.environment import SaasManagedEnvironment
from saas_agent.sandbox.manager import SandboxRuntimeBinding
from saas_agent.sandbox.policy import (
    SANDBOX_OVERFLOW_SUBDIR,
    SandboxSecurityPolicy,
    format_overflow_output,
    make_output_preview,
)


def test_resilient_engine_kwargs_postgres_vs_non_postgres() -> None:
    pg_url = "postgresql+asyncpg://user:pass@127.0.0.1:5432/db"
    assert is_postgres_url(pg_url) is True
    assert is_postgres_url("postgres://user:pass@127.0.0.1:5432/db") is True
    assert is_postgres_url("sqlite:///tmp/test.db") is False
    assert is_postgres_url(None) is False

    pg_kwargs = resilient_engine_kwargs(pg_url, pool_size=8, max_overflow=4)
    assert pg_kwargs["pool_pre_ping"] is True
    assert pg_kwargs["pool_recycle"] == DEFAULT_POOL_RECYCLE_SECONDS
    assert pg_kwargs["pool_size"] == 8
    assert pg_kwargs["max_overflow"] == 4
    assert pg_kwargs["pool_timeout"] == DEFAULT_POOL_TIMEOUT_SECONDS
    assert pg_kwargs["connect_args"] == {"timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS}

    non_pg = resilient_engine_kwargs("sqlite:///tmp/test.db", pool_size=8, max_overflow=4)
    assert non_pg["pool_pre_ping"] is True
    assert non_pg["pool_recycle"] == DEFAULT_POOL_RECYCLE_SECONDS
    assert "pool_size" not in non_pg
    assert "connect_args" not in non_pg


def test_is_transient_disconnect_classification() -> None:
    assert is_transient_disconnect(ConnectionResetError("reset")) is True
    assert is_transient_disconnect(ConnectionRefusedError("refused")) is True
    assert is_transient_disconnect(
        asyncpg.exceptions.ConnectionDoesNotExistError("closed")
    ) is True
    assert is_transient_disconnect(
        asyncpg.exceptions.ConnectionFailureError("lost")
    ) is True

    invalidated = OperationalError("SELECT 1", {}, Exception("dropped"))
    invalidated.connection_invalidated = True
    assert is_transient_disconnect(invalidated) is True

    wrapped_asyncpg = OperationalError(
        "SELECT 1", {}, asyncpg.exceptions.ConnectionDoesNotExistError("gone")
    )
    assert is_transient_disconnect(wrapped_asyncpg) is True

    # Negative cases: backpressure, SQL errors, domain/auth errors
    assert is_transient_disconnect(SATimeoutError("QueuePool limit reached")) is False
    assert is_transient_disconnect(
        IntegrityError("INSERT", {}, Exception("unique violation"))
    ) is False
    assert is_transient_disconnect(ValueError("bad input")) is False
    assert is_transient_disconnect(PermissionDeniedError("forbidden")) is False


@pytest.mark.asyncio
async def test_retry_on_disconnect_behavior() -> None:
    calls = 0

    async def _flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise asyncpg.exceptions.ConnectionDoesNotExistError("drop")
        return "ok"

    assert await retry_on_disconnect(_flaky, attempts=3, base_delay=0.0) == "ok"
    assert calls == 3

    non_transient_calls = 0

    async def _bad() -> str:
        nonlocal non_transient_calls
        non_transient_calls += 1
        raise ValueError("not transient")

    with pytest.raises(ValueError, match="not transient"):
        await retry_on_disconnect(_bad, attempts=3, base_delay=0.0)
    assert non_transient_calls == 1

    always_drop_calls = 0

    async def _always_drop() -> str:
        nonlocal always_drop_calls
        always_drop_calls += 1
        raise ConnectionResetError("severed")

    with pytest.raises(ConnectionResetError, match="severed"):
        await retry_on_disconnect(_always_drop, attempts=2, base_delay=0.0)
    assert always_drop_calls == 2


@pytest.mark.asyncio
async def test_session_proxies_retry_transient_disconnect_and_fail_fast_on_scope() -> None:
    app_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    app_name = format_adk_app_name(app_id, agent_id)
    scoped_uid = format_adk_user_id(app_id, user_id)
    sid = "adksess_test_1"
    sentinel_session = SimpleNamespace(app_name=app_name, user_id=scoped_uid, id=sid)
    sentinel_event = SimpleNamespace(id="evt_1")

    delegate = MagicMock()
    get_calls = 0

    async def _flaky_get(**kwargs: Any) -> Any:
        nonlocal get_calls
        get_calls += 1
        if get_calls == 1:
            raise asyncpg.exceptions.ConnectionDoesNotExistError("mid-query drop")
        return sentinel_session

    append_calls = 0

    async def _flaky_append(**kwargs: Any) -> Any:
        nonlocal append_calls
        append_calls += 1
        if append_calls == 1:
            raise ConnectionResetError("tcp reset")
        return sentinel_event

    delegate.get_session = AsyncMock(side_effect=_flaky_get)
    delegate.create_session = AsyncMock(return_value=sentinel_session)
    delegate.append_event = AsyncMock(side_effect=_flaky_append)

    guarded = GuardedSessionServiceProxy(
        delegate,
        app_id=app_id,
        expected_app_name=app_name,
        expected_user_id=scoped_uid,
        allowed_session_id=sid,
        retry_base_delay=0.0,
    )

    assert (
        await guarded.get_session(app_name=app_name, user_id=scoped_uid, session_id=sid)
        is sentinel_session
    )
    assert get_calls == 2

    # Non-idempotent append_event must fail fast instead of retrying on disconnect
    with pytest.raises(ConnectionResetError, match="tcp reset"):
        await guarded.append_event(sentinel_session, sentinel_event)
    assert append_calls == 1

    # Scope violation must fail immediately without calling delegate or retrying
    delegate.get_session.reset_mock()
    with pytest.raises(PermissionDeniedError):
        await guarded.get_session(
            app_name="app_other", user_id=scoped_uid, session_id=sid
        )
    assert delegate.get_session.call_count == 0

    # _AppScopedSessionProxy path via AppBoundA2aSessionService
    a2a_get_calls = 0

    async def _flaky_a2a_get(**kwargs: Any) -> Any:
        nonlocal a2a_get_calls
        a2a_get_calls += 1
        if a2a_get_calls == 1:
            raise asyncpg.exceptions.ConnectionFailureError("failover")
        return sentinel_session

    a2a_delegate = MagicMock()
    a2a_delegate.get_session = AsyncMock(side_effect=_flaky_a2a_get)
    a2a_proxy = AppBoundA2aSessionService(
        a2a_delegate,
        app_id=app_id,
        expected_app_name=app_name,
        retry_base_delay=0.0,
    )
    assert (
        await a2a_proxy.get_session(app_name=app_name, user_id="ext_user", session_id=sid)
        is sentinel_session
    )
    assert a2a_get_calls == 2


def test_make_output_preview_and_format_overflow_output() -> None:
    short = "hello\nworld"
    assert make_output_preview(short, max_chars=200) == (short, False)
    assert format_overflow_output(short, max_chars=200, overflow_path=".saas_tool_output/stdout-1.txt") == (
        short,
        False,
    )

    lines = [f"line-{i:03d}: normal build output" for i in range(60)]
    lines[-1] = "ERROR: AssertionError in final traceback line!"
    big_log = "\n".join(lines)

    preview, truncated = make_output_preview(big_log, max_chars=450)
    assert truncated is True
    assert len(preview) <= 450
    assert "line-000" in preview
    assert "AssertionError in final traceback line!" in preview
    assert "omitted" in preview

    formatted, f_trunc = format_overflow_output(
        big_log,
        max_chars=500,
        overflow_path=".saas_tool_output/stdout-abc123.txt",
    )
    assert f_trunc is True
    assert len(formatted) <= 500
    assert "line-000" in formatted
    assert "AssertionError in final traceback line!" in formatted
    assert ".saas_tool_output/stdout-abc123.txt" in formatted

    # Single giant line without newlines
    giant = "START_" + ("X" * 2000) + "_END_BOOM"
    g_prev, g_trunc = make_output_preview(giant, max_chars=220)
    assert g_trunc is True
    assert len(g_prev) <= 220
    assert g_prev.startswith("START_")
    assert g_prev.endswith("_END_BOOM")

    # Tiny max_chars strictly respects budget
    tiny_prev, tiny_trunc = format_overflow_output(
        big_log,
        max_chars=40,
        overflow_path=".saas_tool_output/stdout-tiny.txt",
    )
    assert tiny_trunc is True
    assert len(tiny_prev) <= 40


@pytest.mark.asyncio
async def test_sandbox_execute_spills_redacted_overflow_and_gracefully_falls_back(
    tmp_path: Path,
) -> None:
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    sbx_id = uuid.uuid4()
    emitted: list[Any] = []

    secret_val = "sk-supersecret-value-123456"
    lines = [f"step-{i:03d}: running with token={secret_val}" for i in range(60)]
    lines[-1] = "FAILED tests/test_core.py::test_boom - AssertionError"
    raw_stdout = "\n".join(lines)

    fake_env = MagicMock()
    fake_env.execute = AsyncMock(
        return_value=ExecutionResult(
            exit_code=1,
            stdout=raw_stdout,
            stderr="",
            timed_out=False,
        )
    )
    written_files: dict[str, str] = {}

    async def _write_file(path: Any, content: str | bytes, **kwargs: Any) -> None:
        text = content.decode("utf-8") if isinstance(content, bytes) else content
        written_files[str(path)] = text

    fake_env.write_file = AsyncMock(side_effect=_write_file)

    adapter = SimpleNamespace(
        backend_type="local",
        working_dir=tmp_path,
        external_sandbox_id=None,
        environment=fake_env,
    )
    policy = SandboxSecurityPolicy(max_output_chars=520)

    fake_cred_svc = MagicMock()
    inv_ctx = SimpleNamespace(credential_service=fake_cred_svc)
    fake_ctx = SimpleNamespace(_invocation_context=inv_ctx, session=None)

    manager = MagicMock()
    manager.record_tool_audit = AsyncMock()
    manager.touch_sandbox = AsyncMock()

    binding = SandboxRuntimeBinding(
        app_id=app_id,
        user_id=user_id,
        adk_session_id="adksess_ovf_1",
        conversation_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        sandbox_manager=manager,
        emit_agui_event=lambda evt: emitted.append(evt),
    )

    env = SaasManagedEnvironment(
        env_spec={
            "type": "local",
            "secret_env_credentials": {"OPENAI_API_KEY": "my_openai_key"},
        },
        sandbox_manager=manager,
        runtime_binding=binding,
    )
    env._ensure_bound = AsyncMock(  # type: ignore[method-assign]
        return_value=(manager, binding, sbx_id, adapter, policy)
    )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "saas_agent.agent_runtime.oauth_negotiation.resolve_bearer_token_from_credential_service",
            AsyncMock(return_value=secret_val),
        )
        result = await env.execute("pytest -q", ctx=fake_ctx)  # type: ignore[arg-type]

        assert result.exit_code == 1
        assert len(result.stdout) <= 520
        assert "step-000" in result.stdout
        assert "FAILED tests/test_core.py::test_boom" in result.stdout
        assert f"{SANDBOX_OVERFLOW_SUBDIR}/stdout-" in result.stdout
        assert secret_val not in result.stdout

        # Full spilled file must be redacted too
        assert len(written_files) == 1
        spilled_content = next(iter(written_files.values()))
        assert secret_val not in spilled_content
        assert "***REDACTED_SECRET***" in spilled_content
        assert "FAILED tests/test_core.py::test_boom" in spilled_content

        exec_events = [e for e in emitted if e.name == "adk_sandbox_execution"]
        assert len(exec_events) == 1
        assert exec_events[0].value["truncated"] is True
        assert exec_events[0].value["stdout_overflow_path"].startswith(
            f"{SANDBOX_OVERFLOW_SUBDIR}/stdout-"
        )

        # Graceful fallback when write_file fails
        emitted.clear()
        fake_env.write_file = AsyncMock(side_effect=OSError("disk full"))
        fallback_res = await env.execute("pytest -q", ctx=fake_ctx)  # type: ignore[arg-type]
    assert len(fallback_res.stdout) <= 520
    assert "step-000" in fallback_res.stdout
    assert "FAILED tests/test_core.py::test_boom" in fallback_res.stdout
    assert SANDBOX_OVERFLOW_SUBDIR not in fallback_res.stdout
    assert "stdout_overflow_path" not in emitted[-1].value


@pytest.mark.asyncio
async def test_tool_output_pruning_preserves_embedded_sandbox_overflow_path() -> None:
    response_payload = {
        "status": "error",
        "exit_code": 1,
        "stdout": (
            "head line\n"
            + ("A" * 4000)
            + "\n[Full output saved to .saas_tool_output/stdout-deadbeef1234.txt (900 lines / 50000 chars). "
            "Use ReadFile or grep via Execute to inspect specific sections.]"
        ),
    }
    extracted = _extract_overflow_paths(response_payload)
    assert extracted == {
        "stdout_overflow_path": ".saas_tool_output/stdout-deadbeef1234.txt"
    }

    plugin = ToolOutputPruningPlugin(
        protect_recent_turns=0,
        protect_token_budget=0,
        min_part_tokens=100,
        min_reclaim_tokens=100,
    )
    old_tool_content = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    name="Execute",
                    response=response_payload,
                )
            )
        ],
    )
    latest_user = types.Content(
        role="user",
        parts=[types.Part.from_text(text="now summarize what happened")],
    )
    llm_request = LlmRequest(contents=[old_tool_content, latest_user])

    await plugin.before_model_callback(
        callback_context=SimpleNamespace(state={}),  # type: ignore[arg-type]
        llm_request=llm_request,
    )

    pruned_fr = llm_request.contents[0].parts[0].function_response
    assert pruned_fr is not None
    assert pruned_fr.response["pruned"] == PRUNE_MARKER
    assert (
        pruned_fr.response["stdout_overflow_path"]
        == ".saas_tool_output/stdout-deadbeef1234.txt"
    )
    # Original payload remains unmutated
    assert "head line" in old_tool_content.parts[0].function_response.response["stdout"]
