"""External image and video gateway protocol adapters with adaptive sync/async handling,
declarative field mapping (`adapter_config`), and zero-cost protocol probing.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import hmac
from typing import Any, Optional, Sequence
from urllib.parse import urlparse

import httpx

from saas_agent.agent_runtime.mcp_skills import async_validate_remote_url
from saas_agent.domain.exceptions import DomainError


@dataclass(frozen=True)
class GeneratedImagePayload:
    data: bytes
    mime_type: str = "image/png"
    revised_prompt: Optional[str] = None


@dataclass(frozen=True)
class VideoTaskResult:
    upstream_task_id: str
    status: str  # submitted | pending | processing | completed | failed | cancelled
    progress: int = 0
    video_urls: list[str] = field(default_factory=list)
    expires_at: Optional[int] = None
    cost: Optional[float] = None
    credits_cost: Optional[float] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)


_PATH_CONFIG_KEYS = ("submit_path", "poll_path", "content_path")
_ALLOWED_ADAPTER_CONFIG_KEYS = frozenset(
    {
        *_PATH_CONFIG_KEYS,
        "field_map",
        "value_map",
        "omit_fields",
        "static_fields",
    }
)


def validate_adapter_config(config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Validate declarative per-binding protocol/field overrides and block SSRF path tricks."""
    if not config:
        return {}
    if not isinstance(config, dict):
        raise DomainError("adapter_config must be a JSON object")

    cleaned: dict[str, Any] = {}
    for key, val in config.items():
        if key not in _ALLOWED_ADAPTER_CONFIG_KEYS:
            raise DomainError(
                f"Unsupported adapter_config key '{key}'. "
                f"Allowed: {sorted(_ALLOWED_ADAPTER_CONFIG_KEYS)}"
            )
        if key in _PATH_CONFIG_KEYS:
            if val is None or val == "":
                continue
            if not isinstance(val, str):
                raise DomainError(f"adapter_config.{key} must be a string")
            path = val.strip()
            if (
                not path.startswith("/")
                or path.startswith("//")
                or "://" in path
                or ".." in path.split("/")
            ):
                raise DomainError(
                    f"adapter_config.{key} must be a safe relative path starting with '/'"
                )
            cleaned[key] = path
        elif key in ("field_map", "value_map", "static_fields"):
            if val is None:
                continue
            if not isinstance(val, dict):
                raise DomainError(f"adapter_config.{key} must be a JSON object")
            if key == "value_map":
                for field_name, mapping in val.items():
                    if not isinstance(field_name, str) or not isinstance(mapping, dict):
                        raise DomainError(
                            "adapter_config.value_map must map field names to JSON objects"
                        )
            cleaned[key] = dict(val)
        elif key == "omit_fields":
            if val is None:
                continue
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise DomainError("adapter_config.omit_fields must be a list of strings")
            cleaned[key] = [x.strip() for x in val if x.strip()]
    return cleaned


