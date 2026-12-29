"""Deterministic tests for Ambient APIs: `/v1/routines` CRUD + trigger and `POST /v1/agents/{id}/trigger`."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock
import uuid

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from saas_agent.api_gateway.auth import PrincipalContext, get_current_principal
from saas_agent.api_gateway.routers import routines as routines_router
from saas_agent.domain.exceptions import (
    ConflictError,
    DomainError,
    PermissionDeniedError,
    ResourceNotFoundError,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_routine(
    *,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    agent_id: uuid.UUID,
    routine_id: Optional[uuid.UUID] = None,
    name: str = "Daily Digest",
    prompt: str = "Summarize updates",
    cron_expression: str = "0 9 * * *",
    status: str = "active",
) -> SimpleNamespace:
    now = _now()
    return SimpleNamespace(
        id=routine_id or uuid.uuid4(),
        app_id=app_id,
        user_id=user_id,
        agent_id=agent_id,
        conversation_id=None,
        name=name,
        description=None,
        prompt=prompt,
        cron_expression=cron_expression,
        timezone="UTC",
        status=status,
        allowed_secret_keys=[],
        config_json={},
        next_run_at=now,
        last_run_at=None,
        last_run_id=None,
        last_status=None,
        last_error=None,
        run_count=0,
        created_at=now,
        updated_at=now,
    )


def _build_test_app(
    *,
    principal: PrincipalContext,
    db_manager: Any,
    coordinator: Any,
    routine_scheduler: Any,
) -> FastAPI:
    app = FastAPI()
    app.state.db_manager = db_manager
    app.state.coordinator = coordinator
    app.state.routine_scheduler = routine_scheduler

    @app.exception_handler(ResourceNotFoundError)
    async def _not_found_handler(request: Any, exc: ResourceNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(PermissionDeniedError)
    async def _perm_handler(request: Any, exc: PermissionDeniedError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(ConflictError)
    async def _conflict_handler(request: Any, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(DomainError)
    async def _domain_handler(request: Any, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"error": {"code": exc.code, "message": exc.message}})

    app.dependency_overrides[get_current_principal] = lambda: principal
    app.include_router(routines_router.router)
    app.include_router(routines_router.trigger_router)
    return app


def _make_fake_db() -> Any:
    @asynccontextmanager
    async def _session(*args: Any, **kwargs: Any):
        yield MagicMock()

    return SimpleNamespace(session=_session)


def test_routines_crud_ownership_and_manual_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    app_id = uuid.uuid4()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    agent_id = uuid.uuid4()
    principal = PrincipalContext(
        app_id=app_id,
        user_id=user_a,
        scopes=["agents:read", "conversations:write", "runs:write"],
        auth_type="jwt",
        is_app_client=False,
    )

    store: dict[uuid.UUID, SimpleNamespace] = {}

    class _FakeRoutineRepo:
        def __init__(self, db: Any) -> None:
            self._db = db

        async def create_routine(self, **kwargs: Any) -> SimpleNamespace:
            if kwargs["cron_expression"] == "not-a-cron":
                raise DomainError("Cron expression must have exactly 5 fields")
            r = _make_routine(
                app_id=kwargs["app_id"],
                user_id=kwargs["user_id"],
                agent_id=kwargs["agent_id"],
                name=kwargs["name"],
                prompt=kwargs["prompt"],
                cron_expression=kwargs["cron_expression"],
                status=kwargs["status"],
            )
            store[r.id] = r
            return r

        async def list_routines(self, *, app_id: uuid.UUID, user_id: Any = None, **kwargs: Any) -> list[Any]:
            return [r for r in store.values() if r.app_id == app_id and (user_id is None or r.user_id == user_id)]

        async def get_routine(self, *, app_id: uuid.UUID, routine_id: uuid.UUID) -> SimpleNamespace:
            r = store.get(routine_id)
            if r is None or r.app_id != app_id:
                raise ResourceNotFoundError("AgentRoutine", str(routine_id))
            return r

        async def update_routine(self, *, app_id: uuid.UUID, routine_id: uuid.UUID, **kwargs: Any) -> SimpleNamespace:
            r = await self.get_routine(app_id=app_id, routine_id=routine_id)
            if kwargs.get("status") is not None:
                r.status = kwargs["status"]
            if kwargs.get("name") is not None:
                r.name = kwargs["name"]
            return r

        async def delete_routine(self, *, app_id: uuid.UUID, routine_id: uuid.UUID) -> None:
            store.pop(routine_id, None)

    class _FakeAuditRepo:
        def __init__(self, db: Any) -> None:
            pass

        async def log(self, **kwargs: Any) -> None:
            return None

    fake_run = SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        status="queued",
        created_at=_now(),
    )
    fake_scheduler = SimpleNamespace(
        trigger_routine_now=AsyncMock(return_value=(None, fake_run))
    )

    monkeypatch.setattr(routines_router, "RoutineRepository", _FakeRoutineRepo)
    monkeypatch.setattr(routines_router, "AuditLogRepository", _FakeAuditRepo)
    monkeypatch.setattr(routines_router, "check_routine_quota", AsyncMock(return_value=None))

    client = TestClient(
        _build_test_app(
            principal=principal,
            db_manager=_make_fake_db(),
            coordinator=MagicMock(),
            routine_scheduler=fake_scheduler,
        )
    )

    # Create
    res = client.post(
        "/v1/routines",
        json={
            "agent_id": str(agent_id),
            "name": "Evening Review",
            "prompt": "Review diary entries",
            "cron_expression": "0 21 * * *",
            "timezone": "Asia/Shanghai",
        },
    )
    assert res.status_code == 201
    rid = res.json()["id"]
    assert res.json()["cron_expression"] == "0 21 * * *"

    # Invalid cron -> 400
    bad = client.post(
        "/v1/routines",
        json={
            "agent_id": str(agent_id),
            "name": "Bad",
            "prompt": "x",
            "cron_expression": "not-a-cron",
        },
    )
    assert bad.status_code == 400

    # List / Get / Update
    assert len(client.get("/v1/routines").json()) == 1
    assert client.get(f"/v1/routines/{rid}").status_code == 200
    patched = client.patch(f"/v1/routines/{rid}", json={"status": "paused"})
    assert patched.status_code == 200
    assert patched.json()["status"] == "paused"

    # Cross-user access denied for non-app-client
    other_r = _make_routine(app_id=app_id, user_id=user_b, agent_id=agent_id)
    store[other_r.id] = other_r
    assert client.get(f"/v1/routines/{other_r.id}").status_code == 403
    assert client.get(f"/v1/routines?user_id={user_b}").status_code == 403

    # Manual trigger -> 202 with X-Run-Id
    trig = client.post(f"/v1/routines/{rid}/trigger")
    assert trig.status_code == 202
    assert trig.headers["X-Run-Id"] == str(fake_run.id)
    assert trig.json()["run_id"] == str(fake_run.id)
    fake_scheduler.trigger_routine_now.assert_awaited_once_with(
        app_id=app_id, routine_id=uuid.UUID(rid)
    )

    # Delete
    assert client.delete(f"/v1/routines/{rid}").status_code == 204
    assert client.get(f"/v1/routines/{rid}").status_code == 404


def test_inbound_agent_trigger_deduplicates_before_conversation_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    principal = PrincipalContext(
        app_id=app_id,
        user_id=user_id,
        scopes=["agents:read", "conversations:write", "runs:write"],
        auth_type="api_key",
        is_app_client=True,
    )

    runs_by_key: dict[str, SimpleNamespace] = {}
    convs_created: list[uuid.UUID] = []

    class _FakeAgentRepo:
        def __init__(self, db: Any) -> None:
            pass

        async def get_agent(self, aid: uuid.UUID, ag_id: uuid.UUID) -> SimpleNamespace:
            return SimpleNamespace(id=ag_id, app_id=aid)

    class _FakeConvRepo:
        def __init__(self, db: Any) -> None:
            pass

        async def create_conversation(self, **kwargs: Any) -> SimpleNamespace:
            cid = uuid.uuid4()
            convs_created.append(cid)
            return SimpleNamespace(id=cid, agent_id=kwargs["agent_id"])

        async def get_conversation(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(id=kwargs["conversation_id"], agent_id=agent_id)

    class _FakeRunRepo:
        def __init__(self, db: Any) -> None:
            pass

        async def find_by_idempotency_key(
            self, *, app_id: uuid.UUID, user_id: uuid.UUID, idempotency_key: str
        ) -> Optional[SimpleNamespace]:
            return runs_by_key.get(idempotency_key)

    start_run_calls: list[dict[str, Any]] = []

    async def _fake_start_run(**kwargs: Any) -> SimpleNamespace:
        start_run_calls.append(kwargs)
        run = SimpleNamespace(
            id=uuid.uuid4(),
            conversation_id=kwargs["conversation_id"],
            agent_id=agent_id,
            status="queued",
            created_at=_now(),
            input_payload={"forwarded_props": kwargs["forwarded_props"]},
        )
        if kwargs.get("idempotency_key"):
            runs_by_key[kwargs["idempotency_key"]] = run
        return run

    coordinator = SimpleNamespace(start_run=AsyncMock(side_effect=_fake_start_run))

    monkeypatch.setattr(routines_router, "AgentRepository", _FakeAgentRepo)
    monkeypatch.setattr(routines_router, "ConversationRepository", _FakeConvRepo)
    monkeypatch.setattr(routines_router, "RunRepository", _FakeRunRepo)

    client = TestClient(
        _build_test_app(
            principal=principal,
            db_manager=_make_fake_db(),
            coordinator=coordinator,
            routine_scheduler=MagicMock(),
        )
    )

    # Missing both message and payload -> 400
    empty = client.post(f"/v1/agents/{agent_id}/trigger", json={"event_type": "ping"})
    assert empty.status_code == 400

    # First delivery with payload only
    body = {
        "event_type": "expense.submitted",
        "event_id": "exp-001",
        "source": "finance",
        "payload": {"amount": 250, "submitter": "alice@example.com"},
        "allowed_secret_keys": ["SLACK_TOKEN"],
    }
    first = client.post(f"/v1/agents/{agent_id}/trigger", json=body)
    assert first.status_code == 202
    assert first.json()["deduplicated"] is False
    assert first.headers["X-Run-Id"] == first.json()["run_id"]
    assert first.headers["X-Conversation-Id"] == first.json()["conversation_id"]
    assert len(convs_created) == 1
    assert len(start_run_calls) == 1
    assert "expense.submitted" in start_run_calls[0]["user_message"]
    assert start_run_calls[0]["headless_isolation"] == {
        "headless": True,
        "trigger": "inbound_event",
        "event_type": "expense.submitted",
        "block_ask_verdicts": True,
        "allowed_secret_keys": ["SLACK_TOKEN"],
    }

    # Exact duplicate event_id -> deduplicated BEFORE creating a second conversation
    dup = client.post(f"/v1/agents/{agent_id}/trigger", json=body)
    assert dup.status_code == 202
    assert dup.json()["deduplicated"] is True
    assert dup.json()["run_id"] == first.json()["run_id"]
    assert dup.headers["X-Idempotent-Replay"] == "true"
    assert len(convs_created) == 1
    assert len(start_run_calls) == 1

    # Same event_id with different payload -> 409 Conflict
    conflict_body = {**body, "payload": {"amount": 999}}
    conflict = client.post(f"/v1/agents/{agent_id}/trigger", json=conflict_body)
    assert conflict.status_code == 409
