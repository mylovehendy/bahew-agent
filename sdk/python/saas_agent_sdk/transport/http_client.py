"""HTTP and AG-UI SSE transport backed by httpx with single-flight 401 refresh rotation."""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from typing import Any, Optional

import httpx

from saas_agent_sdk.auth import AuthCoordinator, RuntimeAuthOptions
from saas_agent_sdk.errors import (
    SaasAgentApiError,
    SaasAgentNetworkError,
    SaasAgentProtocolError,
)
from saas_agent_sdk.protocol.agui import AguiEventParser, AguiSseFrame


class SaasAgentHttpClient:
    """Async HTTP/SSE client with automatic 401 refresh retry and structured errors."""

    def __init__(
        self,
        *,
        base_url: str,
        auth_coordinator: AuthCoordinator,
        auth_options: Optional[RuntimeAuthOptions] = None,
        platform_admin_key: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_coordinator = auth_coordinator
        self.auth_options = auth_options or RuntimeAuthOptions()
        self._platform_admin_key = platform_admin_key
        kwargs: dict[str, Any] = {"base_url": self.base_url, "timeout": timeout}
        if transport is not None:
            kwargs["transport"] = transport
        self._http = httpx.AsyncClient(**kwargs)

    async def close(self) -> None:
        await self._http.aclose()

    def _build_headers(
        self,
        access_token: Optional[str],
        extra: Optional[dict[str, str]] = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        if self.auth_options.app_id:
            headers["X-App-Id"] = self.auth_options.app_id
        if self.auth_options.app_slug:
            headers["X-App-Slug"] = self.auth_options.app_slug
        if self.auth_options.user_id:
            headers["X-User-Id"] = self.auth_options.user_id
        if self.auth_options.user_sub:
            headers["X-User-Sub"] = self.auth_options.user_sub
        if self._platform_admin_key:
            headers["X-Platform-Admin-Key"] = self._platform_admin_key
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _clean_params(params: Optional[dict[str, Any]]) -> dict[str, Any]:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    @staticmethod
    def parse_api_error(status_code: int, raw_body: str) -> SaasAgentApiError:
        code = "HTTP_ERROR"
        message = raw_body if raw_body.strip() else f"HTTP {status_code}"
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                err_obj = parsed.get("error")
                if isinstance(err_obj, dict):
                    if isinstance(err_obj.get("code"), str) and err_obj["code"]:
                        code = err_obj["code"]
                    if isinstance(err_obj.get("message"), str) and err_obj["message"]:
                        message = err_obj["message"]
                elif isinstance(parsed.get("detail"), str) and parsed["detail"].strip():
                    message = parsed["detail"]
        except Exception:
            pass
        return SaasAgentApiError(status_code, code, message)

    async def _send_with_auth_retry(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        json_body: Any = None,
        files: Any = None,
        data: Any = None,
    ) -> httpx.Response:
        token_before = await self.auth_coordinator.current_access_token()
        clean_params = self._clean_params(params)
        try:
            resp = await self._http.request(
                method,
                path,
                params=clean_params,
                headers=self._build_headers(token_before, headers),
                json=json_body,
                files=files,
                data=data,
            )
        except httpx.HTTPError as exc:
            raise SaasAgentNetworkError(f"Network failure: {exc}") from exc

        if resp.status_code != 401:
            if resp.status_code >= 400:
                raise self.parse_api_error(resp.status_code, resp.text)
            return resp

        first_body = resp.text
        try:
            refreshed = await self.auth_coordinator.refresh_after_unauthorized(token_before)
        except Exception:
            refreshed = None
        if not refreshed:
            raise self.parse_api_error(401, first_body)

        try:
            retry_resp = await self._http.request(
                method,
                path,
                params=clean_params,
                headers=self._build_headers(refreshed, headers),
                json=json_body,
                files=files,
                data=data,
            )
        except httpx.HTTPError as exc:
            raise SaasAgentNetworkError(f"Network failure: {exc}") from exc

        if retry_resp.status_code >= 400:
            raise self.parse_api_error(retry_resp.status_code, retry_resp.text)
        return retry_resp

    @staticmethod
    def _decode_response(resp: httpx.Response) -> Any:
        if resp.status_code == 204 or not resp.content:
            return None
        content_type = resp.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                return resp.json()
            except ValueError as exc:
                raise SaasAgentProtocolError(f"Failed to decode JSON response: {exc}") from exc
        return resp.content

    async def get_json(
        self,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Any:
        resp = await self._send_with_auth_retry("GET", path, params=params, headers=headers)
        return self._decode_response(resp)

    async def post_json(
        self,
        path: str,
        body: Any = None,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Any:
        resp = await self._send_with_auth_retry(
            "POST", path, params=params, headers=headers, json_body=body
        )
        return self._decode_response(resp)

    async def patch_json(
        self,
        path: str,
        body: Any,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Any:
        resp = await self._send_with_auth_retry(
            "PATCH", path, params=params, headers=headers, json_body=body
        )
        return self._decode_response(resp)

    async def put_json(
        self,
        path: str,
        body: Any,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Any:
        resp = await self._send_with_auth_retry(
            "PUT", path, params=params, headers=headers, json_body=body
        )
        return self._decode_response(resp)

    async def delete(
        self,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        await self._send_with_auth_retry("DELETE", path, params=params, headers=headers)

    async def post_multipart(
        self,
        path: str,
        *,
        files: Any,
        data: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> Any:
        resp = await self._send_with_auth_retry(
            "POST",
            path,
            params=params,
            headers=headers,
            files=files,
            data=data,
        )
        return self._decode_response(resp)

    async def post_multipart_file(
        self,
        path: str,
        *,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
        purpose: str = "attachment",
        metadata_json: Optional[str] = None,
    ) -> Any:
        data: dict[str, Any] = {"purpose": purpose}
        if metadata_json:
            data["metadata_json"] = metadata_json
        return await self.post_multipart(
            path,
            files={"file": (filename, content, content_type)},
            data=data,
        )

    async def download_bytes(
        self,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> bytes:
        resp = await self._send_with_auth_retry("GET", path, params=params, headers=headers)
        return bytes(resp.content)

    async def post_unauthenticated_json(self, path: str, body: Any) -> Any:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.auth_options.app_id:
            headers["X-App-Id"] = self.auth_options.app_id
        if self.auth_options.app_slug:
            headers["X-App-Slug"] = self.auth_options.app_slug
        try:
            resp = await self._http.post(path, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise SaasAgentNetworkError(f"Network failure: {exc}") from exc
        if resp.status_code >= 400:
            raise self.parse_api_error(resp.status_code, resp.text)
        return self._decode_response(resp)

    async def stream_sse(
        self,
        path: str,
        *,
        method: str = "GET",
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        json_body: Any = None,
    ) -> AsyncIterator[AguiSseFrame]:
        token_before = await self.auth_coordinator.current_access_token()
        req_headers = self._build_headers(
            token_before, {"Accept": "text/event-stream", **(headers or {})}
        )
        clean_params = self._clean_params(params)

        async def _iter_once(active_headers: dict[str, str]) -> tuple[int, Optional[str], list[AguiSseFrame]]:
            # Helper used only on 401 retry check; primary path streams lazily below.
            raise NotImplementedError

        del _iter_once
        refreshed_once = False
        active_headers = req_headers

        while True:
            try:
                async with self._http.stream(
                    method,
                    path,
                    params=clean_params,
                    headers=active_headers,
                    json=json_body,
                ) as resp:
                    if resp.status_code == 401 and not refreshed_once:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        try:
                            new_token = await self.auth_coordinator.refresh_after_unauthorized(
                                token_before
                            )
                        except Exception:
                            new_token = None
                        if not new_token:
                            raise self.parse_api_error(401, err_body)
                        refreshed_once = True
                        token_before = new_token
                        active_headers = self._build_headers(
                            new_token, {"Accept": "text/event-stream", **(headers or {})}
                        )
                        continue

                    if resp.status_code >= 400:
                        body_text = (await resp.aread()).decode("utf-8", errors="replace")
                        raise self.parse_api_error(resp.status_code, body_text)

                    current_id: Optional[int] = None
                    data_lines: list[str] = []

                    def _flush() -> Optional[AguiSseFrame]:
                        nonlocal current_id, data_lines
                        if not data_lines:
                            current_id = None
                            return None
                        raw_payload = "\n".join(data_lines)
                        seq = current_id
                        current_id = None
                        data_lines = []
                        try:
                            data_obj = json.loads(raw_payload)
                            if not isinstance(data_obj, dict):
                                raise ValueError("SSE JSON frame must be an object")
                            ev = AguiEventParser.parse(data_obj)
                        except Exception as exc:
                            raise SaasAgentProtocolError(
                                f"Invalid AG-UI SSE JSON frame: {exc}"
                            ) from exc
                        return AguiSseFrame(
                            seq=seq,
                            id=seq,
                            event=ev,
                            data=data_obj,
                            raw_json=raw_payload,
                        )

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.rstrip("\r")
                        if line == "":
                            frame = _flush()
                            if frame is not None:
                                yield frame
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("id:"):
                            raw_id = line[3:].strip()
                            if raw_id.isdigit():
                                current_id = int(raw_id)
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
                    last_frame = _flush()
                    if last_frame is not None:
                        yield last_frame
                    return
            except httpx.HTTPError as exc:
                raise SaasAgentNetworkError(f"SSE stream interrupted: {exc}") from exc
