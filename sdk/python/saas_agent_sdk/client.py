"""Official Python SDK for Universal AI Agent Server."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator, Callable
import hashlib
import hmac
import json
from typing import Any, Optional
from urllib.parse import quote
import uuid

import httpx

from saas_agent_sdk.auth import (
    AuthCoordinator,
    InMemoryTokenStore,
    RuntimeAuthOptions,
    TokenSession,
    TokenStore,
)
from saas_agent_sdk.errors import SaasAgentApiError
from saas_agent_sdk.protocol.agui import AguiSseFrame, JsonObject, RunAgentInput
from saas_agent_sdk.runtime.reducer import RunUiState
from saas_agent_sdk.runtime.run_controller import (
    InMemoryRunCheckpointStore,
    ResiliencePolicy,
    ResilientRunController,
    RunCheckpointStore,
)
from saas_agent_sdk.transport.http_client import SaasAgentHttpClient
from saas_agent_sdk.transport.websocket import ConversationWebSocketClient


def verify_webhook_signature(
    *,
    secret: str,
    signature_header: str,
    timestamp_header: str | int,
    raw_body: bytes,
) -> bool:
    """Verify `X-SaasAgent-Signature` (`t=...,v1=...`) HMAC-SHA256 webhook signature."""
    signed_content = f"{int(timestamp_header)}.".encode("utf-8") + raw_body
    expected_mac = hmac.new(
        secret.encode("utf-8"), signed_content, hashlib.sha256
    ).hexdigest()
    expected = f"t={int(timestamp_header)},v1={expected_mac}"
    return hmac.compare_digest(signature_header.strip(), expected)


def _encode_path_segments(path_value: str) -> str:
    """URL-encode each `/`-separated segment without escaping the path separators."""
    return "/".join(quote(seg, safe="") for seg in path_value.split("/"))


class _AuthAPI:
    def __init__(self, http: SaasAgentHttpClient, coordinator: AuthCoordinator) -> None:
        self._http = http
        self._coordinator = coordinator

    async def refresh(
        self, refresh_token: str, *, expires_in_minutes: Optional[int] = None
    ) -> TokenSession:
        payload: dict[str, Any] = {"refresh_token": refresh_token}
        if expires_in_minutes is not None:
            payload["expires_in_minutes"] = expires_in_minutes
        data = await self._http.post_unauthenticated_json("/v1/auth/refresh", payload)
        session = TokenSession.from_dict(data)
        await self._coordinator.set_session(session)
        return session

    async def logout(
        self, *, refresh_token: Optional[str] = None, revoke_all: bool = False
    ) -> None:
        existing = await self._coordinator.get_session()
        rt = refresh_token if refresh_token is not None else (existing.refresh_token if existing else None)
        try:
            await self._http.post_json(
                "/v1/auth/logout",
                {"refresh_token": rt, "revoke_all": revoke_all},
            )
        except Exception:
            pass
        await self._coordinator.clear_session()

    async def create_ws_ticket(self) -> dict[str, Any]:
        return await self._http.post_json("/v1/auth/ws-ticket", {})


class _UsersAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def get_my_profile(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/users/me")

    async def update_my_profile(
        self, *, display_name: Optional[str] = None, email: Optional[str] = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if display_name is not None:
            body["display_name"] = display_name
        if email is not None:
            body["email"] = email
        return await self._http.patch_json("/v1/users/me", body)

    async def get_my_usage_summary(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/users/me/usage")

    async def list_my_usage_records(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/users/me/usage/records", params={"limit": limit})

    async def issue_my_token(
        self, *, expires_in_minutes: Optional[int] = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if expires_in_minutes is not None:
            body["expires_in_minutes"] = expires_in_minutes
        return await self._http.post_json("/v1/users/me/token", body)

    async def get_my_credits(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/users/me/credits")

    async def get_my_credit_ledger(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/users/me/credits/ledger", params={"limit": limit})


class _AppsAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def get_my_app(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/apps/me")

    async def list_bound_agents(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/apps/me/agents")

    async def list_models(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/models")

    async def get_agent_capabilities(self, agent_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/agents/{agent_id}/agui/capabilities")

    async def get_agent_catalog(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/agents/catalog")

    async def list_agent_presets(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/agents/presets")

    async def export_blueprint(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/apps/me/blueprint")

    async def apply_blueprint(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/apps/me/blueprint/apply", payload)

    async def list_a2ui_catalogs(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/a2ui/catalogs")

    async def get_a2ui_catalog(self, catalog_kind: str, *, version: str = "1.0") -> dict[str, Any]:
        return await self._http.get_json(
            f"/v1/a2ui/catalogs/{catalog_kind}", params={"version": version}
        )

    async def trigger_agent(
        self,
        agent_id: str,
        payload: dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return await self._http.post_json(f"/v1/agents/{agent_id}/trigger", payload, headers=headers)

    # Server-side app management helpers (require App API Key with `app:manage` scope)
    async def create_user(
        self,
        *,
        external_sub: str,
        display_name: str,
        email: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"external_sub": external_sub, "display_name": display_name}
        if email is not None:
            body["email"] = email
        return await self._http.post_json("/v1/apps/users", body)

    async def list_users(
        self,
        *,
        status: Optional[str] = None,
        external_sub: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            "/v1/apps/users",
            params={
                "status": status,
                "external_sub": external_sub,
                "q": q,
                "limit": limit,
                "offset": offset,
            },
        )

    async def get_user(self, user_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/apps/users/{user_id}")

    async def update_user(
        self,
        user_id: str,
        *,
        display_name: Optional[str] = None,
        email: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if display_name is not None:
            body["display_name"] = display_name
        if email is not None:
            body["email"] = email
        if status is not None:
            body["status"] = status
        return await self._http.patch_json(f"/v1/apps/users/{user_id}", body)

    async def delete_user(self, user_id: str) -> None:
        await self._http.delete(f"/v1/apps/users/{user_id}")

    async def exchange_user_token(
        self,
        *,
        external_sub: str,
        create_if_missing: bool = True,
        display_name: Optional[str] = None,
        email: Optional[str] = None,
        expires_in_minutes: Optional[int] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "external_sub": external_sub,
            "create_if_missing": create_if_missing,
        }
        if display_name is not None:
            body["display_name"] = display_name
        if email is not None:
            body["email"] = email
        if expires_in_minutes is not None:
            body["expires_in_minutes"] = expires_in_minutes
        return await self._http.post_json("/v1/apps/users/exchange-token", body)

    async def issue_user_token(
        self, user_id: str, *, expires_in_minutes: Optional[int] = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if expires_in_minutes is not None:
            body["expires_in_minutes"] = expires_in_minutes
        return await self._http.post_json(f"/v1/apps/users/{user_id}/token", body)

    async def create_api_key(
        self,
        *,
        name: str,
        scopes: Optional[list[str]] = None,
        default_user_id: Optional[str] = None,
        expires_at: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name}
        if scopes is not None:
            body["scopes"] = scopes
        if default_user_id is not None:
            body["default_user_id"] = default_user_id
        if expires_at is not None:
            body["expires_at"] = expires_at
        return await self._http.post_json("/v1/apps/api-keys", body)

    async def list_api_keys(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/apps/api-keys")

    async def revoke_api_key(self, key_id: str) -> None:
        await self._http.delete(f"/v1/apps/api-keys/{key_id}")

    async def rotate_api_key(
        self, key_id: str, *, expires_at: Optional[str] = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if expires_at is not None:
            body["expires_at"] = expires_at
        return await self._http.post_json(f"/v1/apps/api-keys/{key_id}/rotate", body)

    async def topup_user_credits(
        self,
        user_id: str,
        *,
        amount_credits: int,
        description: str = "Top-up",
        idempotency_key: Optional[str] = None,
        reference_id: Optional[str] = None,
        deduct_from_app_wallet: Optional[bool] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"amount_credits": amount_credits, "description": description}
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
        if reference_id is not None:
            body["reference_id"] = reference_id
        if deduct_from_app_wallet is not None:
            body["deduct_from_app_wallet"] = deduct_from_app_wallet
        return await self._http.post_json(f"/v1/apps/users/{user_id}/credits/topup", body)

    async def get_user_credits(self, user_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/apps/users/{user_id}/credits")

    async def get_user_credit_ledger(
        self, user_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            f"/v1/apps/users/{user_id}/credits/ledger", params={"limit": limit}
        )


class _AgentsAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def list(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/agents")

    async def get(self, agent_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/agents/{agent_id}")

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/agents", payload)

    async def update(self, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.patch_json(f"/v1/agents/{agent_id}", payload)

    async def delete(self, agent_id: str) -> None:
        await self._http.delete(f"/v1/agents/{agent_id}")

    async def publish(self, agent_id: str, *, changelog: Optional[str] = None) -> dict[str, Any]:
        return await self._http.post_json(
            f"/v1/agents/{agent_id}/publish",
            {"changelog": changelog} if changelog else {},
        )

    async def list_versions(self, agent_id: str) -> list[dict[str, Any]]:
        return await self._http.get_json(f"/v1/agents/{agent_id}/versions")

    async def list_presets(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/agents/presets")

    async def get_catalog(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/agents/catalog")

    async def get_capabilities(self, agent_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/agents/{agent_id}/capabilities")

    async def evaluate(self, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json(f"/v1/agents/{agent_id}/evaluate", payload)

    async def optimize(self, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json(f"/v1/agents/{agent_id}/optimize", payload)


class _ConversationsAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def create(
        self,
        *,
        agent_id: str,
        title: str = "New Conversation",
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return await self._http.post_json(
            "/v1/conversations",
            {"agent_id": agent_id, "title": title, "metadata": metadata or {}},
        )

    async def list(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/conversations")

    async def get(self, conversation_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/conversations/{conversation_id}")

    async def update(
        self,
        conversation_id: str,
        *,
        title: Optional[str] = None,
        status: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if status is not None:
            body["status"] = status
        if metadata is not None:
            body["metadata"] = metadata
        return await self._http.patch_json(f"/v1/conversations/{conversation_id}", body)

    async def delete(self, conversation_id: str) -> None:
        await self._http.delete(f"/v1/conversations/{conversation_id}")

    async def get_messages(self, conversation_id: str) -> list[dict[str, Any]]:
        return await self._http.get_json(f"/v1/conversations/{conversation_id}/messages")

    async def get_state(self, conversation_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/conversations/{conversation_id}/state")

    async def rotate_session(self, conversation_id: str) -> dict[str, Any]:
        return await self._http.post_json(f"/v1/conversations/{conversation_id}/rotate-session", {})

    async def rewind(
        self, conversation_id: str, *, rewind_before_invocation_id: str
    ) -> dict[str, Any]:
        return await self._http.post_json(
            f"/v1/conversations/{conversation_id}/rewind",
            {"rewind_before_invocation_id": rewind_before_invocation_id},
        )

    async def list_adk_sessions(self, conversation_id: str) -> list[dict[str, Any]]:
        return await self._http.get_json(f"/v1/conversations/{conversation_id}/adk-sessions")

    async def save_artifact(
        self,
        conversation_id: str,
        *,
        filename: str,
        mime_type: str = "text/plain",
        content_text: Optional[str] = None,
        content_base64: Optional[str] = None,
        scope: str = "session",
        custom_metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "filename": filename,
            "mime_type": mime_type,
            "scope": scope,
        }
        if content_text is not None:
            body["content_text"] = content_text
        if content_base64 is not None:
            body["content_base64"] = content_base64
        if custom_metadata is not None:
            body["custom_metadata"] = custom_metadata
        return await self._http.post_json(
            f"/v1/conversations/{conversation_id}/artifacts", body
        )

    async def list_artifacts(self, conversation_id: str) -> list[str]:
        return await self._http.get_json(f"/v1/conversations/{conversation_id}/artifacts")

    async def list_artifact_versions(
        self, conversation_id: str, filename: str
    ) -> list[dict[str, Any]]:
        encoded = _encode_path_segments(filename)
        return await self._http.get_json(
            f"/v1/conversations/{conversation_id}/artifacts/{encoded}/versions"
        )

    async def get_artifact(
        self,
        conversation_id: str,
        filename: str,
        *,
        version: Optional[int] = None,
    ) -> dict[str, Any]:
        encoded = _encode_path_segments(filename)
        return await self._http.get_json(
            f"/v1/conversations/{conversation_id}/artifacts/{encoded}",
            params={"version": version},
        )

    async def delete_artifact(self, conversation_id: str, filename: str) -> None:
        encoded = _encode_path_segments(filename)
        await self._http.delete(
            f"/v1/conversations/{conversation_id}/artifacts/{encoded}"
        )


class _RunsAPI:
    def __init__(self, http: SaasAgentHttpClient, controller: ResilientRunController) -> None:
        self._http = http
        self._controller = controller

    async def create(
        self,
        conversation_id: str,
        *,
        message: Optional[str] = None,
        state: Optional[dict[str, Any]] = None,
        agui_input: Optional[RunAgentInput | dict[str, Any]] = None,
        forwarded_props: Optional[dict[str, Any]] = None,
        file_ids: Optional[list[str]] = None,
        auto_resume_on_crash: bool = False,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        body = _build_create_run_body(
            message=message,
            state=state,
            agui_input=agui_input,
            forwarded_props=forwarded_props,
            file_ids=file_ids,
            auto_resume_on_crash=auto_resume_on_crash,
        )
        key = idempotency_key if idempotency_key is not None else str(uuid.uuid4())
        headers = {"Idempotency-Key": key} if key else None
        return await self._http.post_json(
            f"/v1/conversations/{conversation_id}/runs",
            body,
            params={"stream": "false"},
            headers=headers,
        )

    async def list(
        self,
        *,
        conversation_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        path = f"/v1/conversations/{conversation_id}/runs" if conversation_id else "/v1/runs"
        return await self._http.get_json(
            path, params={"status": status, "limit": limit, "offset": offset}
        )

    async def get(self, run_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/runs/{run_id}")

    async def get_events_history(
        self, run_id: str, *, after_seq: int = 0
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            f"/v1/runs/{run_id}/events/history", params={"after_seq": after_seq}
        )

    async def get_steps(self, run_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/runs/{run_id}/steps")

    async def cancel(self, run_id: str) -> dict[str, Any]:
        return await self._http.post_json(f"/v1/runs/{run_id}/cancel", {})

    async def resume(
        self,
        run_id: str,
        *,
        confirmed: bool = True,
        payload: Optional[dict[str, Any]] = None,
        interrupt_id: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        status: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"confirmed": confirmed, "payload": payload or {}}
        if interrupt_id is not None:
            body["interrupt_id"] = interrupt_id
        if tool_call_id is not None:
            body["tool_call_id"] = tool_call_id
        if status is not None:
            body["status"] = status
        key = idempotency_key if idempotency_key is not None else str(uuid.uuid4())
        headers = {"Idempotency-Key": key} if key else None
        return await self._http.post_json(f"/v1/runs/{run_id}/resume", body, headers=headers)

    def stream_events_raw(
        self, run_id: str, *, after_seq: int = 0
    ) -> AsyncIterator[AguiSseFrame]:
        return self._http.stream_sse(
            f"/v1/runs/{run_id}/events",
            method="GET",
            params={"after_seq": after_seq},
            headers={"Last-Event-ID": str(after_seq)},
        )

    def send_message_and_stream(
        self,
        conversation_id: str,
        *,
        message: Optional[str] = None,
        state: Optional[dict[str, Any]] = None,
        agui_input: Optional[RunAgentInput | dict[str, Any]] = None,
        forwarded_props: Optional[dict[str, Any]] = None,
        file_ids: Optional[list[str]] = None,
        auto_resume_on_crash: bool = False,
        idempotency_key: Optional[str] = None,
        local_turn_id: Optional[str] = None,
    ) -> AsyncIterator[AguiSseFrame]:
        body = _build_create_run_body(
            message=message,
            state=state,
            agui_input=agui_input,
            forwarded_props=forwarded_props,
            file_ids=file_ids,
            auto_resume_on_crash=auto_resume_on_crash,
        )
        return self._controller.send_message_and_stream(
            conversation_id,
            body,
            local_turn_id=local_turn_id,
            idempotency_key=idempotency_key,
        )

    def stream_with_reconnect(
        self, run_id: str, *, after_seq: int = 0
    ) -> AsyncIterator[AguiSseFrame]:
        return self._controller.stream_run_with_reconnect(run_id, after_seq=after_seq)

    def follow_run_chain(
        self, run_id: str, *, after_seq: int = 0
    ) -> AsyncIterator[AguiSseFrame]:
        return self._controller.follow_run_chain(run_id, after_seq=after_seq)

    def resume_and_stream(
        self,
        paused_run_id: str,
        *,
        confirmed: bool = True,
        payload: Optional[dict[str, Any]] = None,
        interrupt_id: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        status: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> AsyncIterator[AguiSseFrame]:
        body: dict[str, Any] = {"confirmed": confirmed, "payload": payload or {}}
        if interrupt_id is not None:
            body["interrupt_id"] = interrupt_id
        if tool_call_id is not None:
            body["tool_call_id"] = tool_call_id
        if status is not None:
            body["status"] = status
        return self._controller.resume_run_and_stream(
            paused_run_id, body, idempotency_key=idempotency_key
        )

    def observe_ui_state(
        self,
        frames: AsyncIterable[AguiSseFrame],
        *,
        initial_state: Optional[RunUiState] = None,
    ) -> AsyncIterator[RunUiState]:
        return self._controller.observe_reduced_state(frames, initial_state=initial_state)

    async def reconcile_pending(
        self, *, conversation_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        return await self._controller.reconcile_pending_runs(conversation_id=conversation_id)


class _FilesAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def upload(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
        purpose: str = "attachment",
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        meta_json = json.dumps(metadata, ensure_ascii=False) if metadata is not None else None
        return await self._http.post_multipart_file(
            "/v1/files",
            filename=filename,
            content=content,
            content_type=content_type,
            purpose=purpose,
            metadata_json=meta_json,
        )

    async def list(
        self,
        *,
        purpose: Optional[str] = None,
        user_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            "/v1/files",
            params={"purpose": purpose, "user_id": user_id, "limit": limit, "offset": offset},
        )

    async def get_metadata(self, file_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/files/{file_id}")

    async def download_bytes(self, file_id: str) -> bytes:
        return await self._http.download_bytes(f"/v1/files/{file_id}/content")

    async def delete(self, file_id: str) -> None:
        await self._http.delete(f"/v1/files/{file_id}")


class _MediaAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def list_models(self, *, modality: Optional[str] = None) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/media/models", params={"modality": modality})

    async def generate_images(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/media/images/generate", payload)

    async def generate_video(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/media/videos/generate", payload)

    async def get_task(self, task_id: str, *, sync: bool = True) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/media/tasks/{task_id}", params={"sync": sync})

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return await self._http.post_json(f"/v1/media/tasks/{task_id}/cancel", {})


class _MemoriesAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def upsert(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/memories", payload)

    async def list(
        self, *, category: Optional[str] = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            "/v1/memories", params={"category": category, "limit": limit}
        )

    async def search(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        return await self._http.post_json("/v1/memories/search", payload)

    async def merge(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/memories/merge", payload)

    async def update(self, memory_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.put_json(f"/v1/memories/{memory_id}", payload)

    async def delete(self, memory_id: str) -> None:
        await self._http.delete(f"/v1/memories/{memory_id}")

    async def get_profile(self) -> dict[str, Any]:
        return await self._http.get_json("/v1/memories/profile")

    async def update_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.put_json("/v1/memories/profile", payload)

    async def run_dream_review(
        self, payload: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        return await self._http.post_json("/v1/memories/dream-review", payload or {})


class _KnowledgeAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def create(
        self,
        *,
        name: str,
        description: Optional[str] = None,
        chunk_size: Optional[int] = None,
        chunk_overlap: Optional[int] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "description": description}
        if chunk_size is not None:
            body["chunk_size"] = chunk_size
        if chunk_overlap is not None:
            body["chunk_overlap"] = chunk_overlap
        return await self._http.post_json("/v1/knowledge-bases", body)

    async def list(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        return await self._http.get_json(
            "/v1/knowledge-bases", params={"limit": limit, "offset": offset}
        )

    async def get(self, kb_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/knowledge-bases/{kb_id}")

    async def update(self, kb_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.patch_json(f"/v1/knowledge-bases/{kb_id}", payload)

    async def delete(self, kb_id: str) -> None:
        await self._http.delete(f"/v1/knowledge-bases/{kb_id}")

    async def reindex(
        self,
        kb_id: str,
        *,
        async_ingest: bool = True,
        contextual_enrichment: Optional[bool] = None,
    ) -> dict[str, Any]:
        return await self._http.post_json(
            f"/v1/knowledge-bases/{kb_id}/reindex",
            {},
            params={
                "async_ingest": async_ingest,
                "contextual_enrichment": contextual_enrichment,
            },
        )

    async def ingest_document(
        self,
        *,
        kb_id: str,
        title: Optional[str] = None,
        content: Optional[str] = None,
        source_type: str = "text",
        source_file_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        async_ingest: bool = False,
        deduplicate: bool = True,
        contextual_enrichment: bool = False,
        visibility: str = "app",
        reject_unsafe: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "title": title,
            "content": content,
            "source_type": source_type,
            "source_file_id": source_file_id,
            "async_ingest": async_ingest,
            "deduplicate": deduplicate,
            "contextual_enrichment": contextual_enrichment,
            "visibility": visibility,
            "reject_unsafe": reject_unsafe,
        }
        if metadata is not None:
            body["metadata"] = metadata
        return await self._http.post_json(f"/v1/knowledge-bases/{kb_id}/documents", body)

    async def list_documents(
        self, kb_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            f"/v1/knowledge-bases/{kb_id}/documents",
            params={"limit": limit, "offset": offset},
        )

    async def get_document(self, kb_id: str, document_id: str) -> dict[str, Any]:
        return await self._http.get_json(
            f"/v1/knowledge-bases/{kb_id}/documents/{document_id}"
        )

    async def update_document(
        self, kb_id: str, document_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._http.patch_json(
            f"/v1/knowledge-bases/{kb_id}/documents/{document_id}", payload
        )

    async def reindex_document(
        self,
        kb_id: str,
        document_id: str,
        *,
        async_ingest: bool = False,
        contextual_enrichment: Optional[bool] = None,
    ) -> dict[str, Any]:
        return await self._http.post_json(
            f"/v1/knowledge-bases/{kb_id}/documents/{document_id}/reindex",
            {},
            params={
                "async_ingest": async_ingest,
                "contextual_enrichment": contextual_enrichment,
            },
        )

    async def delete_document(self, kb_id: str, document_id: str) -> None:
        await self._http.delete(
            f"/v1/knowledge-bases/{kb_id}/documents/{document_id}"
        )

    async def search(
        self,
        kb_id: str,
        query: str,
        *,
        top_k: int = 5,
        filters: Optional[dict[str, Any]] = None,
        fusion_mode: Optional[str] = None,
        rrf_k: Optional[int] = None,
        expand_neighbors: Optional[bool] = None,
        score_threshold: Optional[float] = None,
        rerank: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"query": query, "top_k": top_k}
        if filters is not None:
            body["filters"] = filters
        if fusion_mode is not None:
            body["fusion_mode"] = fusion_mode
        if rrf_k is not None:
            body["rrf_k"] = rrf_k
        if expand_neighbors is not None:
            body["expand_neighbors"] = expand_neighbors
        if score_threshold is not None:
            body["score_threshold"] = score_threshold
        if rerank is not None:
            body["rerank"] = rerank
        return await self._http.post_json(f"/v1/knowledge-bases/{kb_id}/search", body)

    async def search_multi(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/knowledge-bases/search", payload)

    async def list_document_chunks(
        self,
        kb_id: str,
        document_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            f"/v1/knowledge-bases/{kb_id}/documents/{document_id}/chunks",
            params={"limit": limit, "offset": offset},
        )


class _RoutinesAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/routines", payload)

    async def list(
        self,
        *,
        user_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            "/v1/routines", params={"user_id": user_id, "status": status, "limit": limit}
        )

    async def get(self, routine_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/routines/{routine_id}")

    async def update(self, routine_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.patch_json(f"/v1/routines/{routine_id}", payload)

    async def delete(self, routine_id: str) -> None:
        await self._http.delete(f"/v1/routines/{routine_id}")

    async def trigger_now(self, routine_id: str) -> dict[str, Any]:
        return await self._http.post_json(f"/v1/routines/{routine_id}/trigger", {})


class _ToolsAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/tools", payload)

    async def list(
        self,
        *,
        kind: Optional[str] = None,
        is_enabled: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            "/v1/tools", params={"kind": kind, "is_enabled": is_enabled}
        )

    async def get(self, tool_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/tools/{tool_id}")

    async def update(self, tool_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.patch_json(f"/v1/tools/{tool_id}", payload)

    async def delete(self, tool_id: str) -> None:
        await self._http.delete(f"/v1/tools/{tool_id}")

    async def list_builtin_skills(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/tools/skills/builtin")

    async def get_builtin_skill(self, builtin_name: str) -> dict[str, Any]:
        return await self._http.get_json(
            f"/v1/tools/skills/builtin/{quote(builtin_name, safe='')}"
        )

    async def parse_skill_zip(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str = "application/zip",
    ) -> dict[str, Any]:
        return await self._http.post_multipart(
            "/v1/tools/skills/parse",
            files={"file": (filename, content, content_type)},
        )

    async def upload_skill_zip(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str = "application/zip",
        slug: Optional[str] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        is_enabled: bool = True,
    ) -> dict[str, Any]:
        form: dict[str, Any] = {"is_enabled": "true" if is_enabled else "false"}
        if slug is not None:
            form["slug"] = slug
        if name is not None:
            form["name"] = name
        if description is not None:
            form["description"] = description
        return await self._http.post_multipart(
            "/v1/tools/skills/upload",
            files={"file": (filename, content, content_type)},
            data=form,
        )

    async def discover_mcp(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/tools/mcp/discover", payload)

    async def preview_openapi(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/tools/openapi/preview", payload)


class _SandboxesAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def list(
        self,
        *,
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            "/v1/sandboxes",
            params={
                "user_id": user_id,
                "conversation_id": conversation_id,
                "status": status,
                "limit": limit,
                "offset": offset,
            },
        )

    async def get(self, sandbox_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/sandboxes/{sandbox_id}")

    async def renew(
        self, sandbox_id: str, *, ttl_seconds: Optional[int] = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if ttl_seconds is not None:
            body["ttl_seconds"] = ttl_seconds
        return await self._http.post_json(f"/v1/sandboxes/{sandbox_id}/renew", body)

    async def delete(self, sandbox_id: str) -> None:
        await self._http.delete(f"/v1/sandboxes/{sandbox_id}")

    async def list_audit_logs(
        self, sandbox_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            f"/v1/sandboxes/{sandbox_id}/audit-logs",
            params={"limit": limit, "offset": offset},
        )


class _WebhooksAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.post_json("/v1/webhooks", payload)

    async def list(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/webhooks")

    async def get(self, webhook_id: str) -> dict[str, Any]:
        return await self._http.get_json(f"/v1/webhooks/{webhook_id}")

    async def update(self, webhook_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._http.patch_json(f"/v1/webhooks/{webhook_id}", payload)

    async def delete(self, webhook_id: str) -> None:
        await self._http.delete(f"/v1/webhooks/{webhook_id}")

    async def list_deliveries(
        self, webhook_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        return await self._http.get_json(
            f"/v1/webhooks/{webhook_id}/deliveries",
            params={"limit": limit, "offset": offset},
        )

    async def test(self, webhook_id: str) -> dict[str, Any]:
        return await self._http.post_json(f"/v1/webhooks/{webhook_id}/test", {})


class _UserCredentialsAPI:
    def __init__(self, http: SaasAgentHttpClient) -> None:
        self._http = http

    async def list(self) -> list[dict[str, Any]]:
        return await self._http.get_json("/v1/user-credentials")

    async def upsert(
        self, credential_key: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._http.put_json(
            f"/v1/user-credentials/{quote(credential_key, safe='')}", payload
        )

    async def delete(self, credential_key: str) -> None:
        await self._http.delete(
            f"/v1/user-credentials/{quote(credential_key, safe='')}"
        )


def _build_create_run_body(
    *,
    message: Optional[str] = None,
    state: Optional[dict[str, Any]] = None,
    agui_input: Optional[RunAgentInput | dict[str, Any]] = None,
    forwarded_props: Optional[dict[str, Any]] = None,
    file_ids: Optional[list[str]] = None,
    auto_resume_on_crash: bool = False,
) -> dict[str, Any]:
    body: dict[str, Any] = {"auto_resume_on_crash": auto_resume_on_crash}
    if message is not None:
        body["message"] = message
    if state is not None:
        body["state"] = state
    if agui_input is not None:
        body["agui_input"] = (
            agui_input.to_wire_dict() if isinstance(agui_input, RunAgentInput) else agui_input
        )
    if forwarded_props is not None:
        body["forwarded_props"] = forwarded_props
    if file_ids:
        body["file_ids"] = list(file_ids)
    return body


class SaasAgentAsyncClient:
    """Typed async client with full parity across REST, AG-UI 1.0 SSE, A2UI, and WebSocket/Live BIDI."""

    def __init__(
        self,
        base_url: str,
        *,
        token: Optional[str] = None,
        platform_admin_key: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: float = 30.0,
        token_store: Optional[TokenStore] = None,
        checkpoint_store: Optional[RunCheckpointStore] = None,
        auth_options: Optional[RuntimeAuthOptions] = None,
        resilience_policy: Optional[ResiliencePolicy] = None,
        ws_connect: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._ws_connect = ws_connect
        initial_session = TokenSession(access_token=token) if token else None
        self.token_store: TokenStore = token_store or InMemoryTokenStore(initial_session)
        self.checkpoint_store: RunCheckpointStore = (
            checkpoint_store or InMemoryRunCheckpointStore()
        )

        http_ref: Optional[SaasAgentHttpClient] = None

        async def _refresh_fn(refresh_token: str) -> TokenSession:
            assert http_ref is not None
            data = await http_ref.post_unauthenticated_json(
                "/v1/auth/refresh", {"refresh_token": refresh_token}
            )
            return TokenSession.from_dict(data)

        self.auth_coordinator = AuthCoordinator(
            self.token_store,
            _refresh_fn,
            options=auth_options,
        )
        self.http_client = SaasAgentHttpClient(
            base_url=self._base_url,
            auth_coordinator=self.auth_coordinator,
            auth_options=auth_options,
            platform_admin_key=platform_admin_key,
            transport=transport,
            timeout=timeout,
        )
        http_ref = self.http_client
        self.run_controller = ResilientRunController(
            http_client=self.http_client,
            checkpoint_store=self.checkpoint_store,
            policy=resilience_policy,
        )

        self.auth = _AuthAPI(self.http_client, self.auth_coordinator)
        self.users = _UsersAPI(self.http_client)
        self.apps = _AppsAPI(self.http_client)
        self.agents = _AgentsAPI(self.http_client)
        self.conversations = _ConversationsAPI(self.http_client)
        self.runs = _RunsAPI(self.http_client, self.run_controller)
        self.files = _FilesAPI(self.http_client)
        self.media = _MediaAPI(self.http_client)
        self.memories = _MemoriesAPI(self.http_client)
        self.knowledge = _KnowledgeAPI(self.http_client)
        self.routines = _RoutinesAPI(self.http_client)
        self.tools = _ToolsAPI(self.http_client)
        self.sandboxes = _SandboxesAPI(self.http_client)
        self.webhooks = _WebhooksAPI(self.http_client)
        self.user_credentials = _UserCredentialsAPI(self.http_client)

    async def __aenter__(self) -> SaasAgentAsyncClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await self.http_client.close()

    def set_token(self, token: Optional[str]) -> None:
        """Legacy helper updating the static bearer token immediately for InMemoryTokenStore."""
        if isinstance(self.token_store, InMemoryTokenStore):
            if token:
                self.token_store.save_session(TokenSession(access_token=token))
            else:
                self.token_store.clear()
            return
        if token:
            self.token_store.save_session(TokenSession(access_token=token))
        else:
            self.token_store.clear()

    async def set_token_session(self, session: TokenSession) -> None:
        await self.auth_coordinator.set_session(session)

    async def clear_token_session(self) -> None:
        await self.auth_coordinator.clear_session()

    def resolve_media_url(self, path_or_url: str) -> str:
        trimmed = path_or_url.strip()
        if trimmed.startswith(("http://", "https://")):
            return trimmed
        normalized = trimmed if trimmed.startswith("/") else f"/{trimmed}"
        return f"{self.http_client.base_url}{normalized}"

    def open_websocket(self, conversation_id: str) -> ConversationWebSocketClient:
        return ConversationWebSocketClient(
            self.http_client,
            conversation_id,
            ws_connect=self._ws_connect,
        )

    # --- Legacy Top-Level Methods (100% Backward Compatible) ---

    async def get_platform_auth_config(self) -> dict[str, Any]:
        return await self.http_client.get_json("/v1/platform/auth/config")

    async def register_platform_user(
        self,
        *,
        email: str,
        password: str,
        display_name: str,
        turnstile_token: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "email": email,
            "password": password,
            "display_name": display_name,
        }
        if turnstile_token is not None:
            body["turnstile_token"] = turnstile_token
        return await self.http_client.post_json("/v1/platform/auth/register", body)

    async def login_platform_user(self, *, email: str, password: str) -> dict[str, Any]:
        return await self.http_client.post_json(
            "/v1/platform/auth/login",
            {"email": email, "password": password},
        )

    async def get_dashboard_overview(self, *, days: int = 30) -> dict[str, Any]:
        return await self.http_client.get_json(
            "/v1/platform/dashboard/overview", params={"days": days}
        )

    async def create_app(
        self,
        *,
        slug: str,
        name: str,
        rpm_limit: int = 60,
        tpm_limit: int = 100_000,
        max_concurrent_runs: Optional[int] = None,
        monthly_budget_micros: Optional[int] = None,
        initial_balance_micros: Optional[int] = None,
        enforce_balance: Optional[bool] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "slug": slug,
            "name": name,
            "rpm_limit": rpm_limit,
            "tpm_limit": tpm_limit,
        }
        if max_concurrent_runs is not None:
            body["max_concurrent_runs"] = max_concurrent_runs
        if monthly_budget_micros is not None:
            body["monthly_budget_micros"] = monthly_budget_micros
        if initial_balance_micros is not None:
            body["initial_balance_micros"] = initial_balance_micros
        if enforce_balance is not None:
            body["enforce_balance"] = enforce_balance
        return await self.http_client.post_json("/v1/apps", body)

    async def list_apps(self) -> list[dict[str, Any]]:
        return await self.http_client.get_json("/v1/apps")

    async def create_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.http_client.post_json("/v1/agents", payload)

    async def publish_agent(
        self, agent_id: str, changelog: Optional[str] = None
    ) -> dict[str, Any]:
        return await self.http_client.post_json(
            f"/v1/agents/{agent_id}/publish",
            {"changelog": changelog} if changelog else {},
        )

    async def create_conversation(
        self, *, agent_id: str, title: Optional[str] = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"agent_id": agent_id}
        if title is not None:
            body["title"] = title
        return await self.http_client.post_json("/v1/conversations", body)

    async def start_run(
        self,
        *,
        conversation_id: str,
        message: Optional[str] = None,
        state: Optional[dict[str, Any]] = None,
        agui_input: Optional[RunAgentInput | dict[str, Any]] = None,
        forwarded_props: Optional[dict[str, Any]] = None,
        file_ids: Optional[list[str]] = None,
        auto_resume_on_crash: bool = False,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        body = _build_create_run_body(
            message=message,
            state=state,
            agui_input=agui_input,
            forwarded_props=forwarded_props,
            file_ids=file_ids,
            auto_resume_on_crash=auto_resume_on_crash,
        )
        extra = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return await self.http_client.post_json(
            f"/v1/conversations/{conversation_id}/runs",
            body,
            headers=extra,
        )

    async def get_run(self, run_id: str) -> dict[str, Any]:
        return await self.http_client.get_json(f"/v1/runs/{run_id}")

    async def get_run_steps(self, run_id: str) -> dict[str, Any]:
        return await self.http_client.get_json(f"/v1/runs/{run_id}/steps")

    def stream_run_events(
        self, run_id: str, *, after_seq: int = 0
    ) -> AsyncIterator[AguiSseFrame]:
        return self.http_client.stream_sse(
            f"/v1/runs/{run_id}/events",
            method="GET",
            params={"after_seq": after_seq},
        )

    async def upload_file(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
        purpose: str = "attachment",
    ) -> dict[str, Any]:
        return await self.files.upload(
            filename=filename,
            content=content,
            content_type=content_type,
            purpose=purpose,
        )

    async def create_knowledge_base(
        self, *, name: str, description: Optional[str] = None
    ) -> dict[str, Any]:
        return await self.knowledge.create(name=name, description=description)

    async def ingest_knowledge_document(
        self,
        *,
        kb_id: str,
        title: Optional[str] = None,
        content: Optional[str] = None,
        source_file_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return await self.knowledge.ingest_document(
            kb_id=kb_id,
            title=title,
            content=content,
            source_file_id=source_file_id,
            metadata=metadata,
        )

    async def search_knowledge_base(
        self,
        *,
        kb_id: str,
        query: str,
        top_k: int = 5,
        filters: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        return await self.knowledge.search(kb_id, query, top_k=top_k, filters=filters)

    async def list_billing_plans(self) -> list[dict[str, Any]]:
        return await self.http_client.get_json("/v1/billing/plans")

    async def update_global_plan(
        self, slug: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return await self.http_client.patch_json(
            f"/v1/platform/plans/{quote(slug, safe='')}", payload
        )

    async def get_subscription(self) -> Optional[dict[str, Any]]:
        return await self.http_client.get_json("/v1/billing/subscription")

    async def subscribe_plan(
        self, *, plan_slug: str, enforce_balance: bool = True
    ) -> dict[str, Any]:
        return await self.http_client.post_json(
            "/v1/billing/subscription",
            {"plan_slug": plan_slug, "enforce_balance": enforce_balance},
        )

    async def get_developer_subscription(self) -> Optional[dict[str, Any]]:
        return await self.http_client.get_json("/v1/platform/billing/subscription")

    async def subscribe_developer_plan(
        self, *, plan_slug: str, enforce_balance: bool = True
    ) -> dict[str, Any]:
        return await self.http_client.post_json(
            "/v1/platform/billing/subscription",
            {"plan_slug": plan_slug, "enforce_balance": enforce_balance},
        )

    async def get_developer_usage_quotas(self) -> dict[str, Any]:
        return await self.http_client.get_json("/v1/platform/billing/usage-quotas")

    async def get_payment_providers(self) -> dict[str, Any]:
        return await self.http_client.get_json("/v1/billing/payment-providers")

    async def create_payment_order(
        self,
        *,
        provider: str,
        kind: str,
        plan_slug: Optional[str] = None,
        amount_micros: Optional[int] = None,
        amount_cents: Optional[int] = None,
        channel: str = "pc",
        enforce_balance: bool = True,
        success_url: Optional[str] = None,
        cancel_url: Optional[str] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "provider": provider,
            "kind": kind,
            "channel": channel,
            "enforce_balance": enforce_balance,
        }
        if plan_slug is not None:
            body["plan_slug"] = plan_slug
        if amount_micros is not None:
            body["amount_micros"] = amount_micros
        if amount_cents is not None:
            body["amount_cents"] = amount_cents
        if success_url is not None:
            body["success_url"] = success_url
        if cancel_url is not None:
            body["cancel_url"] = cancel_url
        return await self.http_client.post_json("/v1/billing/orders", body)

    async def list_payment_orders(
        self, *, limit: int = 30, offset: int = 0
    ) -> list[dict[str, Any]]:
        return await self.http_client.get_json(
            "/v1/billing/orders",
            params={"limit": limit, "offset": offset},
        )

    async def get_payment_order(
        self, order_no: str, *, sync: bool = False
    ) -> dict[str, Any]:
        return await self.http_client.get_json(
            f"/v1/billing/orders/{quote(order_no, safe='')}",
            params={"sync": sync},
        )

    async def get_wallet(self) -> dict[str, Any]:
        return await self.http_client.get_json("/v1/billing/wallet")

    async def update_wallet(self, *, enforce_balance: bool) -> dict[str, Any]:
        return await self.http_client.patch_json(
            "/v1/billing/wallet",
            {"enforce_balance": enforce_balance},
        )

    async def list_wallet_ledger(
        self, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        return await self.http_client.get_json(
            "/v1/billing/ledger",
            params={"limit": limit, "offset": offset},
        )

    async def topup_wallet(
        self, *, amount_micros: int, description: str = "Top-up"
    ) -> dict[str, Any]:
        return await self.http_client.post_json(
            "/v1/billing/wallet/topup",
            {"amount_micros": amount_micros, "description": description},
        )

    async def get_developer_wallet(self) -> dict[str, Any]:
        return await self.http_client.get_json("/v1/platform/billing/wallet")

    async def list_developer_wallet_ledger(
        self, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        return await self.http_client.get_json(
            "/v1/platform/billing/ledger",
            params={"limit": limit, "offset": offset},
        )

    async def topup_developer_wallet(
        self, user_id: str, *, amount_micros: int, description: str = "Top-up"
    ) -> dict[str, Any]:
        return await self.http_client.post_json(
            f"/v1/platform/users/{user_id}/wallet/topup",
            {"amount_micros": amount_micros, "description": description},
        )

    async def update_developer_wallet(
        self, user_id: str, *, enforce_balance: bool
    ) -> dict[str, Any]:
        return await self.http_client.patch_json(
            f"/v1/platform/users/{user_id}/wallet",
            {"enforce_balance": enforce_balance},
        )

    async def get_usage_analytics(
        self, *, days: int = 30, group_by: str = "day"
    ) -> dict[str, Any]:
        return await self.http_client.get_json(
            "/v1/usage/analytics",
            params={"days": days, "group_by": group_by},
        )


__all__ = [
    "SaasAgentApiError",
    "SaasAgentAsyncClient",
    "verify_webhook_signature",
]
