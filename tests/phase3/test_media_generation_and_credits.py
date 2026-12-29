"""Comprehensive tests for Model-Centric Media Pricing, Multi-Gateway Routing, User Credits, LRO Video & A2UI."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any, Optional
import uuid

from ag_ui.core import EventType
import httpx
import pytest
from sqlalchemy import select, text

from saas_agent.domain.exceptions import DomainError
from saas_agent.domain.models import MediaGenerationTaskModel, MediaTaskStatus
from saas_agent.media_engine.providers import GeneratedImagePayload, VideoTaskResult
from tests.conftest import parse_sse_frames


async def _setup_app_and_user(
    client: httpx.AsyncClient,
    *,
    slug: str,
    signup_credits: int = 0,
    deduction_scope: str = "user",
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any], dict[str, str]]:
    app_resp = await client.post(
        "/v1/apps",
        json={"slug": slug, "name": f"Media App {slug}"},
    )
    assert app_resp.status_code == 201, app_resp.text
    app_data = app_resp.json()
    app_headers = {"X-API-Key": app_data["api_key"]}

    # Configure app settings via developer platform user or direct settings update
    dev_resp = await client.post(
        "/v1/platform/auth/register",
        json={
            "email": f"dev-{slug}@example.com",
            "password": "StrongPassword123!",
            "display_name": "Dev Owner",
        },
    )
    assert dev_resp.status_code == 201, dev_resp.text
    dev_headers = {"Authorization": f"Bearer {dev_resp.json()['access_token']}"}
    owned_app = await client.post(
        "/v1/apps",
        headers=dev_headers,
        json={"slug": f"{slug}-owned", "name": f"Owned Media App {slug}"},
    )
    assert owned_app.status_code == 201, owned_app.text
    owned_data = owned_app.json()
    patch_resp = await client.patch(
        f"/v1/apps/{owned_data['app_id']}",
        headers=dev_headers,
        json={
            "settings": {
                "default_user_signup_credits": signup_credits,
                "credit_deduction_scope": deduction_scope,
            }
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text

    # Disable balance enforcement on the test owner's shared developer wallet so
    # existing media-engine tests exercise pricing/failover/concurrency rather than
    # trial media gating (dedicated trial gating is tested separately).
    wallet_patch = await client.patch(
        f"/v1/platform/apps/{owned_data['app_id']}/wallet",
        json={"enforce_balance": False},
    )
    assert wallet_patch.status_code == 200, wallet_patch.text

    owned_app_headers = {"X-API-Key": owned_data["api_key"]}
    user_resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=owned_app_headers,
        json={"external_sub": f"u-{slug}", "display_name": "Media EndUser"},
    )
    assert user_resp.status_code == 200, user_resp.text
    user_data = user_resp.json()
    user_headers = {"Authorization": f"Bearer {user_data['access_token']}"}
    return owned_data, owned_app_headers, user_data, user_headers


@pytest.mark.asyncio
async def test_model_centric_pricing_multi_gateway_failover_and_fail_loud(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify canonical model catalog, 4-level pricing priority, fail-loud missing pricing, and gateway failover."""
    app, client = app_client
    media_svc = app.state.media_service
    app.state.settings.image_gateway_base_url = "https://z.hubway.cc/v1"
    app.state.settings.image_gateway_api_key = "test-hubway-key"

    app_data, app_headers, user_data, user_headers = await _setup_app_and_user(
        client, slug=f"price-{uuid.uuid4().hex[:6]}", signup_credits=100
    )

    # 1. Verify catalog contains seeded image & MiniMax-H3-Lite video models
    cat_resp = await client.get("/v1/media/models", headers=user_headers)
    assert cat_resp.status_code == 200, cat_resp.text
    by_key = {m["model_key"]: m for m in cat_resp.json()}
    assert "gpt-image-2" in by_key
    assert "gpt-image-2.6" in by_key
    assert "MiniMax-H3-Lite" in by_key

    # 2. Register a model WITHOUT any pricing rule -> must fail loud and NOT deduct credits
    create_unpriced = await client.post(
        "/v1/platform/media/models",
        json={
            "model_key": "unpriced-img-v1",
            "modality": "image",
            "display_name": "Unpriced Img",
            "capabilities": {"max_n": 2},
        },
    )
    assert create_unpriced.status_code == 200, create_unpriced.text
    unpriced_res = await client.post(
        "/v1/media/images/generate",
        headers=user_headers,
        json={"prompt": "test", "model": "unpriced-img-v1"},
    )
    assert unpriced_res.status_code == 400
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 100

    # 3. Add App-specific override price for gpt-image-2 (7 credits/img) & bind secondary backup gateway
    override_resp = await client.post(
        "/v1/platform/media/pricing",
        json={
            "model_key": "gpt-image-2",
            "app_id": app_data["app_id"],
            "billing_mode": "per_image",
            "resolution": "*",
            "quality": "*",
            "credits_per_unit": 7,
        },
    )
    assert override_resp.status_code == 200, override_resp.text

    bind_backup = await client.post(
        "/v1/platform/media/gateways",
        json={
            "model_key": "gpt-image-2",
            "gateway_provider": "openai_images",
            "api_base": "https://backup-gw.example.com/v1",
            "upstream_model_name": "openai/gpt-image-2-backup",
            "credential_provider": "openai_images",
            "priority": 200,
        },
    )
    assert bind_backup.status_code == 200, bind_backup.text

    called_upstreams: list[tuple[str, str]] = []

    async def _fake_generate_image(
        *, api_base: str, model: str, **kwargs: Any
    ) -> list[GeneratedImagePayload]:
        called_upstreams.append((api_base, model))
        if "z.hubway.cc" in api_base:
            raise RuntimeError("Primary Hubway gateway simulated 503")
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nFAKEPNG", mime_type="image/png")]

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_generate_image)

    gen_resp = await client.post(
        "/v1/media/images/generate",
        headers=user_headers,
        json={"prompt": "cyberpunk cat", "model": "gpt-image-2", "n": 2},
    )
    assert gen_resp.status_code == 200, gen_resp.text
    gen_body = gen_resp.json()
    assert gen_body["credits_charged"] == 14  # 7 * 2 using App override regardless of gateway failover
    assert len(called_upstreams) == 2
    assert called_upstreams[1][1] == "openai/gpt-image-2-backup"
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 86