def apply_adapter_config(
    body: dict[str, Any],
    adapter_config: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """Transform a canonical request body using declarative `adapter_config` rules."""
    if not adapter_config:
        return dict(body)
    cfg = validate_adapter_config(adapter_config)
    out = dict(body)

    for omit_key in cfg.get("omit_fields") or ():
        out.pop(omit_key, None)

    value_map = cfg.get("value_map") or {}
    for field_name, mapping in value_map.items():
        if field_name not in out:
            continue
        cur_val = out[field_name]
        if cur_val in mapping:
            out[field_name] = mapping[cur_val]
        elif str(cur_val) in mapping:
            out[field_name] = mapping[str(cur_val)]
        elif isinstance(cur_val, str) and cur_val.upper() in mapping:
            out[field_name] = mapping[cur_val.upper()]
        elif isinstance(cur_val, str) and cur_val.lower() in mapping:
            out[field_name] = mapping[cur_val.lower()]

    field_map = cfg.get("field_map") or {}
    if field_map:
        remapped: dict[str, Any] = {}
        for k, v in out.items():
            target_k = str(field_map.get(k) or k).strip()
            remapped[target_k] = v
        out = remapped

    static_fields = cfg.get("static_fields") or {}
    if static_fields:
        out.update(static_fields)

    return out


def _normalize_task_status(raw_status: Any) -> str:
    val = str(raw_status or "processing").strip().lower()
    if val in ("completed", "succeeded", "success", "done", "finished"):
        return "completed"
    if val in ("failed", "error", "errored"):
        return "failed"
    if val in ("cancelled", "canceled"):
        return "cancelled"
    if val in ("submitted", "queued", "pending", "in_progress", "processing", "running"):
        return "processing"
    return val


def _extract_urls_from_items(items: Any) -> list[str]:
    urls: list[str] = []
    if isinstance(items, str) and items.strip():
        return [items.strip()]
    if not isinstance(items, list):
        return urls
    for entry in items:
        if isinstance(entry, str) and entry.strip():
            urls.append(entry.strip())
        elif isinstance(entry, dict):
            raw_u = entry.get("url")
            if isinstance(raw_u, list):
                urls.extend(str(u).strip() for u in raw_u if u)
            elif isinstance(raw_u, str) and raw_u.strip():
                urls.append(raw_u.strip())
    return urls


def _extract_async_task_id(payload: Any) -> Optional[str]:
    if not isinstance(payload, dict):
        return None
    if payload.get("task_id"):
        return str(payload["task_id"])
    data = payload.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        if data[0].get("task_id"):
            return str(data[0]["task_id"])
        if data[0].get("id") and data[0].get("status"):
            return str(data[0]["id"])
    if isinstance(data, dict):
        if data.get("task_id"):
            return str(data["task_id"])
        if data.get("id") and data.get("status"):
            return str(data["id"])
    if payload.get("id") and str(payload.get("status") or "").lower() in (
        "submitted",
        "queued",
        "pending",
        "processing",
        "in_progress",
    ):
        return str(payload["id"])
    return None


def _is_same_origin(target_url: str, base_url: Optional[str]) -> bool:
    if not base_url:
        return False
    p_target = urlparse(target_url)
    p_base = urlparse(base_url)
    return (
        bool(p_target.scheme)
        and bool(p_target.netloc)
        and p_target.scheme.lower() == p_base.scheme.lower()
        and p_target.netloc.lower() == p_base.netloc.lower()
    )


class OpenAIImagesGateway:
    """Adaptive adapter for OpenAI Images-compatible endpoints (auto-detects sync vs async task_id)."""

    async def list_models(
        self,
        *,
        api_base: str,
        api_key: str,
        timeout: float = 20.0,
        allow_private: bool = False,
    ) -> list[dict[str, Any]]:
        base = api_base.rstrip("/")
        await async_validate_remote_url(base, allow_private=allow_private)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(
                f"{base}/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
        if resp.status_code >= 400:
            raise DomainError(f"Image gateway /models failed ({resp.status_code}): {resp.text[:300]}")
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else []
        return [item for item in (data or []) if isinstance(item, dict)]

    async def _download_image_url(
        self,
        client: httpx.AsyncClient,
        img_url: str,
        *,
        revised: Optional[str] = None,
        allow_private: bool = False,
    ) -> GeneratedImagePayload:
        await async_validate_remote_url(str(img_url), allow_private=allow_private)
        dl = await client.get(str(img_url))
        if dl.status_code >= 400:
            raise DomainError(f"Failed downloading generated image URL ({dl.status_code})")
        ctype = (dl.headers.get("content-type") or "image/png").split(";")[0].strip()
        return GeneratedImagePayload(
            data=dl.content,
            mime_type=ctype or "image/png",
            revised_prompt=revised,
        )

    async def _poll_async_image_task(
        self,
        client: httpx.AsyncClient,
        *,
        base: str,
        api_key: str,
        task_id: str,
        poll_path: str,
        timeout: float,
        poll_interval: float,
        allow_private: bool,
    ) -> list[GeneratedImagePayload]:
        deadline = asyncio.get_running_loop().time() + max(5.0, float(timeout))
        headers = {"Authorization": f"Bearer {api_key}"}
        formatted_path = poll_path.format(task_id=task_id)
        poll_url = f"{base}{formatted_path}"
        await async_validate_remote_url(poll_url, allow_private=allow_private)

        while True:
            resp = await client.get(poll_url, headers=headers)
            if resp.status_code >= 400:
                raise DomainError(
                    f"Async image task poll failed ({resp.status_code}): {resp.text[:300]}"
                )
            raw = resp.json()
            data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
            if not isinstance(data, dict):
                raise DomainError(f"Unexpected async image task payload: {str(raw)[:200]}")

            status_norm = _normalize_task_status(data.get("status"))
            if status_norm == "completed":
                result_obj = data.get("result") if isinstance(data.get("result"), dict) else {}
                urls: list[str] = []
                for candidate in (
                    result_obj.get("images"),
                    data.get("images"),
                    data.get("output"),
                    raw.get("images") if isinstance(raw, dict) else None,
                    data.get("data") if isinstance(data.get("data"), list) else None,
                ):
                    urls.extend(_extract_urls_from_items(candidate))
                    if urls:
                        break
                if not urls and isinstance(data.get("image_url"), str) and data["image_url"].strip():
                    urls.append(data["image_url"].strip())
                if not urls:
                    raise DomainError(
                        f"Async image task '{task_id}' completed without image URLs"
                    )
                out: list[GeneratedImagePayload] = []
                for u in urls:
                    out.append(await self._download_image_url(client, u, allow_private=allow_private))
                return out

            if status_norm in ("failed", "cancelled"):
                err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
                msg = (
                    err_obj.get("message")
                    or data.get("error_message")
                    or (data.get("error") if isinstance(data.get("error"), str) else None)
                    or f"Async image task {status_norm}"
                )
                raise DomainError(str(msg))

            if asyncio.get_running_loop().time() >= deadline:
                raise DomainError(f"Async image task '{task_id}' timed out after {timeout}s")
            await asyncio.sleep(max(0.05, float(poll_interval)))

    async def generate_image(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        prompt: str,
        size: str = "1024x1024",
        quality: Optional[str] = None,
        n: int = 1,
        reference_images: Optional[Sequence[tuple[bytes, str, str]]] = None,
        adapter_config: Optional[dict[str, Any]] = None,
        timeout: float = 120.0,
        poll_interval: float = 2.0,
        allow_private: bool = False,
    ) -> list[GeneratedImagePayload]:
        base = api_base.rstrip("/")
        await async_validate_remote_url(base, allow_private=allow_private)
        cfg = validate_adapter_config(adapter_config)
        submit_path = str(cfg.get("submit_path") or "/images/generations")
        poll_path = str(cfg.get("poll_path") or "/tasks/{task_id}")
        headers = {"Authorization": f"Bearer {api_key}"}

        async with httpx.AsyncClient(timeout=timeout) as client:
            if reference_images:
                files = [
                    ("image", (fname, img_bytes, mime_type or "image/png"))
                    for img_bytes, fname, mime_type in reference_images
                ]
                form_data: dict[str, Any] = {
                    "model": model,
                    "prompt": prompt,
                    "n": str(n),
                    "size": size,
                }
                if quality:
                    form_data["quality"] = quality
                resp = await client.post(
                    f"{base}/images/edits",
                    headers=headers,
                    data=form_data,
                    files=files,
                )
            else:
                body: dict[str, Any] = {
                    "model": model,
                    "prompt": prompt,
                    "n": n,
                    "size": size,
                }
                if quality:
                    body["quality"] = quality
                body = apply_adapter_config(body, cfg)
                resp = await client.post(
                    f"{base}{submit_path}",
                    headers={**headers, "Content-Type": "application/json"},
                    json=body,
                )

            if resp.status_code >= 400:
                raise DomainError(
                    f"Image generation failed ({resp.status_code}): {resp.text[:400]}"
                )

            payload = resp.json()
            items = payload.get("data") if isinstance(payload, dict) else None
            out: list[GeneratedImagePayload] = []
            if isinstance(items, list) and items:
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    revised = item.get("revised_prompt")
                    b64_val = item.get("b64_json")
                    if b64_val:
                        raw_bytes = base64.b64decode(b64_val)
                        out.append(
                            GeneratedImagePayload(
                                data=raw_bytes,
                                mime_type="image/png",
                                revised_prompt=revised,
                            )
                        )
                        continue
                    img_url = item.get("url")
                    if img_url:
                        out.append(
                            await self._download_image_url(
                                client,
                                str(img_url),
                                revised=revised,
                                allow_private=allow_private,
                            )
                        )
            if out:
                return out

            # Auto-detect async image task response (e.g. APIMart gpt-image-2 returning task_id)
            async_task_id = _extract_async_task_id(payload)
            if async_task_id:
                return await self._poll_async_image_task(
                    client,
                    base=base,
                    api_key=api_key,
                    task_id=async_task_id,
                    poll_path=poll_path,
                    timeout=timeout,
                    poll_interval=poll_interval,
                    allow_private=allow_private,
                )

            raise DomainError("Image gateway returned neither image data nor an async task_id")


class AsyncTaskVideoGateway:
    """Adapter for async task-based video gateways (`POST /videos/generations` + `GET /tasks/{id}`)."""

    @staticmethod
    def validate_params(
        *,
        model: str,
        prompt: str,
        duration: int,
        resolution: str,
        aspect_ratio: Optional[str] = None,
        first_frame_image: Optional[str] = None,
        last_frame_image: Optional[str] = None,
        image_urls: Optional[Sequence[str]] = None,
        video_urls: Optional[Sequence[str]] = None,
        audio_urls: Optional[Sequence[str]] = None,
        capabilities: Optional[dict[str, Any]] = None,
    ) -> tuple[int, str, Optional[str]]:
        if not prompt or not prompt.strip():
            raise DomainError("Video generation prompt must not be empty")
        if len(prompt) > 7000:
            raise DomainError("Video generation prompt must not exceed 7000 characters")

        caps = dict(capabilities or {})
        raw_res = (resolution or str(caps.get("default_resolution") or "768P")).strip()
        res_upper = raw_res.upper()
        if res_upper in ("480", "480P"):
            norm_res = "480P"
        elif res_upper in ("720", "720P"):
            norm_res = "720P"
        elif res_upper in ("768", "768P"):
            norm_res = "768P"
        elif res_upper in ("1080", "1080P"):
            norm_res = "1080P"
        else:
            norm_res = raw_res

        supported_res = [str(r).strip() for r in (caps.get("resolutions") or []) if str(r).strip()]
        if supported_res:
            supported_upper = {r.upper(): r for r in supported_res}
            if norm_res.upper() not in supported_upper:
                raise DomainError(
                    f"Model '{model}' only supports resolutions {supported_res}, got '{resolution}'"
                )
            norm_res = supported_upper[norm_res.upper()]

        allowed_durs = caps.get("durations")
        if isinstance(allowed_durs, list) and allowed_durs:
            valid_durs = [int(d) for d in allowed_durs]
            if int(duration) not in valid_durs:
                raise DomainError(f"Model '{model}' duration must be one of {valid_durs}")
        else:
            min_dur = int(caps.get("min_duration") or 1)
            max_dur = int(caps.get("max_duration") or 60)
            if duration < min_dur or duration > max_dur:
                raise DomainError(
                    f"Model '{model}' duration must be an integer between {min_dur} and {max_dur}"
                )

        has_frames = bool(first_frame_image or last_frame_image)
        has_refs = bool(image_urls or video_urls or audio_urls)
        if last_frame_image and not first_frame_image:
            raise DomainError("'last_frame_image' requires 'first_frame_image'")
        if has_frames and has_refs:
            raise DomainError("Frame images (first/last) and reference media arrays cannot be mixed")
        if audio_urls and not (image_urls or video_urls):
            raise DomainError("'audio_urls' requires at least one reference image or video")

        norm_ratio: Optional[str] = aspect_ratio.strip() if aspect_ratio else None
        supported_ratios = [str(r).strip() for r in (caps.get("aspect_ratios") or []) if str(r).strip()]
        if not has_frames:
            if not norm_ratio:
                norm_ratio = str(caps.get("default_aspect_ratio") or "16:9")
            if supported_ratios and norm_ratio not in supported_ratios:
                raise DomainError(
                    f"Unsupported aspect_ratio '{norm_ratio}'; expected one of {supported_ratios}"
                )
        return int(duration), norm_res, norm_ratio

    async def upload_image(
        self,
        *,
        api_base: str,
        api_key: str,
        data: bytes,
        filename: str,
        mime_type: str = "image/png",
        timeout: float = 60.0,
        allow_private: bool = False,
    ) -> str:
        base = api_base.rstrip("/")
        await async_validate_remote_url(base, allow_private=allow_private)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{base}/uploads/images",
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": (filename, data, mime_type or "image/png")},
            )
        if resp.status_code >= 400:
            raise DomainError(f"Media upload image failed ({resp.status_code}): {resp.text[:300]}")
        payload = resp.json()
        data_obj = payload.get("data") if isinstance(payload, dict) else payload
        if isinstance(data_obj, dict) and data_obj.get("url"):
            return str(data_obj["url"])
        if isinstance(payload, dict) and payload.get("url"):
            return str(payload["url"])
        raise DomainError(f"Media upload image returned unexpected response: {payload}")

    async def submit_video(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        prompt: str,
        duration: int = 5,
        resolution: str = "768P",
        aspect_ratio: Optional[str] = "16:9",
        first_frame_image: Optional[str] = None,
        last_frame_image: Optional[str] = None,
        image_urls: Optional[Sequence[str]] = None,
        video_urls: Optional[Sequence[str]] = None,
        audio_urls: Optional[Sequence[str]] = None,
        watermark: bool = False,
        webhook_base_url: Optional[str] = None,
        capabilities: Optional[dict[str, Any]] = None,
        adapter_config: Optional[dict[str, Any]] = None,
        timeout: float = 30.0,
        allow_private: bool = False,
    ) -> str:
        base = api_base.rstrip("/")
        await async_validate_remote_url(base, allow_private=allow_private)
        cfg = validate_adapter_config(adapter_config)
        submit_path = str(cfg.get("submit_path") or "/videos/generations")

        norm_dur, norm_res, norm_ratio = self.validate_params(
            model=model,
            prompt=prompt,
            duration=duration,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            first_frame_image=first_frame_image,
            last_frame_image=last_frame_image,
            image_urls=image_urls,
            video_urls=video_urls,
            audio_urls=audio_urls,
            capabilities=capabilities,
        )

        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "duration": norm_dur,
            "resolution": norm_res,
            "watermark": bool(watermark),
        }
        if norm_ratio:
            body["aspect_ratio"] = norm_ratio
        if first_frame_image:
            body["first_frame_image"] = first_frame_image
        if last_frame_image:
            body["last_frame_image"] = last_frame_image
        if image_urls:
            body["image_urls"] = list(image_urls)
        if video_urls:
            body["video_urls"] = list(video_urls)
        if audio_urls:
            body["audio_urls"] = list(audio_urls)
        if webhook_base_url and webhook_base_url.strip():
            body["webhook"] = webhook_base_url.strip().rstrip("/")
            body["language"] = "zh"

        body = apply_adapter_config(body, cfg)

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{base}{submit_path}",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
        if resp.status_code >= 400:
            raise DomainError(
                f"Async video submission failed ({resp.status_code}): {resp.text[:400]}"
            )
        payload = resp.json()
        task_id = _extract_async_task_id(payload)
        if task_id:
            return task_id
        raise DomainError(f"Async video submission missing task_id: {payload}")

    @staticmethod
    def parse_task_payload(payload: dict[str, Any]) -> VideoTaskResult:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        task_id = str(data.get("id") or data.get("task_id") or "")
        status_val = _normalize_task_status(data.get("status"))
        progress = int(data.get("progress") or (100 if status_val == "completed" else 0))

        video_urls: list[str] = []
        expires_at: Optional[int] = None
        result_obj = data.get("result")
        if isinstance(result_obj, dict):
            video_urls.extend(_extract_urls_from_items(result_obj.get("videos")))
            for v in result_obj.get("videos") or []:
                if isinstance(v, dict) and expires_at is None and v.get("expires_at") is not None:
                    expires_at = int(v["expires_at"])
        if not video_urls:
            video_urls.extend(_extract_urls_from_items(data.get("videos")))
        if not video_urls and isinstance(data.get("output"), dict):
            out_obj = data["output"]
            if isinstance(out_obj.get("video_url"), str) and out_obj["video_url"].strip():
                video_urls.append(out_obj["video_url"].strip())
            elif out_obj.get("url"):
                video_urls.extend(_extract_urls_from_items(out_obj["url"]))
        if not video_urls:
            for k in ("video_url", "url"):
                raw_u = data.get(k)
                if isinstance(raw_u, str) and raw_u.strip():
                    video_urls.append(raw_u.strip())
                    break

        err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
        return VideoTaskResult(
            upstream_task_id=task_id,
            status=status_val,
            progress=progress,
            video_urls=video_urls,
            expires_at=expires_at,
            cost=float(data["cost"]) if data.get("cost") is not None else None,
            credits_cost=(
                float(data["credits_cost"]) if data.get("credits_cost") is not None else None
            ),
            error_code=str(err_obj.get("code")) if err_obj.get("code") is not None else None,
            error_message=(
                str(err_obj.get("message")) if err_obj.get("message") is not None else None
            ),
            raw=dict(data),
        )

    async def query_task(
        self,
        *,
        api_base: str,
        api_key: str,
        task_id: str,
        adapter_config: Optional[dict[str, Any]] = None,
        language: str = "zh",
        timeout: float = 20.0,
        allow_private: bool = False,
    ) -> VideoTaskResult:
        base = api_base.rstrip("/")
        await async_validate_remote_url(base, allow_private=allow_private)
        cfg = validate_adapter_config(adapter_config)
        poll_path = str(cfg.get("poll_path") or "/tasks/{task_id}").format(task_id=task_id)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(
                f"{base}{poll_path}",
                headers={"Authorization": f"Bearer {api_key}"},
                params={"language": language},
            )
        if resp.status_code >= 400:
            raise DomainError(
                f"Async video query task '{task_id}' failed ({resp.status_code}): {resp.text[:300]}"
            )
        return self.parse_task_payload(resp.json())

    async def download_video_bytes(
        self,
        *,
        url: str,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        timeout: float = 180.0,
        allow_private: bool = False,
    ) -> tuple[bytes, str]:
        await async_validate_remote_url(url, allow_private=allow_private)
        headers: dict[str, str] = {}
        if api_key and _is_same_origin(url, api_base):
            headers["Authorization"] = f"Bearer {api_key}"
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise DomainError(f"Failed downloading generated video ({resp.status_code})")
        ctype = (resp.headers.get("content-type") or "video/mp4").split(";")[0].strip()
        return resp.content, ctype or "video/mp4"

    @staticmethod
    def verify_webhook_signature(
        raw_body: bytes,
        signature_header: Optional[str],
        secrets: Sequence[str],
    ) -> bool:
        active_secrets = [s for s in secrets if s]
        if not active_secrets:
            return False
        if not signature_header:
            return False
        got = signature_header.strip().encode("utf-8")
        for secret in active_secrets:
            expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().encode("utf-8")
            if hmac.compare_digest(expected, got):
                return True
        return False


