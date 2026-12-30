"""Unit tests for Python SDK AuthCoordinator, ResilientRunController, SQLite checkpoints, and namespaces."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile

import httpx
import pytest

_SDK_PY = str(Path(__file__).resolve().parents[1])
if _SDK_PY not in sys.path:
    sys.path.insert(0, _SDK_PY)

from saas_agent_sdk import (  # noqa: E402
    InMemoryTokenStore,
    RunPhase,
    SQLiteRunCheckpointStore,
    SaasAgentAsyncClient,
    TokenSession,
    verify_webhook_signature,
)


@pytest.mark.asyncio
async def test_single_flight_401_refresh_and_retry() -> None:
    refresh_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if request.url.path == "/v1/auth/refresh":
            refresh_calls += 1
            await asyncio.sleep(0.05)
            body = json.loads(request.content.decode("utf-8"))
            assert body["refresh_token"] == "rt_old"
            return httpx.Response(
                200,
                json={"access_token": "tok_new", "refresh_token": "rt_new", "expires_in": 3600},
            )
        if request.headers.get("Authorization") == "Bearer tok_new":
            return httpx.Response(200, json={"ok": True, "path": request.url.path})
        return httpx.Response(
            401, json={"error": {"code": "UNAUTHENTICATED", "message": "Expired"}}
        )

    store = InMemoryTokenStore(TokenSession(access_token="tok_old", refresh_token="rt_old"))
    async with SaasAgentAsyncClient(
        "http://test.local",
        transport=httpx.MockTransport(handler),
        token_store=store,
    ) as client:
        r1, r2, r3 = await asyncio.gather(
            client.users.get_my_profile(),
            client.users.get_my_credits(),
            client.apps.get_my_app(),
        )
        assert r1["ok"] is True
        assert r2["ok"] is True
        assert r3["ok"] is True
        assert refresh_calls == 1
        sess = store.get_session()
        assert sess is not None
        assert sess.access_token == "tok_new"
        assert sess.refresh_token == "rt_new"


@pytest.mark.asyncio
async def test_resilient_run_reconnect_follow_chain_and_sqlite_checkpoints() -> None:
    stream_calls: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/conversations/conv-1/runs" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            assert body["file_ids"] == ["file-1"]
            return httpx.Response(
                202, json={"id": "run-1", "conversation_id": "conv-1", "status": "queued"}
            )
        if path == "/v1/runs/run-1/events":
            after = request.url.params.get("after_seq", "0")
            stream_calls.append(("run-1", after))
            if after == "0":
                sse = (
                    'id: 1\ndata: {"type":"RUN_STARTED","threadId":"conv-1","runId":"run-1"}\n\n'
                    'id: 2\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"Part1 "}\n\n'
                )
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, content=sse.encode()
                )
            sse = (
                'id: 3\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"Part2"}\n\n'
                'id: 4\ndata: {"type":"RUN_FINISHED","threadId":"conv-1","runId":"run-1","outcome":{"type":"interrupt","interrupts":[{"id":"int1","reason":"long_running_tool"}]}}\n\n'
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if path == "/v1/runs/run-1":
            # First check during reconnect says running; second check after interrupt reveals child run-2
            if len(stream_calls) == 1:
                return httpx.Response(
                    200,
                    json={"id": "run-1", "conversation_id": "conv-1", "status": "running", "last_event_seq": 2},
                )
            return httpx.Response(
                200,
                json={
                    "id": "run-1",
                    "conversation_id": "conv-1",
                    "status": "paused",
                    "last_event_seq": 4,
                    "resumed_by_run_id": "run-2",
                },
            )
        if path == "/v1/runs/run-2/events":
            stream_calls.append(("run-2", request.url.params.get("after_seq", "0")))
            sse = (
                'id: 1\ndata: {"type":"RUN_STARTED","threadId":"conv-1","runId":"run-2"}\n\n'
                'id: 2\ndata: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m2","delta":"Done!"}\n\n'
                'id: 3\ndata: {"type":"RUN_FINISHED","threadId":"conv-1","runId":"run-2"}\n\n'
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if path == "/v1/runs/run-2":
            return httpx.Response(
                200,
                json={"id": "run-2", "conversation_id": "conv-1", "status": "completed", "last_event_seq": 3},
            )
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})

    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "cp.sqlite"
        cp_store = SQLiteRunCheckpointStore(db_file)
        try:
            async with SaasAgentAsyncClient(
                "http://test.local",
                token="tok",
                transport=httpx.MockTransport(handler),
                checkpoint_store=cp_store,
            ) as client:
                frames = [
                    f
                    async for f in client.runs.send_message_and_stream(
                        "conv-1",
                        message="hi",
                        file_ids=["file-1"],
                    )
                ]
                assert len(frames) == 4
                assert stream_calls == [("run-1", "0"), ("run-1", "2")]
                # Legacy dict-like access remains valid
                assert frames[0]["id"] == 1
                assert frames[0]["data"]["type"] == "RUN_STARTED"

            # Re-open SQLite DB simulating process restart and follow LRO chain
            cp_store.close()
            cp_store2 = SQLiteRunCheckpointStore(db_file)
            try:
                async with SaasAgentAsyncClient(
                    "http://test.local",
                    token="tok",
                    transport=httpx.MockTransport(handler),
                    checkpoint_store=cp_store2,
                ) as client2:
                    pending = await client2.runs.reconcile_pending()
                    assert len(pending) == 1
                    assert pending[0]["id"] == "run-2"

                    chain_frames = [
                        f async for f in client2.runs.follow_run_chain("run-1", after_seq=2)
                    ]
                    states = [
                        s
                        async for s in client2.runs.observe_ui_state(
                            _aiter(chain_frames)
                        )
                    ]
                    assert states[-1].phase == RunPhase.COMPLETED
            finally:
                cp_store2.close()
        finally:
            try:
                cp_store.close()
            except Exception:
                pass


async def _aiter(items):
    for item in items:
        yield item


@pytest.mark.asyncio
async def test_namespaced_endpoints_and_webhook_verifier() -> None:
    seen: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    async with SaasAgentAsyncClient(
        "http://test.local",
        token="sk-app-test",
        transport=httpx.MockTransport(handler),
    ) as client:
        await client.apps.exchange_user_token(external_sub="u1", display_name="User 1")
        await client.runs.cancel("run-1")
        await client.runs.resume("run-1", confirmed=True, payload={"ok": 1})
        await client.media.list_models(modality="image")
        await client.memories.get_profile()
        await client.memories.run_dream_review({"lookback_hours": 12})
        await client.routines.list()
        await client.tools.list()
        await client.sandboxes.list()
        await client.webhooks.list()
        await client.user_credentials.delete("github")
        assert client.resolve_media_url("/v1/media/artifacts/abc") == "http://test.local/v1/media/artifacts/abc"

    assert ("POST", "/v1/apps/users/exchange-token") in seen
    assert ("POST", "/v1/runs/run-1/cancel") in seen
    assert ("POST", "/v1/runs/run-1/resume") in seen
    assert ("GET", "/v1/media/models") in seen
    assert ("GET", "/v1/memories/profile") in seen
    assert ("POST", "/v1/memories/dream-review") in seen
    assert ("GET", "/v1/routines") in seen
    assert ("GET", "/v1/tools") in seen
    assert ("GET", "/v1/sandboxes") in seen
    assert ("GET", "/v1/webhooks") in seen
    assert ("DELETE", "/v1/user-credentials/github") in seen

    import hashlib
    import hmac

    body = b'{"event":"run.completed"}'
    ts = 1700000123
    sig = f"t={ts},v1=" + hmac.new(b"sec", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert verify_webhook_signature(secret="sec", signature_header=sig, timestamp_header=ts, raw_body=body)
    assert not verify_webhook_signature(secret="bad", signature_header=sig, timestamp_header=ts, raw_body=body)


@pytest.mark.asyncio
async def test_synced_endpoints_and_wire_encoding_fixes() -> None:
    calls: list[tuple[str, str, dict[str, str], bytes]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (
                request.method,
                request.url.raw_path.decode("ascii").split("?", 1)[0],
                dict(request.url.params),
                request.content,
            )
        )
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.url.path == "/v1/conversations/conv-1/artifacts":
            if request.method == "GET":
                return httpx.Response(200, json=["user:report.png"])
        if request.url.path == "/v1/runs/run-p/resume":
            return httpx.Response(200, json={"id": "run-c", "conversation_id": "conv-1", "status": "queued"})
        if request.url.path == "/v1/runs/run-c/events":
            sse = 'id: 1\ndata: {"type":"RUN_FINISHED","threadId":"conv-1","runId":"run-c"}\n\n'
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.encode()
            )
        if request.url.path == "/v1/runs/run-c":
            return httpx.Response(
                200, json={"id": "run-c", "conversation_id": "conv-1", "status": "completed", "last_event_seq": 1}
            )
        return httpx.Response(200, json={"ok": True})

    async with SaasAgentAsyncClient(
        "http://test.local",
        token="sk-app-test",
        transport=httpx.MockTransport(handler),
    ) as client:
        await client.users.issue_my_token(expires_in_minutes=30)
        await client.users.list_my_usage_records(limit=15)
        await client.apps.list_models()
        await client.apps.topup_user_credits(
            "u-1",
            amount_credits=50,
            reference_id="ord-1",
            deduct_from_app_wallet=True,
        )
        await client.conversations.list_adk_sessions("conv-1")
        await client.conversations.save_artifact(
            "conv-1", filename="user:report.png", mime_type="text/plain", content_text="hi", scope="user"
        )
        await client.conversations.list_artifacts("conv-1")
        await client.conversations.list_artifact_versions("conv-1", "user:report.png")
        await client.conversations.get_artifact("conv-1", "charts/q1 2026.png", version=2)
        await client.conversations.delete_artifact("conv-1", "user:report.png")

        await client.files.list(purpose="attachment", user_id="u-1", limit=10, offset=5)
        await client.knowledge.create(name="KB", chunk_size=500, chunk_overlap=50)
        await client.knowledge.list(limit=20, offset=10)
        await client.knowledge.get("kb-1")
        await client.knowledge.update("kb-1", {"name": "KB2"})
        await client.knowledge.reindex("kb-1", async_ingest=True, contextual_enrichment=True)
        await client.knowledge.ingest_document(
            kb_id="kb-1",
            title="Doc",
            content="Body",
            source_type="markdown",
            async_ingest=True,
            deduplicate=False,
            contextual_enrichment=True,
            visibility="user_private",
            reject_unsafe=True,
        )
        await client.knowledge.list_documents("kb-1", limit=5, offset=2)
        await client.knowledge.get_document("kb-1", "doc-1")
        await client.knowledge.update_document("kb-1", "doc-1", {"title": "Doc2"})
        await client.knowledge.reindex_document("kb-1", "doc-1", async_ingest=True)
        await client.knowledge.delete_document("kb-1", "doc-1")
        await client.knowledge.delete("kb-1")

        await client.tools.list(kind="skill", is_enabled=True)
        await client.tools.get_builtin_skill("pdf-helper")
        await client.tools.parse_skill_zip(filename="s.zip", content=b"PK\x03\x04")
        await client.tools.upload_skill_zip(
            filename="s.zip", content=b"PK\x03\x04", slug="s", name="Skill", is_enabled=True
        )
        await client.sandboxes.list(limit=10, offset=3)
        await client.sandboxes.list_audit_logs("sbx-1", limit=25, offset=5)
        await client.webhooks.list_deliveries("wh-1", limit=10, offset=4)

        await client.user_credentials.upsert("gdrive/auth", {"auth_type": "api_key", "api_key": "k"})
        await client.user_credentials.delete("gdrive/auth")

        await client.create_conversation(agent_id="ag-1", title=None)

        frames = [
            f async for f in client.runs.resume_and_stream("run-p", confirmed=True, status="completed")
        ]
        assert len(frames) == 1

    paths = [(m, p) for m, p, _, _ in calls]
    assert ("POST", "/v1/users/me/token") in paths
    assert ("GET", "/v1/users/me/usage/records") in paths
    assert ("GET", "/v1/models") in paths
    assert ("GET", "/v1/conversations/conv-1/adk-sessions") in paths
    assert ("GET", "/v1/conversations/conv-1/artifacts/user%3Areport.png/versions") in paths
    assert ("GET", "/v1/conversations/conv-1/artifacts/charts/q1%202026.png") in paths
    assert ("DELETE", "/v1/conversations/conv-1/artifacts/user%3Areport.png") in paths
    assert ("GET", "/v1/knowledge-bases/kb-1") in paths
    assert ("PATCH", "/v1/knowledge-bases/kb-1") in paths
    assert ("POST", "/v1/knowledge-bases/kb-1/reindex") in paths
    assert ("GET", "/v1/knowledge-bases/kb-1/documents") in paths
    assert ("GET", "/v1/knowledge-bases/kb-1/documents/doc-1") in paths
    assert ("PATCH", "/v1/knowledge-bases/kb-1/documents/doc-1") in paths
    assert ("POST", "/v1/knowledge-bases/kb-1/documents/doc-1/reindex") in paths
    assert ("DELETE", "/v1/knowledge-bases/kb-1/documents/doc-1") in paths
    assert ("DELETE", "/v1/knowledge-bases/kb-1") in paths
    assert ("GET", "/v1/tools/skills/builtin/pdf-helper") in paths
    assert ("POST", "/v1/tools/skills/parse") in paths
    assert ("POST", "/v1/tools/skills/upload") in paths
    assert ("PUT", "/v1/user-credentials/gdrive%2Fauth") in paths
    assert ("DELETE", "/v1/user-credentials/gdrive%2Fauth") in paths

    # Check topup_user_credits payload
    topup_body = json.loads(next(b for m, p, _, b in calls if p == "/v1/apps/users/u-1/credits/topup"))
    assert topup_body["reference_id"] == "ord-1"
    assert topup_body["deduct_from_app_wallet"] is True

    # Check create_conversation(title=None) omits null title
    conv_body = json.loads(next(b for m, p, _, b in calls if m == "POST" and p == "/v1/conversations"))
    assert "title" not in conv_body

    # Check resume_and_stream sends status
    resume_body = json.loads(next(b for m, p, _, b in calls if p == "/v1/runs/run-p/resume"))
    assert resume_body["status"] == "completed"

    # Check offset params forwarded
    sbx_params = next(q for m, p, q, _ in calls if p == "/v1/sandboxes")
    assert sbx_params["offset"] == "3"
    sbx_log_params = next(q for m, p, q, _ in calls if p == "/v1/sandboxes/sbx-1/audit-logs")
    assert sbx_log_params["offset"] == "5"
    wh_params = next(q for m, p, q, _ in calls if p == "/v1/webhooks/wh-1/deliveries")
    assert wh_params["offset"] == "4"
    kb_params = next(q for m, p, q, _ in calls if m == "GET" and p == "/v1/knowledge-bases")
    assert kb_params["limit"] == "20" and kb_params["offset"] == "10"


@pytest.mark.asyncio
async def test_billing_error_codes_and_developer_wallet_methods() -> None:
    from saas_agent_sdk import (
        APP_BILLING_ERROR_CODES,
        ApiErrorKind,
        PAYMENT_REQUIRED_ERROR_CODES,
        PERMISSION_DENIED_ERROR_CODES,
        SaasAgentApiError,
        api_error_kind_from_status,
    )

    for code in (
        "APP_WALLET_EXHAUSTED",
        "DEVELOPER_WALLET_EXHAUSTED",
        "APP_BUDGET_EXCEEDED",
        "TRIAL_MODEL_RESTRICTED",
        "TRIAL_MEDIA_RESTRICTED",
    ):
        assert code in APP_BILLING_ERROR_CODES
        assert code in PAYMENT_REQUIRED_ERROR_CODES
        assert api_error_kind_from_status(0, code) == ApiErrorKind.PAYMENT_REQUIRED
        err = SaasAgentApiError(402, code, "blocked")
        assert err.kind == ApiErrorKind.PAYMENT_REQUIRED
        assert err.is_app_billing_error is True
        assert err.is_user_credits_insufficient is False

    user_err = SaasAgentApiError(402, "USER_CREDITS_INSUFFICIENT", "need more credits")
    assert user_err.kind == ApiErrorKind.PAYMENT_REQUIRED
    assert user_err.is_user_credits_insufficient is True
    assert user_err.is_app_billing_error is False
    assert api_error_kind_from_status(0, "USER_CREDITS_INSUFFICIENT") == ApiErrorKind.PAYMENT_REQUIRED
    assert api_error_kind_from_status(400, "DISPOSABLE_EMAIL_NOT_ALLOWED") == ApiErrorKind.DOMAIN_ERROR
    assert api_error_kind_from_status(400, "TURNSTILE_REQUIRED") == ApiErrorKind.DOMAIN_ERROR
    assert api_error_kind_from_status(400, "INVALID_EMAIL") == ApiErrorKind.DOMAIN_ERROR

    assert "PLAN_FEATURE_DISABLED" in PERMISSION_DENIED_ERROR_CODES
    assert api_error_kind_from_status(0, "PLAN_FEATURE_DISABLED") == ApiErrorKind.PERMISSION_DENIED
    plan_err = SaasAgentApiError(403, "PLAN_FEATURE_DISABLED", "disabled")
    assert plan_err.kind == ApiErrorKind.PERMISSION_DENIED
    assert plan_err.is_plan_feature_disabled is True
    assert plan_err.is_app_billing_error is False

    calls: list[tuple[str, str, dict[str, str], str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (
                request.method,
                request.url.raw_path.split(b"?", 1)[0].decode("ascii"),
                dict(request.url.params),
                request.content.decode("utf-8"),
            )
        )
        if request.url.path.endswith("/ledger"):
            return httpx.Response(200, json=[{"id": "l-1", "entry_type": "trial_grant"}])
        return httpx.Response(200, json={"ok": True})

    async with SaasAgentAsyncClient(
        "https://api.example.com",
        token="dev-jwt",
        transport=httpx.MockTransport(_handler),
    ) as client:
        await client.get_platform_auth_config()
        await client.register_platform_user(
            email="dev@example.com",
            password="Password!123",
            display_name="Dev",
            turnstile_token="ts-tok",
        )
        await client.create_app(
            slug="my-app",
            name="My App",
            max_concurrent_runs=5,
            monthly_budget_micros=500_000,
            initial_balance_micros=2_000_000,
            enforce_balance=False,
        )
        await client.update_wallet(enforce_balance=True)
        await client.list_wallet_ledger(limit=25, offset=5)
        await client.get_developer_wallet()
        await client.list_developer_wallet_ledger(limit=10, offset=2)
        await client.topup_developer_wallet("u-dev", amount_micros=1_000_000, description="bonus")
        await client.update_developer_wallet("u-dev", enforce_balance=False)

        await client.list_billing_plans()
        await client.update_global_plan("pro/custom", {"retention_days": 180})
        await client.get_subscription()
        await client.get_developer_subscription()
        await client.subscribe_developer_plan(plan_slug="indie", enforce_balance=True)
        await client.get_developer_usage_quotas()
        await client.get_payment_providers()
        await client.create_payment_order(
            provider="alipay",
            kind="topup",
            amount_micros=10_000_000,
            channel="pc",
        )
        await client.list_payment_orders(limit=20, offset=5)
        await client.get_payment_order("ORD/123", sync=True)

    paths = [(m, p) for m, p, _, _ in calls]
    assert ("GET", "/v1/platform/auth/config") in paths
    assert ("POST", "/v1/platform/auth/register") in paths
    assert ("POST", "/v1/apps") in paths
    assert ("PATCH", "/v1/billing/wallet") in paths
    assert ("GET", "/v1/billing/ledger") in paths
    assert ("GET", "/v1/platform/billing/wallet") in paths
    assert ("GET", "/v1/platform/billing/ledger") in paths
    assert ("POST", "/v1/platform/users/u-dev/wallet/topup") in paths
    assert ("PATCH", "/v1/platform/users/u-dev/wallet") in paths
    assert ("GET", "/v1/billing/plans") in paths
    assert ("PATCH", "/v1/platform/plans/pro%2Fcustom") in paths
    assert ("GET", "/v1/billing/subscription") in paths
    assert ("GET", "/v1/platform/billing/subscription") in paths
    assert ("POST", "/v1/platform/billing/subscription") in paths
    assert ("GET", "/v1/platform/billing/usage-quotas") in paths
    assert ("GET", "/v1/billing/payment-providers") in paths
    assert ("POST", "/v1/billing/orders") in paths
    assert ("GET", "/v1/billing/orders") in paths
    assert ("GET", "/v1/billing/orders/ORD%2F123") in paths

    orders_list_params = next(q for m, p, q, _ in calls if m == "GET" and p == "/v1/billing/orders")
    assert orders_list_params["limit"] == "20" and orders_list_params["offset"] == "5"
    order_get_params = next(q for m, p, q, _ in calls if p == "/v1/billing/orders/ORD%2F123")
    assert order_get_params["sync"] == "true"
    order_create_body = json.loads(next(b for m, p, _, b in calls if m == "POST" and p == "/v1/billing/orders"))
    assert order_create_body == {
        "provider": "alipay",
        "kind": "topup",
        "channel": "pc",
        "enforce_balance": True,
        "amount_micros": 10_000_000,
    }
    dev_sub_body = json.loads(
        next(b for m, p, _, b in calls if m == "POST" and p == "/v1/platform/billing/subscription")
    )
    assert dev_sub_body == {"plan_slug": "indie", "enforce_balance": True}

    reg_body = json.loads(next(b for m, p, _, b in calls if p == "/v1/platform/auth/register"))
    assert reg_body["turnstile_token"] == "ts-tok"
    app_body = json.loads(next(b for m, p, _, b in calls if p == "/v1/apps"))
    assert app_body["monthly_budget_micros"] == 500_000
    assert app_body["initial_balance_micros"] == 2_000_000
    assert app_body["enforce_balance"] is False
    assert app_body["max_concurrent_runs"] == 5


@pytest.mark.asyncio
async def test_agent_catalog_presets_blueprint_and_agents_namespace() -> None:
    calls: list[tuple[str, str, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body_text = request.content.decode("utf-8") if request.content else None
        calls.append((request.method, request.url.path, body_text))
        path = request.url.path
        if path == "/v1/agents/catalog":
            return httpx.Response(200, json={"adk_version": "2.0", "builtin_tools": []})
        if path == "/v1/agents/presets":
            return httpx.Response(200, json=[{"id": "knowledge_rag", "name": "RAG", "category": "rag", "description": "d", "template_type": "llm_assistant", "parameters_schema": {}}])
        if path == "/v1/apps/me/blueprint":
            return httpx.Response(200, json={"schema_version": "1.0", "app_id": "a1", "app_slug": "demo", "app_name": "Demo", "knowledge_bases": [], "tools": [], "agents": [], "routines": []})
        if path == "/v1/apps/me/blueprint/apply":
            return httpx.Response(
                200,
                json={
                    "schema_version": "1.0",
                    "dry_run": True,
                    "valid": True,
                    "summary": {"agents_created": 1},
                    "knowledge_bases": [],
                    "tools": [],
                    "agents": [{"id": None, "key": "coach", "action": "created"}],
                    "routines": [],
                    "agent_ids_by_slug": {},
                    "warnings": [],
                },
            )
        if path == "/v1/agents" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/v1/agents" and request.method == "POST":
            return httpx.Response(201, json={"id": "ag-1", "slug": "coach"})
        if path == "/v1/agents/ag-1" and request.method == "GET":
            return httpx.Response(200, json={"id": "ag-1", "slug": "coach"})
        if path == "/v1/agents/ag-1" and request.method == "PATCH":
            return httpx.Response(200, json={"id": "ag-1", "version": 2})
        if path == "/v1/agents/ag-1" and request.method == "DELETE":
            return httpx.Response(204)
        if path == "/v1/agents/ag-1/publish":
            return httpx.Response(200, json={"version": 2})
        if path == "/v1/agents/ag-1/versions":
            return httpx.Response(200, json=[{"version": 2}])
        if path == "/v1/agents/ag-1/capabilities":
            return httpx.Response(200, json={"agent_id": "ag-1"})
        if path == "/v1/agents/ag-1/evaluate":
            return httpx.Response(200, json={"eval_set_id": "s1"})
        if path == "/v1/agents/ag-1/optimize":
            return httpx.Response(200, json={"optimizer_type": "grid_search"})
        return httpx.Response(404)

    async with SaasAgentAsyncClient(
        "http://test.local",
        token="sk-app-test",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert (await client.apps.get_agent_catalog())["adk_version"] == "2.0"
        assert (await client.apps.list_agent_presets())[0]["id"] == "knowledge_rag"
        assert (await client.apps.export_blueprint())["schema_version"] == "1.0"
        res = await client.apps.apply_blueprint({"dry_run": True, "agents": [{"slug": "coach", "name": "Coach"}]})
        assert res["valid"] is True and res["dry_run"] is True

        assert await client.agents.list() == []
        assert (await client.agents.create({"slug": "coach", "name": "Coach"}))["id"] == "ag-1"
        assert (await client.agents.get("ag-1"))["slug"] == "coach"
        assert (await client.agents.update("ag-1", {"name": "Coach v2"}))["version"] == 2
        assert (await client.agents.publish("ag-1"))["version"] == 2
        assert len(await client.agents.list_versions("ag-1")) == 1
        assert (await client.agents.list_presets())[0]["id"] == "knowledge_rag"
        assert (await client.agents.get_catalog())["adk_version"] == "2.0"
        assert (await client.agents.get_capabilities("ag-1"))["agent_id"] == "ag-1"
        assert (await client.agents.evaluate("ag-1", {"cases": []}))["eval_set_id"] == "s1"
        assert (await client.agents.optimize("ag-1", {"cases": []}))["optimizer_type"] == "grid_search"
        await client.agents.delete("ag-1")

    seen = {(m, p) for m, p, _ in calls}
    assert ("GET", "/v1/agents/catalog") in seen
    assert ("GET", "/v1/agents/presets") in seen
    assert ("GET", "/v1/apps/me/blueprint") in seen
    assert ("POST", "/v1/apps/me/blueprint/apply") in seen
    assert ("DELETE", "/v1/agents/ag-1") in seen