@pytest.mark.asyncio
async def test_dual_tier_user_credits_topup_idempotency_anti_freeride_and_concurrency(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify signup bonus, sk-app-* idempotent topup, 403 for end-user topup, anti-free-riding, and row locks."""
    app, client = app_client
    media_svc = app.state.media_service
    app.state.settings.image_gateway_base_url = "https://z.hubway.cc/v1"
    app.state.settings.image_gateway_api_key = "test-hubway-key"

    app_data, app_headers, user_data, user_headers = await _setup_app_and_user(
        client, slug=f"cred-{uuid.uuid4().hex[:6]}", signup_credits=15
    )

    # 1. Signup bonus automatically initialized
    bal = (await client.get("/v1/users/me/credits", headers=user_headers)).json()
    assert bal["balance_credits"] == 15

    # 2. End-user JWT cannot self-topup -> 403
    forbid_topup = await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=user_headers,
        json={"amount_credits": 500},
    )
    assert forbid_topup.status_code == 403

    # 3. App backend topup with idempotency_key deduplication & conflict
    t1 = await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_headers,
        json={"amount_credits": 25, "idempotency_key": "order-001", "description": "VIP pack"},
    )
    assert t1.status_code == 200, t1.text
    assert t1.json()["balance_credits"] == 40

    t2 = await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_headers,
        json={"amount_credits": 25, "idempotency_key": "order-001"},
    )
    assert t2.status_code == 200
    assert t2.json()["balance_credits"] == 40

    t_conflict = await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_headers,
        json={"amount_credits": 99, "idempotency_key": "order-001"},
    )
    assert t_conflict.status_code == 409

    # 4. Concurrent image calls cannot overdraw balance_credits=40 (10 credits each -> max 4 succeed)
    async def _fast_img(**kwargs: Any) -> list[GeneratedImagePayload]:
        await asyncio.sleep(0.02)
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nPNG", mime_type="image/png")]

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fast_img)

    # Ensure media catalog/pricing seed runs before concurrent calls
    await client.get("/v1/media/models", headers=user_headers)

    results = await asyncio.gather(
        *[
            client.post(
                "/v1/media/images/generate",
                headers=user_headers,
                json={"prompt": f"concurrent {i}", "model": "gpt-image-2"},
            )
            for i in range(6)
        ]
    )
    ok_count = sum(1 for r in results if r.status_code == 200)
    pay_req_count = sum(1 for r in results if r.status_code == 402)
    assert ok_count == 4
    assert pay_req_count == 2
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 0

    # 5. Anti-free-riding: if owner developer wallet enforces balance=0, even rich user is blocked (402)
    await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_headers,
        json={"amount_credits": 500, "idempotency_key": "order-002"},
    )
    async with app.state.db_manager.session(system=True) as sys_sess:
        await sys_sess.execute(
            text(
                "UPDATE developer_credit_wallets SET balance_micros = 0, trial_balance_micros = 0 "
                "WHERE platform_user_id = (SELECT owner_user_id FROM apps WHERE id = :aid)"
            ),
            {"aid": app_data["app_id"]},
        )
    await client.patch(
        "/v1/billing/wallet",
        headers=app_headers,
        json={"enforce_balance": True},
    )
    blocked = await client.post(
        "/v1/media/images/generate",
        headers=user_headers,
        json={"prompt": "should block free-riding", "model": "gpt-image-2"},
    )
    assert blocked.status_code == 402
    # User credits were NOT deducted when blocked
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 500


@pytest.mark.asyncio
async def test_adk_agent_image_and_lro_video_webhook_resume_range_and_cancel(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify end-to-end ADK generate_image, generate_video LRO pause -> APIMart webhook -> resume -> Video A2UI & Range."""
    app, client = app_client
    media_svc = app.state.media_service
    app.state.settings.image_gateway_base_url = "https://z.hubway.cc/v1"
    app.state.settings.image_gateway_api_key = "test-hubway-key"
    app.state.settings.video_gateway_base_url = "https://api.apimart.ai/v1"
    app.state.settings.video_gateway_api_key = "test-apimart-key"
    webhook_secret = "apimart-secret-2026"
    app.state.settings.apimart_webhook_secrets = [webhook_secret]

    app_data, app_headers, user_data, user_headers = await _setup_app_and_user(
        client, slug=f"lro-{uuid.uuid4().hex[:6]}", signup_credits=200
    )

    fake_png = b"\x89PNG\r\n\x1a\n" + b"IMAGEDATA" * 10
    fake_mp4 = b"0123456789ABCDEF" * 40

    async def _fake_img(**kwargs: Any) -> list[GeneratedImagePayload]:
        return [GeneratedImagePayload(data=fake_png, mime_type="image/png")]

    async def _fake_submit_video(**kwargs: Any) -> str:
        return "task_apimart_lro_001"

    async def _fake_download_video(*, url: str, **kwargs: Any) -> tuple[bytes, str]:
        return fake_mp4, "video/mp4"

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_img)
    monkeypatch.setattr(media_svc._video_gw, "submit_video", _fake_submit_video)
    monkeypatch.setattr(media_svc._video_gw, "download_video_bytes", _fake_download_video)

    # Create ADK Agent with generate_image, generate_video, and load_artifacts
    ag_resp = await client.post(
        "/v1/agents",
        headers=app_headers,
        json={
            "slug": "media-creator",
            "name": "Media Creator",
            "enabled_tools": ["generate_image", "generate_video", "load_artifacts"],
            "config": {"artifacts_enabled": True},
        },
    )
    assert ag_resp.status_code == 201, ag_resp.text
    agent_id = ag_resp.json()["id"]

    conv_resp = await client.post(
        "/v1/conversations",
        headers=user_headers,
        json={"agent_id": agent_id, "title": "Media Studio"},
    )
    assert conv_resp.status_code == 201, conv_resp.text
    conv_id = conv_resp.json()["id"]

    # 1. Agent generates an image -> saves Artifact + emits A2UI Image card + deducts 10 credits
    img_run = await client.post(
        f"/v1/conversations/{conv_id}/runs",
        headers=user_headers,
        json={"message": "Draw a neon robot [CALL_GEN_IMAGE: a neon robot]"},
    )
    assert img_run.status_code == 202, img_run.text
    img_run_id = img_run.json()["id"]

    for _ in range(40):
        st = (await client.get(f"/v1/runs/{img_run_id}", headers=user_headers)).json()
        if st["status"] == "completed":
            break
        await asyncio.sleep(0.05)
    assert st["status"] == "completed"

    sse_frames = parse_sse_frames(
        (await client.get(f"/v1/runs/{img_run_id}/events", headers=user_headers)).text
    )
    a2ui_events = [
        f["data"]
        for f in sse_frames
        if f["data"].get("type") == EventType.ACTIVITY_SNAPSHOT.value
        and f["data"].get("activityType") == "a2ui-surface"
    ]
    assert len(a2ui_events) >= 1
    img_comps = a2ui_events[0]["content"]["a2ui_operations"][1]["updateComponents"]["components"]
    img_node = next(c for c in img_comps if c["component"] == "Image")
    assert img_node["url"].startswith("/v1/media/artifacts/")

    # Signed media URL serves exact PNG bytes without Authorization header
    anon_img = await httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ).get(img_node["url"])
    assert anon_img.status_code == 200
    assert anon_img.content == fake_png
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 190

    # 2. Agent generates video via ADK LongRunningFunctionTool -> Run enters paused + progress card emitted
    vid_run = await client.post(
        f"/v1/conversations/{conv_id}/runs",
        headers=user_headers,
        json={"message": "Make a video [CALL_GEN_VIDEO: neon robot dancing]"},
    )
    assert vid_run.status_code == 202, vid_run.text
    vid_run_id = vid_run.json()["id"]

    for _ in range(40):
        vst = (await client.get(f"/v1/runs/{vid_run_id}", headers=user_headers)).json()
        if vst["status"] == "paused":
            break
        await asyncio.sleep(0.05)
    assert vst["status"] == "paused"
    assert vst["interrupt_payload"]["interrupts"][0]["reason"] == "long_running_tool"
    # 5s * 10 credits/s (768P) = 50 reserved -> 190 - 50 = 140
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 140

    vid_sse = parse_sse_frames(
        (await client.get(f"/v1/runs/{vid_run_id}/events", headers=user_headers)).text
    )
    prog_cards = [
        f["data"]
        for f in vid_sse
        if f["data"].get("type") == EventType.ACTIVITY_SNAPSHOT.value
        and f["data"].get("activityType") == "a2ui-surface"
    ]
    assert len(prog_cards) >= 1

    # 3. APIMart Webhook rejects bad signature (401)
    wh_payload = {
        "id": "task_apimart_lro_001",
        "status": "completed",
        "progress": 100,
        "cost": 0.05,
        "result": {"videos": [{"url": ["https://cdn.apimart.ai/demo.mp4"], "expires_at": 1893456000}]},
    }
    raw_wh = json.dumps(wh_payload).encode("utf-8")
    bad_wh = await client.post(
        "/v1/webhooks/media/apimart/callback",
        content=raw_wh,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": "deadbeef"},
    )
    assert bad_wh.status_code == 401

    # 4. Valid HMAC Webhook finalizes task, saves MP4 artifact, and resumes paused Run
    good_sig = hmac.new(webhook_secret.encode("utf-8"), raw_wh, hashlib.sha256).hexdigest()
    good_wh = await client.post(
        "/v1/webhooks/media/apimart/callback",
        content=raw_wh,
        headers={"Content-Type": "application/json", "X-Webhook-Signature": good_sig},
    )
    assert good_wh.status_code == 200, good_wh.text
    task_id = good_wh.json()["task_id"]

    # Wait for resumed Run to complete
    for _ in range(40):
        orig = (await client.get(f"/v1/runs/{vid_run_id}", headers=user_headers)).json()
        resumed_id = orig.get("resumed_by_run_id")
        if resumed_id:
            r_obj = (await client.get(f"/v1/runs/{resumed_id}", headers=user_headers)).json()
            if r_obj["status"] == "completed":
                break
        await asyncio.sleep(0.05)

    assert orig.get("resumed_by_run_id") is not None
    resumed_run_id = orig["resumed_by_run_id"]
    assert r_obj["status"] == "completed"
    assert r_obj["parent_run_id"] == vid_run_id

    resumed_sse = parse_sse_frames(
        (await client.get(f"/v1/runs/{resumed_run_id}/events", headers=user_headers)).text
    )
    final_cards = [
        f["data"]
        for f in resumed_sse
        if f["data"].get("type") == EventType.ACTIVITY_SNAPSHOT.value
        and f["data"].get("activityType") == "a2ui-surface"
    ]
    assert len(final_cards) >= 1
    vid_comps = final_cards[0]["content"]["a2ui_operations"][1]["updateComponents"]["components"]
    vid_node = next(c for c in vid_comps if c["component"] == "Video")

    # Signed MP4 URL supports HTTP 206 Range streaming
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as media_client:
        range_resp = await media_client.get(
            vid_node["url"], headers={"Range": "bytes=0-15"}
        )
        assert range_resp.status_code == 206
        assert range_resp.content == fake_mp4[:16]
        assert range_resp.headers["content-range"] == f"bytes 0-15/{len(fake_mp4)}"

    # 5. Lightweight REST video task + cancel refunds credits completely
    async def _fake_submit_video_2(**kwargs: Any) -> str:
        return "task_apimart_cancel_002"

    monkeypatch.setattr(media_svc._video_gw, "submit_video", _fake_submit_video_2)
    # Invalid MiniMax-H3-Lite resolution (1080P) rejected before charging
    bad_vid = await client.post(
        "/v1/media/videos/generate",
        headers=user_headers,
        json={"prompt": "test", "model": "MiniMax-H3-Lite", "resolution": "1080P", "duration": 5},
    )
    assert bad_vid.status_code == 400
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 140

    rest_vid = await client.post(
        "/v1/media/videos/generate",
        headers=user_headers,
        json={"prompt": "water ripples", "model": "MiniMax-H3-Lite", "resolution": "480P", "duration": 6},
    )
    assert rest_vid.status_code == 202, rest_vid.text
    cancel_tid = rest_vid.json()["task_id"]
    # 6s * 5 credits/s (480P) = 30 reserved -> 110 left
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 110

    cancel_resp = await client.post(f"/v1/media/tasks/{cancel_tid}/cancel", headers=user_headers)
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json()["status"] == "cancelled"
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 140

    # Verify ledger records exist
    ledger_resp = await client.get("/v1/users/me/credits/ledger", headers=user_headers)
    assert ledger_resp.status_code == 200
    entry_types = {e["entry_type"] for e in ledger_resp.json()}
    assert {"reserve", "commit", "refund"}.issubset(entry_types)
    assert task_id