# Backward-compatible class alias
ApimartVideoGateway = AsyncTaskVideoGateway


class OpenAIVideosGateway:
    """Adapter for OpenAI official `/v1/videos` standard (Sora, Azure, LiteLLM, New-API)."""

    @staticmethod
    def _default_size(resolution: str, aspect_ratio: Optional[str]) -> str:
        res_u = (resolution or "720P").strip().upper()
        if "X" in res_u:
            return resolution.strip().lower()
        portrait = (aspect_ratio or "16:9").strip() in ("9:16", "3:4", "2:3")
        if res_u in ("1080", "1080P", "FHD"):
            return "1080x1920" if portrait else "1920x1080"
        return "720x1280" if portrait else "1280x720"

    async def submit_video(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        prompt: str,
        duration: int = 5,
        resolution: str = "720P",
        aspect_ratio: Optional[str] = "16:9",
        first_frame_image: Optional[str] = None,
        capabilities: Optional[dict[str, Any]] = None,
        adapter_config: Optional[dict[str, Any]] = None,
        timeout: float = 30.0,
        allow_private: bool = False,
        **_: Any,
    ) -> str:
        base = api_base.rstrip("/")
        await async_validate_remote_url(base, allow_private=allow_private)
        cfg = validate_adapter_config(adapter_config)
        submit_path = str(cfg.get("submit_path") or "/videos")

        AsyncTaskVideoGateway.validate_params(
            model=model,
            prompt=prompt,
            duration=duration,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            first_frame_image=first_frame_image,
            capabilities=capabilities,
        )

        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "seconds": str(int(duration)),
            "size": self._default_size(resolution, aspect_ratio),
        }
        if first_frame_image:
            body["input_reference"] = first_frame_image
        body = apply_adapter_config(body, cfg)

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{base}{submit_path}",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
        if resp.status_code >= 400:
            raise DomainError(
                f"OpenAI Videos submission failed ({resp.status_code}): {resp.text[:400]}"
            )
        payload = resp.json()
        vid_id = (
            (payload.get("id") if isinstance(payload, dict) else None)
            or (payload.get("task_id") if isinstance(payload, dict) else None)
        )
        if vid_id:
            return str(vid_id)
        raise DomainError(f"OpenAI Videos submission missing id: {payload}")

    async def query_task(
        self,
        *,
        api_base: str,
        api_key: str,
        task_id: str,
        adapter_config: Optional[dict[str, Any]] = None,
        timeout: float = 20.0,
        allow_private: bool = False,
        **_: Any,
    ) -> VideoTaskResult:
        base = api_base.rstrip("/")
        await async_validate_remote_url(base, allow_private=allow_private)
        cfg = validate_adapter_config(adapter_config)
        poll_path = str(cfg.get("poll_path") or "/videos/{task_id}").format(task_id=task_id)
        content_path = str(cfg.get("content_path") or "/videos/{task_id}/content").format(
            task_id=task_id
        )

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(
                f"{base}{poll_path}",
                headers={"Authorization": f"Bearer {api_key}"},
            )
        if resp.status_code >= 400:
            raise DomainError(
                f"OpenAI Videos query '{task_id}' failed ({resp.status_code}): {resp.text[:300]}"
            )
        data = resp.json()
        if not isinstance(data, dict):
            raise DomainError(f"Unexpected OpenAI Videos payload: {data}")
        status_norm = _normalize_task_status(data.get("status"))
        progress = int(data.get("progress") or (100 if status_norm == "completed" else 0))

        video_urls: list[str] = []
        if status_norm == "completed":
            if isinstance(data.get("url"), str) and data["url"].strip():
                video_urls.append(data["url"].strip())
            elif isinstance(data.get("video_url"), str) and data["video_url"].strip():
                video_urls.append(data["video_url"].strip())
            else:
                video_urls.append(f"{base}{content_path}")

        err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
        return VideoTaskResult(
            upstream_task_id=str(data.get("id") or task_id),
            status=status_norm,
            progress=progress,
            video_urls=video_urls,
            error_code=str(err_obj.get("code")) if err_obj.get("code") is not None else None,
            error_message=(
                str(err_obj.get("message"))
                if err_obj.get("message") is not None
                else (str(data["error"]) if isinstance(data.get("error"), str) else None)
            ),
            raw=dict(data),
        )

    async def download_video_bytes(
        self,
        *,
        url: str,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        timeout: float = 180.0,
        allow_private: bool = False,
    ) -> tuple[bytes, str]:
        return await AsyncTaskVideoGateway().download_video_bytes(
            url=url,
            api_key=api_key,
            api_base=api_base,
            timeout=timeout,
            allow_private=allow_private,
        )


