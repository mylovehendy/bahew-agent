"""ADK `BaseLlm` & `BaseLlmConnection` Adapter for OpenAI Realtime & Qwen Omni Realtime (DashScope).

Supports full-duplex WebSocket voice/multimodal sessions (`Runner.run_live`) over
the OpenAI Realtime-compatible event protocol, including:
- Alibaba Cloud DashScope Qwen Omni Realtime (`qwen_realtime` / `qwen3.8-omni-flash-realtime`)
- OpenAI Realtime API (`openai_realtime` / `gpt-realtime`) and compatible gateways
- Bi-directional PCM audio streaming, image frames, server/semantic VAD & barge-in
- Automatic ADK function calling (`response.function_call_arguments.done` -> `conversation.item.create`)
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
import json
import logging
from typing import Any, Literal, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import uuid

from google.adk.models.base_llm import BaseLlm
from google.adk.models.base_llm_connection import BaseLlmConnection, RealtimeInput
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.utils.content_utils import _filter_media_history
from google.genai import types
from pydantic import Field, PrivateAttr
from typing_extensions import override
from websockets.asyncio.client import connect as ws_connect_default

from saas_agent.domain.exceptions import DomainError

logger = logging.getLogger(__name__)

DEFAULT_OPENAI_REALTIME_WS_URL = "wss://api.openai.com/v1/realtime"
DEFAULT_DASHSCOPE_REALTIME_WS_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"


def _normalize_schema_dict(schema: Any) -> Any:
    """Recursively convert Gemini uppercase Schema types (e.g. OBJECT) to JSON Schema lowercase."""
    if isinstance(schema, list):
        return [_normalize_schema_dict(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k == "type" and isinstance(v, str):
            out[k] = v.lower()
        else:
            out[k] = _normalize_schema_dict(v)
    return out


def _serialize_adk_tools_to_realtime(tools: Any) -> list[dict[str, Any]]:
    """Serialize ADK `LlmRequest.config.tools` into OpenAI Realtime function tool declarations."""
    serialized: list[dict[str, Any]] = []
    for tool in tools or ():
        if isinstance(tool, dict):
            if tool.get("type") == "function" and tool.get("name"):
                serialized.append(dict(tool))
            continue
        f_decls = getattr(tool, "function_declarations", None) or ()
        for decl in f_decls:
            name = getattr(decl, "name", None)
            if not name:
                continue
            params: dict[str, Any] = {"type": "object", "properties": {}}
            raw_json_schema = getattr(decl, "parameters_json_schema", None)
            raw_params = getattr(decl, "parameters", None)
            if isinstance(raw_json_schema, dict):
                params = _normalize_schema_dict(raw_json_schema)
            elif raw_params is not None:
                if hasattr(raw_params, "model_dump"):
                    params = _normalize_schema_dict(
                        raw_params.model_dump(exclude_none=True)
                    )
                elif isinstance(raw_params, dict):
                    params = _normalize_schema_dict(raw_params)
            serialized.append(
                {
                    "type": "function",
                    "name": str(name),
                    "description": str(getattr(decl, "description", None) or ""),
                    "parameters": params,
                }
            )
    return serialized


def _extract_system_instruction(llm_request: LlmRequest) -> Optional[str]:
    """Extract plain-text system instructions from an ADK `LlmRequest`."""
    cfg = getattr(llm_request, "config", None)
    if cfg is None:
        return None
    sys_inst = getattr(cfg, "system_instruction", None)
    if sys_inst is None:
        return None
    if isinstance(sys_inst, str):
        return sys_inst.strip() or None
    if isinstance(sys_inst, types.Content):
        texts = [
            p.text for p in (sys_inst.parts or []) if getattr(p, "text", None)
        ]
        joined = "\n".join(texts).strip()
        return joined or None
    return str(sys_inst).strip() or None


def build_realtime_ws_url(
    *,
    provider_flavor: Literal["openai", "dashscope"],
    model: str,
    api_base: Optional[str] = None,
) -> str:
    """Resolve the WebSocket handshake URL with `?model=<model>` query parameter."""
    if api_base and str(api_base).strip():
        raw = str(api_base).strip().rstrip("/")
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        if scheme == "https":
            scheme = "wss"
        elif scheme == "http":
            scheme = "ws"
        elif not scheme:
            scheme = "wss"
        path = parsed.path or ""
        if not path or path == "/":
            path = (
                "/api-ws/v1/realtime"
                if provider_flavor == "dashscope"
                else "/v1/realtime"
            )
        elif not path.endswith("/realtime"):
            path = f"{path.rstrip('/')}/realtime"
        query_items = dict(parse_qsl(parsed.query, keep_blank_values=True))
        if "model" not in query_items and model:
            query_items["model"] = model
        return urlunparse(
            (scheme, parsed.netloc, path, parsed.params, urlencode(query_items), "")
        )

    base = (
        DEFAULT_DASHSCOPE_REALTIME_WS_URL
        if provider_flavor == "dashscope"
        else DEFAULT_OPENAI_REALTIME_WS_URL
    )
    parsed = urlparse(base)
    query_items = {"model": model} if model else {}
    return urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            "",
            urlencode(query_items),
            "",
        )
    )


class OpenAIRealtimeConnection(BaseLlmConnection):
    """ADK `BaseLlmConnection` driving an OpenAI/DashScope Realtime WebSocket session."""

    def __init__(
        self,
        *,
        llm_request: LlmRequest,
        model: str,
        api_key: str,
        provider_flavor: Literal["openai", "dashscope"] = "openai",
        api_base: Optional[str] = None,
        voice: Optional[str] = None,
        modalities: Optional[list[str]] = None,
        input_audio_format: str = "pcm16",
        output_audio_format: str = "pcm16",
        output_sample_rate: int = 24000,
        turn_detection: Optional[dict[str, Any]] = None,
        input_audio_transcription: Optional[dict[str, Any]] = None,
        workspace_id: Optional[str] = None,
        enable_search: Optional[bool] = None,
        extra_headers: Optional[dict[str, str]] = None,
        extra_session_config: Optional[dict[str, Any]] = None,
        ws_connect: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._llm_request = llm_request
        self._model = model
        self._api_key = api_key
        self._provider_flavor = provider_flavor
        self._api_base = api_base
        self._voice = voice
        self._modalities = list(modalities or ["text", "audio"])
        self._input_audio_format = input_audio_format
        self._output_audio_format = output_audio_format
        self._output_sample_rate = output_sample_rate
        self._turn_detection = (
            dict(turn_detection)
            if turn_detection is not None
            else (
                {"type": "server_vad"}
                if provider_flavor == "openai"
                else {"type": "semantic_vad"}
            )
        )
        self._input_audio_transcription = (
            dict(input_audio_transcription)
            if input_audio_transcription is not None
            else {"model": "whisper-1"}
            if provider_flavor == "openai"
            else None
        )
        self._workspace_id = workspace_id
        self._enable_search = enable_search
        self._extra_headers = dict(extra_headers or {})
        self._extra_session_config = dict(extra_session_config or {})
        self._ws_connect = ws_connect or ws_connect_default

        self._ws_cm: Any = None
        self._ws: Any = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._out: asyncio.Queue[Optional[LlmResponse]] = asyncio.Queue()
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._eof = False
        self._response_active = False
        self._audio_buffer_bytes = 0
        self._effective_turn_detection: Optional[dict[str, Any]] = self._turn_detection
        self._effective_voice: Optional[str] = self._voice
        self._effective_input_transcription: Optional[dict[str, Any]] = (
            self._input_audio_transcription
        )
        self._error: Optional[Exception] = None

    def _build_session_payload(
        self,
        *,
        instructions: Optional[str] = None,
        tools: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        session_cfg: dict[str, Any] = {
            "modalities": self._modalities,
            "input_audio_format": self._input_audio_format,
            "output_audio_format": self._output_audio_format,
            **self._extra_session_config,
        }
        if instructions:
            session_cfg["instructions"] = instructions
        if self._effective_voice:
            session_cfg["voice"] = self._effective_voice
        if self._effective_turn_detection is not None:
            session_cfg["turn_detection"] = self._effective_turn_detection
        else:
            session_cfg["turn_detection"] = None
        if self._effective_input_transcription is not None:
            session_cfg["input_audio_transcription"] = self._effective_input_transcription
        if tools is not None:
            session_cfg["tools"] = tools
        if self._enable_search is not None:
            session_cfg["enable_search"] = bool(self._enable_search)
        return session_cfg

    async def open(self) -> None:
        cfg = getattr(self._llm_request, "config", None)
        tools = _serialize_adk_tools_to_realtime(
            getattr(cfg, "tools", None) if cfg is not None else None
        )
        if (
            self._provider_flavor == "dashscope"
            and self._enable_search is True
            and tools
        ):
            raise DomainError(
                "DashScope Qwen Realtime does not allow enabling 'enable_search' and function 'tools' simultaneously"
            )

        live_cfg = getattr(self._llm_request, "live_connect_config", None)
        if live_cfg is not None:
            if self._effective_voice is None:
                sc = getattr(live_cfg, "speech_config", None)
                vc = getattr(sc, "voice_config", None) if sc is not None else None
                pvc = getattr(vc, "prebuilt_voice_config", None) if vc is not None else None
                vname = getattr(pvc, "voice_name", None) if pvc is not None else None
                if vname:
                    self._effective_voice = str(vname)
            rt_cfg = getattr(live_cfg, "realtime_input_config", None)
            aad = (
                getattr(rt_cfg, "automatic_activity_detection", None)
                if rt_cfg is not None
                else None
            )
            if aad is not None and getattr(aad, "disabled", None) is True:
                self._effective_turn_detection = None
            if (
                "input_audio_transcription" in getattr(live_cfg, "model_fields_set", set())
                and getattr(live_cfg, "input_audio_transcription", None) is None
                and self._input_audio_transcription is not None
                and self._provider_flavor == "openai"
            ):
                self._effective_input_transcription = None

        ws_url = build_realtime_ws_url(
            provider_flavor=self._provider_flavor,
            model=self._model,
            api_base=self._api_base,
        )
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._api_key}",
            **self._extra_headers,
        }
        if self._provider_flavor == "openai" and "OpenAI-Beta" not in headers:
            headers["OpenAI-Beta"] = "realtime=v1"
        if self._workspace_id and "X-DashScope-WorkSpace" not in headers:
            headers["X-DashScope-WorkSpace"] = self._workspace_id

        self._ws_cm = self._ws_connect(
            ws_url,
            additional_headers=headers,
            max_size=16 * 1024 * 1024,
        )
        self._ws = await self._ws_cm.__aenter__()

        instructions = _extract_system_instruction(self._llm_request)
        session_payload = self._build_session_payload(
            instructions=instructions,
            tools=tools or None,
        )
        await self._send_json(
            {
                "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                "type": "session.update",
                "session": session_payload,
            }
        )
        self._reader_task = asyncio.create_task(self._reader_loop())

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self._closed or self._ws is None:
            return
        raw = json.dumps(payload, ensure_ascii=False)
        async with self._send_lock:
            if not self._closed and self._ws is not None:
                await self._ws.send(raw)

    async def _reader_loop(self) -> None:
        try:
            async for raw in self._ws:
                if self._closed:
                    break
                if isinstance(raw, (bytes, bytearray)):
                    raw_text = raw.decode("utf-8", errors="replace")
                else:
                    raw_text = str(raw)
                try:
                    evt = json.loads(raw_text)
                except Exception:
                    continue
                if isinstance(evt, dict):
                    for resp in self._map_server_event(evt):
                        await self._out.put(resp)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closed:
                self._error = exc
        finally:
            self._eof = True
            await self._out.put(None)

    def _map_server_event(self, evt: dict[str, Any]) -> list[LlmResponse]:
        evt_type = str(evt.get("type") or "")
        out: list[LlmResponse] = []

        if evt_type == "response.created":
            self._response_active = True
            return out
        if evt_type in ("input_audio_buffer.committed", "input_audio_buffer.cleared"):
            self._audio_buffer_bytes = 0
            return out

        if evt_type in ("response.audio.delta", "response.output_audio.delta"):
            self._response_active = True
            delta_b64 = evt.get("delta") or ""
            if delta_b64:
                audio_bytes = base64.b64decode(delta_b64)
                out.append(
                    LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part(
                                    inline_data=types.Blob(
                                        mime_type=f"audio/pcm;rate={self._output_sample_rate}",
                                        data=audio_bytes,
                                    )
                                )
                            ],
                        ),
                        partial=True,
                    )
                )
        elif evt_type in (
            "response.audio_transcript.delta",
            "response.output_audio_transcript.delta",
        ):
            delta = evt.get("delta")
            if delta:
                out.append(
                    LlmResponse(
                        output_transcription=types.Transcription(
                            text=str(delta), finished=False
                        ),
                        partial=True,
                    )
                )
        elif evt_type in (
            "response.audio_transcript.done",
            "response.output_audio_transcript.done",
        ):
            transcript = evt.get("transcript") or ""
            if transcript:
                out.append(
                    LlmResponse(
                        output_transcription=types.Transcription(
                            text=str(transcript), finished=True
                        ),
                        partial=False,
                    )
                )
        elif evt_type in ("response.text.delta", "response.output_text.delta"):
            self._response_active = True
            delta = evt.get("delta")
            if delta:
                out.append(
                    LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[types.Part.from_text(text=str(delta))],
                        ),
                        partial=True,
                    )
                )
        elif evt_type == "conversation.item.input_audio_transcription.delta":
            delta = evt.get("delta")
            if delta:
                out.append(
                    LlmResponse(
                        input_transcription=types.Transcription(
                            text=str(delta), finished=False
                        ),
                        partial=True,
                    )
                )
        elif evt_type == "conversation.item.input_audio_transcription.completed":
            transcript = evt.get("transcript") or ""
            if transcript:
                out.append(
                    LlmResponse(
                        input_transcription=types.Transcription(
                            text=str(transcript), finished=True
                        ),
                        partial=False,
                    )
                )
        elif evt_type == "input_audio_buffer.speech_started":
            if self._response_active:
                self._response_active = False
                out.append(LlmResponse(interrupted=True))
        elif evt_type == "response.function_call_arguments.done":
            name = str(evt.get("name") or "")
            call_id = str(evt.get("call_id") or f"call_{uuid.uuid4().hex[:8]}")
            raw_args = evt.get("arguments") or "{}"
            try:
                parsed_args = (
                    json.loads(raw_args)
                    if isinstance(raw_args, str)
                    else dict(raw_args)
                )
            except Exception:
                parsed_args = {"raw": str(raw_args)}
            if name:
                out.append(
                    LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part(
                                    function_call=types.FunctionCall(
                                        id=call_id,
                                        name=name,
                                        args=parsed_args,
                                    )
                                )
                            ],
                        ),
                        partial=False,
                    )
                )
        elif evt_type == "response.done":
            self._response_active = False
            resp_obj = evt.get("response") if isinstance(evt.get("response"), dict) else {}
            usage_raw = resp_obj.get("usage") if isinstance(resp_obj.get("usage"), dict) else {}
            usage_meta = None
            if usage_raw:
                in_toks = int(usage_raw.get("input_tokens") or 0)
                out_toks = int(usage_raw.get("output_tokens") or 0)
                tot_toks = int(usage_raw.get("total_tokens") or (in_toks + out_toks))
                in_details = (
                    usage_raw.get("input_token_details")
                    if isinstance(usage_raw.get("input_token_details"), dict)
                    else {}
                )
                out_details = (
                    usage_raw.get("output_token_details")
                    if isinstance(usage_raw.get("output_token_details"), dict)
                    else {}
                )
                cached_raw = in_details.get("cached_tokens")
                reasoning_raw = out_details.get("reasoning_tokens")
                cached_toks = int(cached_raw) if cached_raw is not None else None
                reasoning_toks = int(reasoning_raw) if reasoning_raw is not None else None
                # Avoid double-counting reasoning tokens in _parse_usage_metadata_counts().
                cand_toks = (
                    max(0, out_toks - reasoning_toks)
                    if reasoning_toks is not None and out_toks >= reasoning_toks
                    else out_toks
                )
                usage_kwargs: dict[str, Any] = {
                    "prompt_token_count": in_toks,
                    "candidates_token_count": cand_toks,
                    "total_token_count": tot_toks,
                }
                if cached_toks is not None:
                    usage_kwargs["cached_content_token_count"] = cached_toks
                if reasoning_toks is not None:
                    usage_kwargs["thoughts_token_count"] = reasoning_toks
                usage_meta = types.GenerateContentResponseUsageMetadata(**usage_kwargs)
            status = resp_obj.get("status")
            status_details = (
                resp_obj.get("status_details")
                if isinstance(resp_obj.get("status_details"), dict)
                else {}
            )
            if status == "failed":
                err_info = (
                    status_details.get("error")
                    if isinstance(status_details.get("error"), dict)
                    else {}
                )
                out.append(
                    LlmResponse(
                        error_code=str(err_info.get("code") or "REALTIME_RESPONSE_FAILED"),
                        error_message=str(err_info.get("message") or "Realtime response failed"),
                        turn_complete=True,
                        usage_metadata=usage_meta,
                    )
                )
            elif status == "cancelled":
                out.append(
                    LlmResponse(
                        interrupted=True,
                        turn_complete=True,
                        usage_metadata=usage_meta,
                    )
                )
            elif status == "incomplete":
                reason = str(status_details.get("reason") or "").strip().lower()
                finish_reason = None
                if reason == "max_output_tokens":
                    finish_reason = types.FinishReason.MAX_TOKENS
                elif reason == "content_filter":
                    finish_reason = types.FinishReason.SAFETY
                out.append(
                    LlmResponse(
                        finish_reason=finish_reason,
                        turn_complete=True,
                        usage_metadata=usage_meta,
                    )
                )
            else:
                out.append(
                    LlmResponse(
                        turn_complete=True,
                        usage_metadata=usage_meta,
                    )
                )
        elif evt_type == "error":
            err_obj = evt.get("error") if isinstance(evt.get("error"), dict) else {}
            err_code = str(err_obj.get("code") or "REALTIME_ERROR")
            if err_code in ("response_cancel_not_active", "input_audio_buffer_commit_empty"):
                logger.debug("Ignoring benign realtime protocol error %s: %s", err_code, err_obj.get("message"))
                return out
            out.append(
                LlmResponse(
                    error_code=err_code,
                    error_message=str(err_obj.get("message") or "Realtime upstream error"),
                    turn_complete=True,
                )
            )
        return out

    async def _send_image_payload(self, mime: str, b64: str) -> None:
        if self._provider_flavor == "dashscope":
            await self._send_json(
                {
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "type": "input_image_buffer.append",
                    "image": b64,
                }
            )
            return
        safe_mime = mime or "image/jpeg"
        await self._send_json(
            {
                "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": f"data:{safe_mime};base64,{b64}",
                        }
                    ],
                },
            }
        )

    @override
    async def send_history(self, history: list[types.Content]) -> None:
        filtered = _filter_media_history(history)
        if not filtered:
            return
        last_sent_role: Optional[str] = None
        for msg in filtered:
            text_parts = [
                p.text for p in (msg.parts or []) if getattr(p, "text", None)
            ]
            if not text_parts:
                continue
            role = "assistant" if msg.role == "model" else "user"
            content_type = "text" if role == "assistant" else "input_text"
            await self._send_json(
                {
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": role,
                        "content": [
                            {"type": content_type, "text": "\n".join(text_parts)}
                        ],
                    },
                }
            )
            last_sent_role = msg.role
        if last_sent_role == "user":
            await self._send_json(
                {
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "type": "response.create",
                }
            )

    @override
    async def send_content(self, content: types.Content) -> None:
        await self._send_content_impl(content, trigger_response=True)

    @override
    async def _send_content(
        self, content: types.Content, *, partial: bool = False
    ) -> None:
        await self._send_content_impl(content, trigger_response=not partial)

    async def _send_content_impl(
        self, content: types.Content, *, trigger_response: bool = True
    ) -> None:
        if self._closed:
            return
        parts = content.parts or []
        fn_responses = [
            p.function_response for p in parts if getattr(p, "function_response", None)
        ]
        if fn_responses:
            for fr in fn_responses:
                output_str = (
                    fr.response
                    if isinstance(fr.response, str)
                    else json.dumps(fr.response, ensure_ascii=False, default=str)
                )
                await self._send_json(
                    {
                        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                        "type": "conversation.item.create",
                        "item": {
                            "type": "function_call_output",
                            "call_id": str(fr.id or ""),
                            "output": output_str,
                        },
                    }
                )
            if trigger_response:
                await self._send_json(
                    {
                        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                        "type": "response.create",
                    }
                )
            return

        item_content: list[dict[str, Any]] = []
        for p in parts:
            if getattr(p, "text", None):
                item_content.append({"type": "input_text", "text": str(p.text)})
            elif getattr(p, "inline_data", None) and getattr(p.inline_data, "data", None):
                mime = str(p.inline_data.mime_type or "")
                raw_data = bytes(p.inline_data.data)
                b64 = base64.b64encode(raw_data).decode("ascii")
                if mime.startswith("image/"):
                    await self._send_image_payload(mime, b64)
                elif mime.startswith("audio/"):
                    self._audio_buffer_bytes += len(raw_data)
                    await self._send_json(
                        {
                            "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                            "type": "input_audio_buffer.append",
                            "audio": b64,
                        }
                    )
        if item_content:
            await self._send_json(
                {
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": item_content,
                    },
                }
            )
            if trigger_response:
                await self._send_json(
                    {
                        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                        "type": "response.create",
                    }
                )

    @override
    async def send_realtime(self, blob: RealtimeInput) -> None:
        if self._closed:
            return
        if isinstance(blob, types.ActivityStart):
            if self._response_active:
                self._response_active = False
                await self._send_json(
                    {
                        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                        "type": "response.cancel",
                    }
                )
            return
        if isinstance(blob, types.ActivityEnd):
            if self._audio_buffer_bytes <= 0:
                return
            self._audio_buffer_bytes = 0
            await self._send_json(
                {
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "type": "input_audio_buffer.commit",
                }
            )
            if self._effective_turn_detection is None:
                await self._send_json(
                    {
                        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                        "type": "response.create",
                    }
                )
            return
        if isinstance(blob, types.LiveClientRealtimeInput):
            if blob.audio_stream_end:
                if self._audio_buffer_bytes <= 0:
                    return
                self._audio_buffer_bytes = 0
                await self._send_json(
                    {
                        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                        "type": "input_audio_buffer.commit",
                    }
                )
                if self._effective_turn_detection is None:
                    await self._send_json(
                        {
                            "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                            "type": "response.create",
                        }
                    )
                return
            if blob.text:
                await self._send_content_impl(
                    types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=str(blob.text))],
                    ),
                    trigger_response=True,
                )
                return
            media_blob = blob.audio or blob.video
            if media_blob is None:
                return
            blob = media_blob

        data = getattr(blob, "data", None)
        mime = str(getattr(blob, "mime_type", None) or "")
        if not data:
            return
        raw_len = len(data) if isinstance(data, (bytes, bytearray)) else len(str(data))
        b64 = (
            base64.b64encode(bytes(data)).decode("ascii")
            if isinstance(data, (bytes, bytearray))
            else str(data)
        )
        if mime.startswith("image/"):
            await self._send_image_payload(mime, b64)
        else:
            self._audio_buffer_bytes += raw_len
            await self._send_json(
                {
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "type": "input_audio_buffer.append",
                    "audio": b64,
                }
            )

    @override
    async def send_context_update(
        self,
        *,
        system_instruction: Optional[str] = None,
        tools: Optional[types.ToolListUnion] = None,
    ) -> None:
        if self._closed:
            return
        serialized_tools = (
            _serialize_adk_tools_to_realtime(tools) if tools is not None else None
        )
        if (
            self._provider_flavor == "dashscope"
            and self._enable_search is True
            and serialized_tools
        ):
            raise DomainError(
                "DashScope Qwen Realtime does not allow enabling 'enable_search' and function 'tools' simultaneously"
            )
        session_patch: dict[str, Any] = {}
        if system_instruction is not None:
            session_patch["instructions"] = system_instruction
        if serialized_tools is not None:
            session_patch["tools"] = serialized_tools
        if session_patch:
            await self._send_json(
                {
                    "event_id": f"evt_{uuid.uuid4().hex[:12]}",
                    "type": "session.update",
                    "session": session_patch,
                }
            )

    @override
    async def receive(self) -> AsyncGenerator[LlmResponse, None]:
        if (self._closed or self._eof) and self._out.empty():
            return
        while True:
            item = await self._out.get()
            if item is None:
                self._eof = True
                if self._error is not None:
                    err = self._error
                    self._error = None
                    raise err
                return
            yield item

    @override
    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._reader_task
        if self._ws_cm is not None:
            with suppress(Exception):
                await self._ws_cm.__aexit__(None, None, None)
        elif self._ws is not None:
            with suppress(Exception):
                await self._ws.close()
        await self._out.put(None)


class OpenAIRealtimeLlm(BaseLlm):
    """ADK `BaseLlm` wrapper for OpenAI Realtime & Qwen Omni Realtime (DashScope)."""

    model: str
    api_key: str
    provider_flavor: Literal["openai", "dashscope"] = "openai"
    api_base: Optional[str] = None
    voice: Optional[str] = None
    modalities: list[str] = Field(default_factory=lambda: ["text", "audio"])
    input_audio_format: str = "pcm16"
    output_audio_format: str = "pcm16"
    output_sample_rate: int = 24000
    turn_detection: Optional[dict[str, Any]] = None
    input_audio_transcription: Optional[dict[str, Any]] = None
    workspace_id: Optional[str] = None
    enable_search: Optional[bool] = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    extra_session_config: dict[str, Any] = Field(default_factory=dict)

    _ws_connect: Optional[Callable[..., Any]] = PrivateAttr(default=None)

    def __init__(
        self,
        *,
        ws_connect: Optional[Callable[..., Any]] = None,
        **data: Any,
    ) -> None:
        super().__init__(**data)
        self._ws_connect = ws_connect

    @override
    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        raise DomainError(
            f"Realtime WebSocket model '{self.model}' requires live execution via Runner.run_live()"
        )
        if False:  # pragma: no cover - keeps method an async generator
            yield LlmResponse()

    @asynccontextmanager
    async def connect(
        self, llm_request: LlmRequest
    ) -> AsyncGenerator[BaseLlmConnection, None]:
        conn = OpenAIRealtimeConnection(
            llm_request=llm_request,
            model=self.model,
            api_key=self.api_key,
            provider_flavor=self.provider_flavor,
            api_base=self.api_base,
            voice=self.voice,
            modalities=self.modalities,
            input_audio_format=self.input_audio_format,
            output_audio_format=self.output_audio_format,
            output_sample_rate=self.output_sample_rate,
            turn_detection=self.turn_detection,
            input_audio_transcription=self.input_audio_transcription,
            workspace_id=self.workspace_id,
            enable_search=self.enable_search,
            extra_headers=self.extra_headers,
            extra_session_config=self.extra_session_config,
            ws_connect=self._ws_connect,
        )
        await conn.open()
        try:
            yield conn
        finally:
            await conn.close()