@pytest.mark.asyncio
async def test_lro_video_sync_insufficient_credits_poller_fallback_and_first_frame_upload(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify LRO sync failure does not hang in paused, poller fallback finalizes task, and first_frame_artifact uploads."""
    app, client = app_client
    media_svc = app.state.media_service
    recovery_mgr = app.state.recovery_manager
    app.state.settings.image_gateway_base_url = "https://z.hubway.cc/v1"
    app.state.settings.image_gateway_api_key = "test-hubway-key"
    app.state.settings.video_gateway_base_url = "https://api.apimart.ai/v1"
    app.state.settings.video_gateway_api_key = "test-apimart-key"

    _, app_headers, user_data, user_headers = await _setup_app_and_user(
        client, slug=f"poll-{uuid.uuid4().hex[:6]}", signup_credits=10
    )

    ag_resp = await client.post(
        "/v1/agents",
        headers=app_headers,
        json={
            "slug": "poll-creator",
            "name": "Poll Creator",
            "enabled_tools": ["generate_image", "generate_video", "load_artifacts"],
            "config": {"artifacts_enabled": True},
        },
    )
    assert ag_resp.status_code == 201
    agent_id = ag_resp.json()["id"]
    conv_id = (
        await client.post(
            "/v1/conversations",
            headers=user_headers,
            json={"agent_id": agent_id, "title": "Poll Studio"},
        )
    ).json()["id"]

    # 1. User only has 10 credits, video needs 50 -> LRO tool fails synchronously and Run completes (NOT paused!)
    low_bal_run = await client.post(
        f"/v1/conversations/{conv_id}/runs",
        headers=user_headers,
        json={"message": "Make video [CALL_GEN_VIDEO: space ship]"},
    )
    assert low_bal_run.status_code == 202
    low_run_id = low_bal_run.json()["id"]
    for _ in range(40):
        st = (await client.get(f"/v1/runs/{low_run_id}", headers=user_headers)).json()
        if st["status"] in ("completed", "paused", "failed"):
            break
        await asyncio.sleep(0.05)
    assert st["status"] == "completed"
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 10

    # 2. Generate image via REST (consumes 10 credits), then topup 100 and trigger image-to-video with poller fallback
    async def _fake_img(**kwargs: Any) -> list[GeneratedImagePayload]:
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nFRAME0", mime_type="image/png")]

    captured_submit: dict[str, Any] = {}

    async def _fake_upload(**kwargs: Any) -> str:
        return "https://upload.apimart.ai/f/first_frame.png"

    async def _fake_submit(**kwargs: Any) -> str:
        captured_submit.update(kwargs)
        return "task_apimart_poll_003"

    async def _fake_query(*, task_id: str, **kwargs: Any) -> VideoTaskResult:
        return VideoTaskResult(
            upstream_task_id=task_id,
            status="completed",
            progress=100,
            video_urls=["https://cdn.apimart.ai/polled.mp4"],
            cost=0.04,
        )

    async def _fake_dl(*, url: str, **kwargs: Any) -> tuple[bytes, str]:
        return b"POLLED_MP4_BYTES", "video/mp4"

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_img)
    monkeypatch.setattr(media_svc._video_gw, "upload_image", _fake_upload)
    monkeypatch.setattr(media_svc._video_gw, "submit_video", _fake_submit)
    monkeypatch.setattr(media_svc._video_gw, "query_task", _fake_query)
    monkeypatch.setattr(media_svc._video_gw, "download_video_bytes", _fake_dl)

    img_res = (
        await client.post(
            "/v1/media/images/generate",
            headers=user_headers,
            json={"prompt": "robot frame", "conversation_id": conv_id},
        )
    )
    assert img_res.status_code == 200, img_res.text
    frame_filename = img_res.json()["filename"]
    frame_version = img_res.json()["version"]

    # Top up 100 credits
    await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_headers,
        json={"amount_credits": 100, "idempotency_key": "poll-topup-1"},
    )

    # Trigger image-to-video via lightweight REST endpoint using artifact first_frame
    i2v_resp = await client.post(
        "/v1/media/videos/generate",
        headers=user_headers,
        json={
            "prompt": "animate robot",
            "first_frame_artifact": frame_filename,
            "first_frame_version": frame_version,
            "conversation_id": conv_id,
            "resolution": "480P",
            "duration": 4,
        },
    )
    assert i2v_resp.status_code == 202, i2v_resp.text
    assert captured_submit["first_frame_image"] == "https://upload.apimart.ai/f/first_frame.png"
    polled_task_id = i2v_resp.json()["task_id"]

    # Background poller finalizes the task without any webhook call
    processed_ids = await recovery_mgr.sweep_media_tasks()
    assert uuid.UUID(polled_task_id) in processed_ids

    task_detail = (
        await client.get(f"/v1/media/tasks/{polled_task_id}?sync=false", headers=user_headers)
    ).json()
    assert task_detail["status"] == "completed"
    assert task_detail["media_url"].startswith("/v1/media/artifacts/")
    # 100 - (4 * 5 = 20) = 80 credits remaining
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 80


@pytest.mark.asyncio
async def test_user_credit_topup_blocks_double_charge_and_non_byok_settles_postpaid_app_wallet(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify deduct_from_app_wallet=True is rejected and non-BYOK media always deducts App wallet."""
    app, client = app_client
    media_svc = app.state.media_service
    app.state.settings.image_gateway_base_url = "https://z.hubway.cc/v1"
    app.state.settings.image_gateway_api_key = "test-hubway-key"

    app_data, app_headers, user_data, user_headers = await _setup_app_and_user(
        client,
        slug=f"nodbl-{uuid.uuid4().hex[:6]}",
        signup_credits=20,
        deduction_scope="user",
    )
    app_id = app_data["app_id"]

    # 1. Explicit deduct_from_app_wallet=True is rejected to prevent double charging
    bad_topup = await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_headers,
        json={"amount_credits": 50, "deduct_from_app_wallet": True},
    )
    assert bad_topup.status_code == 400

    # 2. Postpaid wallet (enforce_balance=False) must still be deducted on non-BYOK consumption
    await client.post(
        "/v1/billing/wallet/topup",
        headers=app_headers,
        json={"amount_micros": 50_000, "description": "Initial balance"},
    )
    await client.patch(
        "/v1/billing/wallet",
        headers=app_headers,
        json={"enforce_balance": False},
    )
    bal_before = (await client.get("/v1/billing/wallet", headers=app_headers)).json()["balance_micros"]

    async def _ok_img(**kwargs: Any) -> list[GeneratedImagePayload]:
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nPNG", mime_type="image/png")]

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _ok_img)

    gen = await client.post(
        "/v1/media/images/generate",
        headers=user_headers,
        json={"prompt": "postpaid settlement check", "model": "gpt-image-2"},
    )
    assert gen.status_code == 200, gen.text

    # User credits: 20 - 10 = 10
    assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 10
    # Shared wallet deducted by 10 * 1_000 = 10_000 micros
    w = (await client.get("/v1/billing/wallet", headers=app_headers)).json()
    assert w["balance_micros"] == bal_before - 10_000

    # 3. Under strict billing mode, missing developer wallet blocks media generation with 402
    async with app.state.db_manager.session(system=True) as sys_sess:
        await sys_sess.execute(
            text(
                "DELETE FROM developer_credit_wallets "
                "WHERE platform_user_id = (SELECT owner_user_id FROM apps WHERE id = :aid)"
            ),
            {"aid": app_id},
        )
    old_flag = app.state.settings.billing_require_verified_payment
    app.state.settings.billing_require_verified_payment = True
    try:
        blocked = await client.post(
            "/v1/media/images/generate",
            headers=user_headers,
            json={"prompt": "must block missing wallet", "model": "gpt-image-2"},
        )
        assert blocked.status_code == 402
        # User balance untouched
        assert (await client.get("/v1/users/me/credits", headers=user_headers)).json()["balance_credits"] == 10
    finally:
        app.state.settings.billing_require_verified_payment = old_flag