def _format_media_probe_exception(
    exc: Exception,
    *,
    timeout: float,
    secret: Optional[str] = None,
) -> tuple[str, str]:
    exc_name = type(exc).__name__
    detail = str(exc).strip()
    if not detail and exc.__cause__ is not None:
        detail = str(exc.__cause__).strip() or type(exc.__cause__).__name__
    if isinstance(exc, httpx.ConnectTimeout):
        if detail:
            msg = f"ConnectTimeout: {detail} (timeout={timeout:g}s)"
        else:
            msg = (
                f"ConnectTimeout: timed out after {timeout:g}s "
                "connecting to upstream gateway"
            )
    elif isinstance(exc, httpx.ReadTimeout):
        if detail:
            msg = f"ReadTimeout: {detail} (timeout={timeout:g}s)"
        else:
            msg = (
                f"ReadTimeout: timed out after {timeout:g}s "
                "waiting for upstream response"
            )
    elif isinstance(exc, httpx.TimeoutException):
        if detail:
            msg = f"{exc_name}: {detail} (timeout={timeout:g}s)"
        else:
            msg = f"{exc_name}: timed out after {timeout:g}s"
    elif detail:
        msg = detail if detail.startswith(f"{exc_name}:") else f"{exc_name}: {detail}"
    else:
        msg = exc_name
    if secret:
        msg = msg.replace(secret, "***")
    return exc_name, msg[:200]


async def probe_media_gateway(
    *,
    api_base: str,
    api_key: str,
    modality: str = "all",
    timeout: float = 8.0,
    allow_private: bool = False,
) -> dict[str, Any]:
    """Zero-cost protocol probe: checks domain hints, GET /models, and empty validation POSTs."""
    base = api_base.strip().rstrip("/")
    safe_base = (await async_validate_remote_url(base, allow_private=allow_private)).rstrip("/")
    host = (urlparse(safe_base).hostname or "").lower()
    headers = {"Authorization": f"Bearer {api_key}"}

    detected_vendor = "custom"
    vendor_video_hint: Optional[str] = None
    if host.endswith("apimart.ai"):
        detected_vendor = "apimart"
        vendor_video_hint = "openai_async_videos"
    elif host.endswith("api.openai.com"):
        detected_vendor = "openai"
        vendor_video_hint = "openai_videos"

    probes: dict[str, Any] = {}
    discovered_models: list[str] = []

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        async def _probe_models() -> None:
            try:
                resp = await client.get(f"{safe_base}/models", headers=headers)
                models: list[str] = []
                if resp.is_success:
                    try:
                        body = resp.json()
                        for item in (body.get("data") if isinstance(body, dict) else []) or []:
                            mid = item.get("id") if isinstance(item, dict) else None
                            if isinstance(mid, str) and mid.strip():
                                models.append(mid.strip())
                    except Exception:
                        pass
                probes["models"] = {
                    "url": f"{safe_base}/models",
                    "status_code": resp.status_code,
                    "ok": resp.is_success,
                }
                discovered_models.extend(models[:100])
            except Exception as exc:
                err_type, err_msg = _format_media_probe_exception(
                    exc, timeout=timeout, secret=api_key
                )
                probes["models"] = {
                    "url": f"{safe_base}/models",
                    "ok": False,
                    "error_type": err_type,
                    "error": err_msg,
                }

        async def _probe_empty_post(name: str, path: str) -> None:
            url = f"{safe_base}{path}"
            try:
                # Empty JSON body triggers schema validation (400/422) without creating billable tasks
                resp = await client.post(
                    url,
                    headers={**headers, "Content-Type": "application/json"},
                    json={},
                )
                supported = resp.status_code in (400, 422)
                probes[name] = {
                    "url": url,
                    "status_code": resp.status_code,
                    "supported": supported,
                }
            except Exception as exc:
                err_type, err_msg = _format_media_probe_exception(
                    exc, timeout=timeout, secret=api_key
                )
                probes[name] = {
                    "url": url,
                    "supported": False,
                    "error_type": err_type,
                    "error": err_msg,
                }

        tasks: list[Any] = [_probe_models()]
        if modality in ("video", "all"):
            tasks.append(_probe_empty_post("openai_async_videos", "/videos/generations"))
            tasks.append(_probe_empty_post("openai_videos", "/videos"))
        await asyncio.gather(*tasks)

    rec_video: Optional[str] = None
    confidence = "medium"
    if probes.get("openai_async_videos", {}).get("supported"):
        rec_video = "openai_async_videos"
        confidence = "high"
    elif probes.get("openai_videos", {}).get("supported"):
        rec_video = "openai_videos"
        confidence = "high"
    elif vendor_video_hint:
        rec_video = vendor_video_hint
        confidence = "medium"

    if rec_video == "openai_async_videos":
        summary = "已识别为异步任务视频协议 (openai_async_videos: POST /videos/generations + GET /tasks/{id})；生图自动适配同步与异步。"
    elif rec_video == "openai_videos":
        summary = "已识别为 OpenAI 官方视频协议 (openai_videos: POST /videos + GET /videos/{id})；生图自动适配同步与异步。"
    else:
        summary = "未检测到明确视频端点（生图统一使用 openai_images 自动识别同步/异步）；若使用自定义视频路径可在高级配置中指定。"

    return {
        "ok": bool(probes.get("models", {}).get("ok") or rec_video),
        "api_base": safe_base,
        "detected_vendor": detected_vendor,
        "recommended_image_provider": "openai_images",
        "recommended_video_provider": rec_video,
        "confidence": confidence,
        "discovered_models": discovered_models,
        "probes": probes,
        "summary": summary,
    }