@pytest.mark.asyncio
async def test_app_scoped_private_media_models_gateways_byok_isolation_and_rls(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify App-private media models/bindings/pricing, hybrid RLS, strict BYOK-only routing, sync & LRO poll."""
    app, client = app_client
    media_svc = app.state.media_service
    recovery_mgr = app.state.recovery_manager
    app.state.settings.image_gateway_base_url = "https://platform-img.example.com/v1"
    app.state.settings.image_gateway_api_key = "platform-secret-img-key"
    app.state.settings.video_gateway_base_url = "https://platform-vid.example.com/v1"
    app.state.settings.video_gateway_api_key = "platform-secret-vid-key"
    app.state.settings.apimart_webhook_base_url = "https://platform-webhook.example.com"

    app_a, hdrs_a, user_a, user_hdrs_a = await _setup_app_and_user(
        client, slug=f"priv-a-{uuid.uuid4().hex[:6]}", signup_credits=100
    )
    app_b, hdrs_b, user_b, user_hdrs_b = await _setup_app_and_user(
        client, slug=f"priv-b-{uuid.uuid4().hex[:6]}", signup_credits=100
    )
    aid_a = uuid.UUID(app_a["app_id"])
    aid_b = uuid.UUID(app_b["app_id"])

    # Give App A an App wallet balance so we can verify BYOK does NOT deduct it
    await client.post(
        "/v1/billing/wallet/topup",
        headers=hdrs_a,
        json={"amount_micros": 100_000, "description": "App A starting balance"},
    )

    # 1. App A creates private image model, pricing override (5 credits), and private gateway binding
    m_resp = await client.post(
        "/v1/apps/media/models",
        headers=hdrs_a,
        json={
            "model_key": "flux-app-a",
            "modality": "image",
            "display_name": "Flux App A",
            "capabilities": {"max_n": 2},
        },
    )
    assert m_resp.status_code == 200, m_resp.text
    assert m_resp.json()["scope"] == "app"

    p_resp = await client.post(
        "/v1/apps/media/pricing",
        headers=hdrs_a,
        json={
            "model_key": "flux-app-a",
            "billing_mode": "per_image",
            "resolution": "*",
            "quality": "*",
            "credits_per_unit": 5,
        },
    )
    assert p_resp.status_code == 200, p_resp.text
    rule_a_id = p_resp.json()["id"]

    g_resp = await client.post(
        "/v1/apps/media/gateways",
        headers=hdrs_a,
        json={
            "model_key": "flux-app-a",
            "gateway_provider": "openai_images",
            "upstream_model_name": "flux-1.1-pro",
            "api_base": "https://relay-a.example.com/v1",
            "credential_provider": "my_flux_relay",
            "priority": 10,
        },
    )
    assert g_resp.status_code == 200, g_resp.text
    binding_a_id = g_resp.json()["id"]

    # Unsupported gateway provider is rejected
    bad_gw = await client.post(
        "/v1/apps/media/gateways",
        headers=hdrs_a,
        json={
            "model_key": "flux-app-a",
            "gateway_provider": "arbitrary_exec",
            "upstream_model_name": "x",
        },
    )
    assert bad_gw.status_code == 400

    # 2. Visibility & cross-tenant isolation
    a_catalog = (await client.get("/v1/media/models", headers=user_hdrs_a)).json()
    b_catalog = (await client.get("/v1/media/models", headers=user_hdrs_b)).json()
    assert any(m["model_key"] == "flux-app-a" and m["scope"] == "app" for m in a_catalog)
    assert not any(m["model_key"] == "flux-app-a" for m in b_catalog)

    # Platform global gateway api_base is masked for regular App callers
    a_gws = (await client.get("/v1/apps/media/gateways", headers=hdrs_a)).json()
    global_gw = next(g for g in a_gws if g["scope"] == "platform")
    assert global_gw["api_base"] is None
    priv_gw = next(g for g in a_gws if g["id"] == binding_a_id)
    assert priv_gw["api_base"] == "https://relay-a.example.com/v1"

    # App B cannot mutate/delete App A's private model, pricing, or binding
    assert (
        await client.patch(
            "/v1/apps/media/models/flux-app-a",
            headers=hdrs_b,
            json={"display_name": "Hijacked"},
        )
    ).status_code == 404
    assert (await client.delete("/v1/apps/media/models/flux-app-a", headers=hdrs_b)).status_code == 404
    assert (await client.delete(f"/v1/apps/media/pricing/{rule_a_id}", headers=hdrs_b)).status_code == 404
    assert (await client.delete(f"/v1/apps/media/gateways/{binding_a_id}", headers=hdrs_b)).status_code == 404

    # Database-level hybrid RLS verification
    from sqlalchemy.exc import DBAPIError

    async with app.state.db_manager.session(app_id=aid_b) as sess_b:
        seen_keys = (
            await sess_b.scalars(text("SELECT model_key FROM media_models"))
        ).all()
        assert "flux-app-a" not in seen_keys
    with pytest.raises(DBAPIError, match="row-level security policy|行级安全策略"):
        async with app.state.db_manager.session(app_id=aid_b) as sess_b:
            await sess_b.execute(
                text(
                    "INSERT INTO media_models (id, app_id, model_key, modality, display_name) "
                    "VALUES (:id, NULL, 'evil-global', 'image', 'Evil')"
                ),
                {"id": uuid.uuid4()},
            )

    # 3. Anti-free-riding: private binding MUST fail if BYOK credential is missing (no platform fallback)
    no_byok = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs_a,
        json={"prompt": "should fail without byok", "model": "flux-app-a"},
    )
    assert no_byok.status_code == 400
    assert "BYOK" in no_byok.text

    # Configure App A BYOK credential with allowed_models restriction first -> blocked
    await client.post(
        "/v1/credentials",
        headers=hdrs_a,
        json={
            "provider": "my_flux_relay",
            "api_key": "sk-app-a-flux-secret",
            "api_base": "https://relay-a.example.com/v1",
            "allowed_models": ["some-other-model"],
        },
    )
    denied_model = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs_a,
        json={"prompt": "blocked by allowed_models", "model": "flux-app-a"},
    )
    assert denied_model.status_code == 403

    # Update allowed_models to include flux-app-a -> succeeds using App A's key, App wallet untouched
    await client.post(
        "/v1/credentials",
        headers=hdrs_a,
        json={
            "provider": "my_flux_relay",
            "api_key": "sk-app-a-flux-secret",
            "api_base": "https://relay-a.example.com/v1",
            "allowed_models": ["flux-app-a"],
        },
    )
    captured_img: dict[str, Any] = {}

    async def _fake_priv_img(**kwargs: Any) -> list[GeneratedImagePayload]:
        captured_img.update(kwargs)
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nPNG", mime_type="image/png")]

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_priv_img)

    ok_img = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs_a,
        json={"prompt": "hello flux", "model": "flux-app-a"},
    )
    assert ok_img.status_code == 200, ok_img.text
    assert captured_img["api_base"] == "https://relay-a.example.com/v1"
    assert captured_img["api_key"] == "sk-app-a-flux-secret"
    assert captured_img["model"] == "flux-1.1-pro"
    assert ok_img.json()["credits_charged"] == 5
    # End-user wallet charged 5 credits (100 -> 95), Developer shared wallet untouched (1_000_000 trial + 100_000 topup)
    assert (await client.get("/v1/users/me/credits", headers=user_hdrs_a)).json()["balance_credits"] == 95
    assert (await client.get("/v1/billing/wallet", headers=hdrs_a)).json()["balance_micros"] == 1_100_000

    # 4. App-scoped OpenAI image model sync refuses without BYOK and never uses platform key
    no_sync_key = await client.post(
        "/v1/apps/media/gateways/sync-openai-models",
        headers=hdrs_b,
        json={"credential_provider": "openai_images", "register_missing": True},
    )
    assert no_sync_key.status_code == 400

    captured_sync: dict[str, Any] = {}

    async def _fake_list_models(**kwargs: Any) -> list[dict[str, Any]]:
        captured_sync.update(kwargs)
        return [{"id": "relay-img-v1", "display_name": "Relay Img V1"}]

    monkeypatch.setattr(media_svc._image_gw, "list_models", _fake_list_models)
    sync_ok = await client.post(
        "/v1/apps/media/gateways/sync-openai-models",
        headers=hdrs_a,
        json={
            "credential_provider": "my_flux_relay",
            "register_missing": True,
            "default_credits_per_image": 7,
        },
    )
    assert sync_ok.status_code == 200, sync_ok.text
    assert captured_sync["api_key"] == "sk-app-a-flux-secret"
    assert sync_ok.json()["registered_models"] == ["relay-img-v1"]
    assert not any(
        m["model_key"] == "relay-img-v1"
        for m in (await client.get("/v1/media/models", headers=user_hdrs_b)).json()
    )

    # 5. App-private video binding + BYOK does NOT send platform webhook and polls with App A key
    await client.post(
        "/v1/credentials",
        headers=hdrs_a,
        json={
            "provider": "my_vid_gw",
            "api_key": "sk-app-a-video-secret",
            "api_base": "https://vid-a.example.com/v1",
        },
    )
    await client.post(
        "/v1/apps/media/models",
        headers=hdrs_a,
        json={
            "model_key": "vid-app-a",
            "modality": "video",
            "display_name": "Video App A",
            "capabilities": {"resolutions": ["480P"], "min_duration": 4, "max_duration": 8},
        },
    )
    await client.post(
        "/v1/apps/media/pricing",
        headers=hdrs_a,
        json={
            "model_key": "vid-app-a",
            "billing_mode": "per_second",
            "resolution": "480P",
            "quality": "*",
            "credits_per_unit": 2,
        },
    )
    await client.post(
        "/v1/apps/media/gateways",
        headers=hdrs_a,
        json={
            "model_key": "vid-app-a",
            "gateway_provider": "apimart_video",
            "upstream_model_name": "MiniMax-H3-Lite",
            "credential_provider": "my_vid_gw",
            "api_base": "https://vid-a.example.com/v1",
        },
    )
    captured_vid_submit: dict[str, Any] = {}
    captured_vid_poll: dict[str, Any] = {}

    async def _fake_vid_submit(**kwargs: Any) -> str:
        captured_vid_submit.update(kwargs)
        return "upstream_byok_vid_01"

    async def _fake_vid_query(**kwargs: Any) -> VideoTaskResult:
        captured_vid_poll.update(kwargs)
        return VideoTaskResult(
            upstream_task_id="upstream_byok_vid_01",
            status="completed",
            progress=100,
            video_urls=["https://cdn-a.example.com/out.mp4"],
        )

    async def _fake_vid_dl(*, url: str, **kwargs: Any) -> tuple[bytes, str]:
        return b"MP4DATA" * 10, "video/mp4"

    monkeypatch.setattr(media_svc._video_gw, "submit_video", _fake_vid_submit)
    monkeypatch.setattr(media_svc._video_gw, "query_task", _fake_vid_query)
    monkeypatch.setattr(media_svc._video_gw, "download_video_bytes", _fake_vid_dl)

    vid_resp = await client.post(
        "/v1/media/videos/generate",
        headers=user_hdrs_a,
        json={"prompt": "byok video", "model": "vid-app-a", "duration": 4, "resolution": "480P"},
    )
    assert vid_resp.status_code == 202, vid_resp.text
    assert captured_vid_submit["api_key"] == "sk-app-a-video-secret"
    assert captured_vid_submit["api_base"] == "https://vid-a.example.com/v1"
    assert captured_vid_submit["webhook_base_url"] is None

    task_id = uuid.UUID(vid_resp.json()["task_id"])
    processed = await recovery_mgr.sweep_media_tasks()
    assert task_id in processed
    assert captured_vid_poll["api_key"] == "sk-app-a-video-secret"
    assert captured_vid_poll["api_base"] == "https://vid-a.example.com/v1"
    assert (await client.get("/v1/billing/wallet", headers=hdrs_a)).json()["balance_micros"] == 1_100_000
    assert (await client.get("/v1/users/me/credits", headers=user_hdrs_a)).json()["balance_credits"] == 87


@pytest.mark.asyncio
async def test_openai_images_auto_detects_async_task_polling_and_adapter_config(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify openai_images auto-polls task_id responses and enforces safe adapter_config paths."""
    from saas_agent.media_engine.providers import OpenAIImagesGateway, apply_adapter_config, validate_adapter_config

    app, client = app_client
    app_a, hdrs_a, _, user_hdrs_a = await _setup_app_and_user(
        client, slug=f"img-async-{uuid.uuid4().hex[:6]}", signup_credits=50
    )

    # Pure unit checks for adapter_config transformation and SSRF path rejection
    transformed = apply_adapter_config(
        {"model": "flux-3-video", "duration": 5, "resolution": "720P", "watermark": False},
        {
            "field_map": {"duration": "seconds"},
            "value_map": {"resolution": {"720P": "hd", "1080P": "fhd"}},
            "omit_fields": ["watermark"],
            "static_fields": {"generate_audio": True},
        },
    )
    assert transformed == {
        "model": "flux-3-video",
        "seconds": 5,
        "resolution": "hd",
        "generate_audio": True,
    }
    with pytest.raises(Exception):
        validate_adapter_config({"submit_path": "https://evil.example.com/steal"})
    with pytest.raises(Exception):
        validate_adapter_config({"poll_path": "/tasks/../../etc/passwd"})

    # Reject unsafe adapter_config via API
    await client.post(
        "/v1/apps/media/models",
        headers=hdrs_a,
        json={"model_key": "async-img-m", "modality": "image", "display_name": "Async Img"},
    )
    bad_cfg = await client.post(
        "/v1/apps/media/gateways",
        headers=hdrs_a,
        json={
            "model_key": "async-img-m",
            "gateway_provider": "openai_images",
            "upstream_model_name": "gpt-image-2",
            "adapter_config": {"submit_path": "http://169.254.169.254/latest/meta-data"},
        },
    )
    assert bad_cfg.status_code == 400

    # Mock httpx.AsyncClient to simulate APIMart-style async image generation returning task_id -> poll -> PNG
    calls: list[tuple[str, str, Any]] = []

    class _FakeResp:
        def __init__(self, status_code: int, json_body: Any = None, content: bytes = b"", headers: dict[str, str] | None = None):
            self.status_code = status_code
            self._json = json_body
            self.content = content
            self.headers = headers or {}
            self.text = json.dumps(json_body) if json_body is not None else ""

        def json(self) -> Any:
            return self._json

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: Any = None, json: Any = None, **kwargs: Any) -> _FakeResp:
            calls.append(("POST", url, json))
            return _FakeResp(200, {"data": [{"task_id": "img_task_99", "status": "submitted"}]})

        async def get(self, url: str, headers: Any = None, **kwargs: Any) -> _FakeResp:
            calls.append(("GET", url, None))
            if url.endswith("/tasks/img_task_99"):
                return _FakeResp(
                    200,
                    {
                        "data": {
                            "id": "img_task_99",
                            "status": "completed",
                            "result": {"images": [{"url": "https://cdn.example.com/res.png"}]},
                        }
                    },
                )
            return _FakeResp(200, content=b"\x89PNG\r\n\x1a\nASYNC", headers={"content-type": "image/png"})

    monkeypatch.setattr("saas_agent.media_engine.providers.httpx.AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr("saas_agent.media_engine.providers.async_validate_remote_url", lambda u, allow_private=False: asyncio.sleep(0, result=u))

    items = await OpenAIImagesGateway().generate_image(
        api_base="https://api.example.com/v1",
        api_key="sk-async-img",
        model="gpt-image-2",
        prompt="a sunset cat",
        size="16:9",
        adapter_config={"static_fields": {"resolution": "2k"}},
        poll_interval=0.05,
        allow_private=True,
    )
    assert len(items) == 1
    assert items[0].data == b"\x89PNG\r\n\x1a\nASYNC"
    assert calls[0][0] == "POST" and calls[0][1].endswith("/images/generations")
    assert calls[0][2]["resolution"] == "2k"
    assert calls[1][0] == "GET" and calls[1][1].endswith("/tasks/img_task_99")


@pytest.mark.asyncio
async def test_declarative_video_adapters_openai_async_and_openai_videos_and_probe(
    app_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify non-MiniMax capabilities, openai_videos standard flow, and zero-cost protocol probe."""
    app, client = app_client
    media_svc = app.state.media_service
    recovery_mgr = app.state.recovery_manager

    _, hdrs_a, _, user_hdrs_a = await _setup_app_and_user(
        client, slug=f"vid-std-{uuid.uuid4().hex[:6]}", signup_credits=100
    )

    # 1. Zero-cost protocol probe detects POST /videos/generations (400) vs /videos (404)
    await client.post(
        "/v1/credentials",
        headers=hdrs_a,
        json={
            "provider": "my_probe_relay",
            "api_key": "sk-probe-1234",
            "api_base": "https://unknown-relay.example.com/v1",
        },
    )

    class _ProbeResp:
        def __init__(self, status_code: int, json_body: Any = None):
            self.status_code = status_code
            self.is_success = 200 <= status_code < 300
            self._json = json_body

        def json(self) -> Any:
            return self._json

    class _ProbeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_ProbeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, headers: Any = None, **kwargs: Any) -> _ProbeResp:
            return _ProbeResp(200, {"data": [{"id": "flux-3-video"}, {"id": "veo3.1-fast"}]})

        async def post(self, url: str, headers: Any = None, json: Any = None, **kwargs: Any) -> _ProbeResp:
            assert json == {}  # Must stay zero-cost empty validation payload
            if url.endswith("/videos/generations"):
                return _ProbeResp(400, {"error": "prompt required"})
            return _ProbeResp(404, {"error": "not found"})

    monkeypatch.setattr("saas_agent.media_engine.providers.httpx.AsyncClient", _ProbeClient)
    monkeypatch.setattr("saas_agent.media_engine.providers.async_validate_remote_url", lambda u, allow_private=False: asyncio.sleep(0, result=u))

    probe_res = await client.post(
        "/v1/apps/media/gateways/probe",
        headers=hdrs_a,
        json={"credential_provider": "my_probe_relay", "modality": "video"},
    )
    assert probe_res.status_code == 200, probe_res.text
    pdata = probe_res.json()
    assert pdata["recommended_video_provider"] == "openai_async_videos"
    assert pdata["recommended_image_provider"] == "openai_images"
    assert "flux-3-video" in pdata["discovered_models"]

    # 2. Non-MiniMax video model using capabilities (hd/fhd, discrete durations) + adapter_config
    await client.post(
        "/v1/apps/media/models",
        headers=hdrs_a,
        json={
            "model_key": "flux-3-custom",
            "modality": "video",
            "display_name": "Flux 3 Custom",
            "capabilities": {"resolutions": ["hd", "fhd"], "durations": [5, 10], "aspect_ratios": ["16:9"]},
        },
    )
    await client.post(
        "/v1/apps/media/pricing",
        headers=hdrs_a,
        json={
            "model_key": "flux-3-custom",
            "billing_mode": "per_second",
            "resolution": "hd",
            "quality": "*",
            "credits_per_unit": 2,
        },
    )
    await client.post(
        "/v1/apps/media/gateways",
        headers=hdrs_a,
        json={
            "model_key": "flux-3-custom",
            "gateway_provider": "openai_async_videos",
            "upstream_model_name": "flux-3-video",
            "credential_provider": "my_probe_relay",
            "adapter_config": {"omit_fields": ["watermark"], "static_fields": {"generate_audio": True}},
        },
    )
    captured_flux: dict[str, Any] = {}

    async def _fake_flux_submit(**kwargs: Any) -> str:
        captured_flux.update(kwargs)
        return "flux_vid_01"

    monkeypatch.setattr(media_svc._video_gw, "submit_video", _fake_flux_submit)
    # Invalid discrete duration=7 rejected by capabilities
    bad_dur = await client.post(
        "/v1/media/videos/generate",
        headers=user_hdrs_a,
        json={"prompt": "test", "model": "flux-3-custom", "duration": 7, "resolution": "hd"},
    )
    assert bad_dur.status_code == 400
    ok_flux = await client.post(
        "/v1/media/videos/generate",
        headers=user_hdrs_a,
        json={"prompt": "ocean waves", "model": "flux-3-custom", "duration": 5, "resolution": "hd"},
    )
    assert ok_flux.status_code == 202, ok_flux.text
    assert captured_flux["adapter_config"] == {
        "omit_fields": ["watermark"],
        "static_fields": {"generate_audio": True},
    }

    # 3. Standard OpenAI Videos API (/v1/videos -> /v1/videos/{id} -> /v1/videos/{id}/content with Bearer)
    await client.post(
        "/v1/credentials",
        headers=hdrs_a,
        json={
            "provider": "openai_videos",
            "api_key": "sk-oai-vid-secret",
            "api_base": "https://api.openai.com/v1",
        },
    )
    await client.post(
        "/v1/apps/media/models",
        headers=hdrs_a,
        json={
            "model_key": "sora-2",
            "modality": "video",
            "display_name": "Sora 2",
            "capabilities": {"resolutions": ["720P", "1080P"], "durations": [4, 8]},
        },
    )
    await client.post(
        "/v1/apps/media/pricing",
        headers=hdrs_a,
        json={
            "model_key": "sora-2",
            "billing_mode": "per_second",
            "resolution": "720P",
            "quality": "*",
            "credits_per_unit": 3,
        },
    )
    await client.post(
        "/v1/apps/media/gateways",
        headers=hdrs_a,
        json={
            "model_key": "sora-2",
            "gateway_provider": "openai_videos",
            "upstream_model_name": "sora-2",
            "credential_provider": "openai_videos",
        },
    )
    oai_calls: list[tuple[str, str, Any]] = []

    class _OAIVidClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_OAIVidClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: Any = None, json: Any = None, **kwargs: Any) -> Any:
            oai_calls.append(("POST", url, json))
            return type("R", (), {"status_code": 200, "text": "", "json": lambda self: {"id": "vid_oai_42", "status": "queued"}})()

        async def get(self, url: str, headers: Any = None, **kwargs: Any) -> Any:
            oai_calls.append(("GET", url, headers))
            if url.endswith("/videos/vid_oai_42/content"):
                return type("R", (), {"status_code": 200, "text": "", "content": b"OAIMP4" * 5, "headers": {"content-type": "video/mp4"}})()
            return type("R", (), {"status_code": 200, "text": "", "json": lambda self: {"id": "vid_oai_42", "status": "completed", "progress": 100}})()

    monkeypatch.setattr("saas_agent.media_engine.providers.httpx.AsyncClient", _OAIVidClient)
    oai_sub = await client.post(
        "/v1/media/videos/generate",
        headers=user_hdrs_a,
        json={"prompt": "tokyo rain", "model": "sora-2", "duration": 4, "resolution": "720P"},
    )
    assert oai_sub.status_code == 202, oai_sub.text
    assert oai_calls[0][1] == "https://api.openai.com/v1/videos"
    assert oai_calls[0][2]["seconds"] == "4"
    assert oai_calls[0][2]["size"] == "1280x720"

    tid = uuid.UUID(oai_sub.json()["task_id"])
    polled = await recovery_mgr.sweep_media_tasks()
    assert tid in polled
    dl_call = next(c for c in oai_calls if c[1].endswith("/videos/vid_oai_42/content"))
    assert dl_call[2]["Authorization"] == "Bearer sk-oai-vid-secret"


@pytest.mark.asyncio
async def test_probe_media_gateway_formats_empty_timeout_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify probe_media_gateway populates non-empty error and error_type on empty httpx timeouts."""
    from saas_agent.media_engine.providers import probe_media_gateway

    async def _allow_url(url: str, allow_private: bool = False) -> str:
        return url

    class _TimeoutClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_TimeoutClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, headers: Any = None, **kwargs: Any) -> Any:
            raise httpx.ConnectTimeout("")

        async def post(self, url: str, headers: Any = None, json: Any = None, **kwargs: Any) -> Any:
            raise httpx.ConnectTimeout("")

    monkeypatch.setattr("saas_agent.media_engine.providers.async_validate_remote_url", _allow_url)
    monkeypatch.setattr("saas_agent.media_engine.providers.httpx.AsyncClient", _TimeoutClient)

    result = await probe_media_gateway(
        api_base="https://gateway.example.test/v1",
        api_key="sk-media-timeout-test",
        modality="all",
        timeout=6.0,
    )
    assert result["ok"] is False
    for key in ("models", "openai_async_videos", "openai_videos"):
        probe = result["probes"][key]
        assert probe["error_type"] == "ConnectTimeout"
        assert "ConnectTimeout" in probe["error"]
        assert "6s" in probe["error"]


@pytest.mark.asyncio
async def test_platform_image_and_video_failover_model_map_cooldown_and_sticky_polling(
    app_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify platform image/video failover, model_map, Redis cooldown, safety non-failover, and sticky video polling."""
    app, client = app_client
    media_svc = app.state.media_service
    settings = app.state.settings

    settings.image_gateway_base_url = "https://img-primary.test/v1"
    settings.image_gateway_api_key = "sk-img-primary"
    settings.image_gateway_fallbacks = [
        {
            "id": "img-fb-a",
            "name": "Image Fallback A",
            "gateway_provider": "openai_images",
            "api_base": "https://img-backup.test/v1",
            "api_key": "sk-img-backup-secret",
            "priority": 200,
            "enabled": True,
            "model_map": {"gpt-image-2": "flux-mapped-image"},
            "adapter_config": {},
        }
    ]
    settings.video_gateway_base_url = "https://vid-primary.test/v1"
    settings.video_gateway_api_key = "sk-vid-primary"
    settings.apimart_webhook_base_url = "https://agent.example.test"
    settings.video_gateway_fallbacks = [
        {
            "id": "vid-fb-a",
            "name": "Video Fallback A",
            "gateway_provider": "openai_videos",
            "api_base": "https://vid-backup.test/v1",
            "api_key": "sk-vid-backup-secret",
            "priority": 200,
            "enabled": True,
            "model_map": {"MiniMax-H3-Lite": "sora-mapped-vid"},
            "adapter_config": {},
        }
    ]
    settings.media_gateway_cooldown_seconds = 120
    await media_svc.reset_gateway_health()

    # Bootstrap app + user + credits
    create_app = await client.post(
        "/v1/apps",
        json={"slug": f"media-fo-{uuid.uuid4().hex[:6]}", "name": "Media Failover App"},
    )
    assert create_app.status_code == 201, create_app.text
    app_data = create_app.json()
    app_hdrs = {"X-API-Key": app_data["api_key"]}
    user_resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=app_hdrs,
        json={"external_sub": f"u-fo-{uuid.uuid4().hex[:6]}", "display_name": "Failover User"},
    )
    assert user_resp.status_code == 200, user_resp.text
    user_data = user_resp.json()
    user_hdrs = {"Authorization": f"Bearer {user_data['access_token']}"}
    topup = await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_hdrs,
        json={"amount_credits": 500},
    )
    assert topup.status_code == 200, topup.text

    # --- 1. Image failover with model_map + Redis cooldown ---
    img_calls: list[tuple[str, str, str]] = []
    primary_should_fail = True

    async def _fake_img_gen(*, api_base: str, api_key: str, model: str, **kwargs):
        img_calls.append((api_base, api_key, model))
        if api_base == "https://img-primary.test/v1" and primary_should_fail:
            raise DomainError("Image generation failed (503): Upstream service temporarily unavailable")
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nOK", mime_type="image/png")]

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_img_gen)

    r1 = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs,
        json={"prompt": "mountain dawn", "model": "gpt-image-2"},
    )
    assert r1.status_code == 200, r1.text
    # Attempted primary first, then backup with mapped model name
    assert img_calls == [
        ("https://img-primary.test/v1", "sk-img-primary", "gpt-image-2"),
        ("https://img-backup.test/v1", "sk-img-backup-secret", "flux-mapped-image"),
    ]

    # Second call skips cooled-down primary and hits backup directly
    img_calls.clear()
    r2 = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs,
        json={"prompt": "ocean sunset", "model": "gpt-image-2"},
    )
    assert r2.status_code == 200, r2.text
    assert img_calls == [
        ("https://img-backup.test/v1", "sk-img-backup-secret", "flux-mapped-image"),
    ]

    # Reset health restores primary ordering
    await media_svc.reset_gateway_health(channel_id="platform_primary:image")
    primary_should_fail = False
    img_calls.clear()
    r3 = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs,
        json={"prompt": "forest mist", "model": "gpt-image-2"},
    )
    assert r3.status_code == 200, r3.text
    assert img_calls == [
        ("https://img-primary.test/v1", "sk-img-primary", "gpt-image-2"),
    ]

    # Content safety rejection does NOT fail over and refunds credits
    credits_before_mod = (await client.get("/v1/users/me/credits", headers=user_hdrs)).json()["balance_credits"]
    mod_calls: list[str] = []

    async def _mod_fail(*, api_base: str, **kwargs):
        mod_calls.append(api_base)
        raise DomainError("Image generation failed (400): content_policy_violation rejected by safety system")

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _mod_fail)
    r_mod = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs,
        json={"prompt": "blocked prompt", "model": "gpt-image-2"},
    )
    assert r_mod.status_code == 400
    assert mod_calls == ["https://img-primary.test/v1"]
    credits_after_mod = (await client.get("/v1/users/me/credits", headers=user_hdrs)).json()["balance_credits"]
    assert credits_after_mod == credits_before_mod

    # --- 2. Video failover across protocol families + sticky polling ---
    vid_submit_calls: list[tuple[str, str, str, Optional[str]]] = []
    vid_poll_calls: list[tuple[str, str, str]] = []
    vid_dl_calls: list[tuple[str, Optional[str], Optional[str]]] = []

    async def _fake_async_submit(*, api_base: str, api_key: str, model: str, webhook_base_url=None, **kwargs):
        vid_submit_calls.append((api_base, api_key, model, webhook_base_url))
        raise DomainError("Async video submission failed (502): bad gateway")

    async def _fake_oai_submit(*, api_base: str, api_key: str, model: str, **kwargs):
        vid_submit_calls.append((api_base, api_key, model, None))
        return "vid_fb_999"

    async def _fake_oai_query(*, api_base: str, api_key: str, task_id: str, **kwargs):
        vid_poll_calls.append((api_base, api_key, task_id))
        return VideoTaskResult(
            upstream_task_id=task_id,
            status="completed",
            progress=100,
            video_urls=[f"{api_base}/videos/{task_id}/content"],
        )

    async def _fake_oai_dl(*, url: str, api_key=None, api_base=None, **kwargs):
        vid_dl_calls.append((url, api_key, api_base))
        return b"FAKE_MP4_BACKUP", "video/mp4"

    monkeypatch.setattr(media_svc._video_gw, "submit_video", _fake_async_submit)
    monkeypatch.setattr(media_svc._openai_video_gw, "submit_video", _fake_oai_submit)
    monkeypatch.setattr(media_svc._openai_video_gw, "query_task", _fake_oai_query)
    monkeypatch.setattr(media_svc._openai_video_gw, "download_video_bytes", _fake_oai_dl)

    v_resp = await client.post(
        "/v1/media/videos/generate",
        headers=user_hdrs,
        json={"prompt": "city timelapse", "model": "MiniMax-H3-Lite", "duration": 5, "resolution": "768P"},
    )
    assert v_resp.status_code == 202, v_resp.text
    v_task_id = uuid.UUID(v_resp.json()["task_id"])
    assert vid_submit_calls == [
        ("https://vid-primary.test/v1", "sk-vid-primary", "MiniMax-H3-Lite", "https://agent.example.test/v1/webhooks/media/apimart"),
        ("https://vid-backup.test/v1", "sk-vid-backup-secret", "sora-mapped-vid", None),
    ]

    # Verify sticky route metadata persisted WITHOUT api_key
    async with app.state.db_manager.session(system=True) as sys_sess:
        v_row = await sys_sess.scalar(
            select(MediaGenerationTaskModel).where(MediaGenerationTaskModel.id == v_task_id)
        )
        assert v_row is not None
        assert v_row.gateway_provider == "openai_videos"
        assert v_row.upstream_model_name == "sora-mapped-vid"
        route_meta = v_row.request_specs.get("gateway_route") or {}
        assert route_meta["source"] == "platform_fallback"
        assert route_meta["fallback_id"] == "vid-fb-a"
        assert "api_key" not in route_meta
        assert "sk-vid-backup-secret" not in str(v_row.request_specs)

    # Polling hits winning backup gateway (NOT primary) and downloads with backup key
    finalized = await media_svc.sync_and_finalize_video_task(task_id=v_task_id)
    assert finalized.status == MediaTaskStatus.COMPLETED.value
    assert vid_poll_calls == [("https://vid-backup.test/v1", "sk-vid-backup-secret", "vid_fb_999")]
    assert vid_dl_calls == [
        ("https://vid-backup.test/v1/videos/vid_fb_999/content", "sk-vid-backup-secret", "https://vid-backup.test/v1")
    ]

    # --- 3. All gateways in cooldown still attempt failover and recover ---
    await media_svc._record_gateway_failure("platform_primary:image", "503 primary down")
    await media_svc._record_gateway_failure("platform_fallback:img-fb-a", "503 backup down")
    primary_should_fail = False
    img_calls.clear()
    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_img_gen)
    r_all_cd = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs,
        json={"prompt": "recovery test", "model": "gpt-image-2"},
    )
    assert r_all_cd.status_code == 200, r_all_cd.text
    assert len(img_calls) == 1
    health_after = await media_svc.get_channels_health(["platform_primary:image", "platform_fallback:img-fb-a"])
    # The gateway that succeeded is cleared back to healthy
    assert any(h["status"] == "healthy" for h in health_after.values())


@pytest.mark.asyncio
async def test_app_private_multi_gateway_failover_and_health_reset(
    app_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify lifted unique index allows multiple App-private bindings for same model & provider with failover."""
    app, client = app_client
    media_svc = app.state.media_service
    app.state.settings.media_gateway_cooldown_seconds = 90
    await media_svc.reset_gateway_health()

    create_app = await client.post(
        "/v1/apps",
        json={"slug": f"app-fo-{uuid.uuid4().hex[:6]}", "name": "App Failover"},
    )
    assert create_app.status_code == 201, create_app.text
    app_data = create_app.json()
    app_hdrs = {"X-API-Key": app_data["api_key"]}
    user_resp = await client.post(
        "/v1/apps/users/exchange-token",
        headers=app_hdrs,
        json={"external_sub": f"u-appfo-{uuid.uuid4().hex[:6]}", "display_name": "User"},
    )
    user_data = user_resp.json()
    user_hdrs = {"Authorization": f"Bearer {user_data['access_token']}"}
    await client.post(
        f"/v1/apps/users/{user_data['id']}/credits/topup",
        headers=app_hdrs,
        json={"amount_credits": 200},
    )

    # Configure two BYOK credentials
    c1 = await client.post(
        "/v1/credentials",
        headers=app_hdrs,
        json={"provider": "img_gw_1", "api_key": "sk-byok-1", "api_base": "https://byok1.test/v1"},
    )
    assert c1.status_code in (200, 201), c1.text
    c2 = await client.post(
        "/v1/credentials",
        headers=app_hdrs,
        json={"provider": "img_gw_2", "api_key": "sk-byok-2", "api_base": "https://byok2.test/v1"},
    )
    assert c2.status_code in (200, 201), c2.text

    # Bind TWO openai_images gateways for identical (model_key, gateway_provider, upstream_model_name)
    b1 = await client.post(
        "/v1/apps/media/gateways",
        headers=app_hdrs,
        json={
            "model_key": "gpt-image-2",
            "gateway_provider": "openai_images",
            "upstream_model_name": "gpt-image-2",
            "api_base": "https://byok1.test/v1",
            "credential_provider": "img_gw_1",
            "priority": 100,
        },
    )
    assert b1.status_code == 200, b1.text
    b1_id = b1.json()["id"]

    b2 = await client.post(
        "/v1/apps/media/gateways",
        headers=app_hdrs,
        json={
            "model_key": "gpt-image-2",
            "gateway_provider": "openai_images",
            "upstream_model_name": "gpt-image-2",
            "api_base": "https://byok2.test/v1",
            "credential_provider": "img_gw_2",
            "priority": 200,
        },
    )
    assert b2.status_code == 200, b2.text
    b2_id = b2.json()["id"]
    assert b1_id != b2_id

    calls: list[tuple[str, str]] = []

    async def _fake_byok_img(*, api_base: str, api_key: str, **kwargs):
        calls.append((api_base, api_key))
        if api_base == "https://byok1.test/v1":
            raise DomainError("Image generation failed (503): primary byok down")
        return [GeneratedImagePayload(data=b"\x89PNG\r\n\x1a\nBYOK2", mime_type="image/png")]

    monkeypatch.setattr(media_svc._image_gw, "generate_image", _fake_byok_img)

    resp = await client.post(
        "/v1/media/images/generate",
        headers=user_hdrs,
        json={"prompt": "app private failover", "model": "gpt-image-2"},
    )
    assert resp.status_code == 200, resp.text
    assert calls == [
        ("https://byok1.test/v1", "sk-byok-1"),
        ("https://byok2.test/v1", "sk-byok-2"),
    ]

    # Listing gateways exposes cooldown health on b1, reset endpoint clears it
    list_gws = await client.get("/v1/apps/media/gateways?scope=app", headers=app_hdrs)
    assert list_gws.status_code == 200, list_gws.text
    by_id = {g["id"]: g for g in list_gws.json()}
    assert by_id[b1_id]["health"]["status"] == "cooldown"
    assert by_id[b2_id]["health"]["status"] == "healthy"

    rst = await client.post(f"/v1/apps/media/gateways/{b1_id}/reset-health", headers=app_hdrs)
    assert rst.status_code == 200, rst.text
    assert rst.json()["health"]["status"] == "healthy"




