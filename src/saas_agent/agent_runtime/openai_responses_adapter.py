"""OpenAI Responses API Adapter with full Provider Native Tools, Citations & Streaming support.

Extends ADK's ``OpenAIResponsesLlm`` inside ``saas_agent.agent_runtime`` without
mutating upstream ``adk-python`` internals:
1. Declares ``LlmCapabilities(output_schema_and_tools=True)`` so ADK does not
   inject ``SetModelResponseTool`` when ``output_schema`` is paired with tools.
2. Merges ADK ``FunctionDeclaration`` tools, ``ProviderNativeTool`` entries
   (``web_search``, ``code_interpreter``, ``file_search``, ``remote_mcp``,
   ``image_generation``, ``custom``), and ``extra_request_args['tools']``
   instead of dropping non-function tools or overwriting them.
3. Parses OpenAI Responses API server-side tool output items
   (``web_search_call``, ``code_interpreter_call``, ``file_search_call``,
   ``mcp_call``, ``mcp_list_tools``, ``mcp_approval_request``,
   ``image_generation_call``), text annotations (``url_citation``,
   ``file_citation``, ``container_file_citation``, ``file_path``), and their
   corresponding SSE streaming events into standard ADK ``LlmResponse`` fields
   (``parts``, ``grounding_metadata``, ``citation_metadata``, ``custom_metadata``).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, Mapping
import copy
import inspect
import json
import logging
from typing import Any, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

from google.adk.integrations.openai._openai_responses_llm import (
    AzureOpenAIResponsesLlm,
    OpenAIResponsesLlm,
    _CallIdSanitizer,
    _content_to_response_input_items,
    _function_call_part,
    _function_declaration_to_response_tool,
    _get_value,
    _loads_json_object,
    _map_finish_reason,
    _message_content_parts,
    _reasoning_parts,
    _StreamAccumulator,
    _to_dict,
    _tool_choice,
    _usage_metadata,
)
from google.adk.models._capabilities import LlmCapabilities
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
try:
    from google.adk.utils._schema_utils import fenced_tool_names
except ImportError:
    def fenced_tool_names(_llm_request: LlmRequest) -> frozenset[str]:
        return frozenset()


def _supports_keyword_arg(fn: Any, param_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return param_name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


_RESPONSE_TOOL_SUPPORTS_FENCED: bool = _supports_keyword_arg(
    _function_declaration_to_response_tool,
    "fenced",
)
from google.genai import types
from typing_extensions import override

from saas_agent.agent_runtime.model_router import (
    iter_openai_stream_with_retry,
    prepare_llm_request_inline_attachments,
)
from saas_agent.agent_runtime.provider_tools import (
    SUPPORTED_OPENAI_RESPONSES_CAPABILITIES,
    get_request_provider_tools,
    to_openai_responses_tool_param,
)

# Streaming event prefixes/names for OpenAI Responses server-side native tools.
_NATIVE_STREAM_EVENT_SPECS: dict[str, tuple[str, str]] = {
    # Web search
    "response.web_search_call.in_progress": ("web_search", "in_progress"),
    "response.web_search_call.searching": ("web_search", "searching"),
    "response.web_search_call.completed": ("web_search", "completed"),
    # File search
    "response.file_search_call.in_progress": ("file_search", "in_progress"),
    "response.file_search_call.searching": ("file_search", "searching"),
    "response.file_search_call.completed": ("file_search", "completed"),
    # Code interpreter
    "response.code_interpreter_call.in_progress": ("code_interpreter", "in_progress"),
    "response.code_interpreter_call.interpreting": ("code_interpreter", "interpreting"),
    "response.code_interpreter_call.completed": ("code_interpreter", "completed"),
    "response.code_interpreter_call_code.delta": ("code_interpreter", "code_delta"),
    "response.code_interpreter_call_code.done": ("code_interpreter", "code_done"),
    # Remote MCP
    "response.mcp_call.in_progress": ("remote_mcp", "in_progress"),
    "response.mcp_call.completed": ("remote_mcp", "completed"),
    "response.mcp_call.failed": ("remote_mcp", "failed"),
    "response.mcp_call_arguments.delta": ("remote_mcp", "arguments_delta"),
    "response.mcp_call_arguments.done": ("remote_mcp", "arguments_done"),
    "response.mcp_list_tools.in_progress": ("remote_mcp_list_tools", "in_progress"),
    "response.mcp_list_tools.completed": ("remote_mcp_list_tools", "completed"),
    "response.mcp_list_tools.failed": ("remote_mcp_list_tools", "failed"),
    # Image generation
    "response.image_generation_call.in_progress": ("image_generation", "in_progress"),
    "response.image_generation_call.generating": ("image_generation", "generating"),
    "response.image_generation_call.completed": ("image_generation", "completed"),
    "response.image_generation_call.partial_image": ("image_generation", "partial_image"),
    # Text annotation
    "response.output_text.annotation.added": ("annotation", "added"),
}

_NATIVE_OUTPUT_ITEM_TYPE_MAP: dict[str, str] = {
    "web_search_call": "web_search",
    "file_search_call": "file_search",
    "code_interpreter_call": "code_interpreter",
    "mcp_call": "remote_mcp",
    "mcp_list_tools": "remote_mcp_list_tools",
    "mcp_approval_request": "mcp_approval_request",
    "image_generation_call": "image_generation",
}


def _tool_dedup_key(tool_payload: Mapping[str, Any]) -> tuple[str, str]:
    t_type = str(tool_payload.get("type") or "")
    if t_type == "function":
        return ("function", str(tool_payload.get("name") or ""))
    if t_type == "mcp":
        return ("mcp", str(tool_payload.get("server_label") or ""))
    if t_type == "file_search":
        vs = ",".join(str(x) for x in (tool_payload.get("vector_store_ids") or []))
        return ("file_search", vs)
    return (t_type, t_type)


def _merge_tool_lists(*tool_groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    index_by_key: dict[tuple[str, str], int] = {}
    for group in tool_groups:
        for raw in group:
            item = copy.deepcopy(dict(raw))
            key = _tool_dedup_key(item)
            if key in index_by_key:
                merged[index_by_key[key]] = item
            else:
                index_by_key[key] = len(merged)
                merged.append(item)
    return merged


def _extract_adk_tools_from_config(
    config: types.GenerateContentConfig,
    *,
    fenced_names: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Extract ADK FunctionDeclarations and any Gemini-shaped built-in tools."""
    out: list[dict[str, Any]] = []
    for configured_tool in config.tools or []:
        if not isinstance(configured_tool, types.Tool):
            continue
        if configured_tool.function_declarations:
            for fd in configured_tool.function_declarations:
                if _RESPONSE_TOOL_SUPPORTS_FENCED:
                    tool_param = _function_declaration_to_response_tool(
                        fd,
                        fenced=bool(fd.name and fd.name in fenced_names),
                    )
                else:
                    tool_param = _function_declaration_to_response_tool(fd)
                out.append(dict(tool_param))
        if getattr(configured_tool, "google_search", None) is not None:
            out.append({"type": "web_search"})
        if getattr(configured_tool, "code_execution", None) is not None:
            out.append({"type": "code_interpreter", "container": {"type": "auto"}})
    return out


def _domain_from_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        return urlparse(url).netloc or None
    except Exception:
        return None


def _decode_data_url_or_b64(raw: str) -> tuple[str, bytes] | None:
    if not raw:
        return None
    if raw.startswith("data:") and ";base64," in raw:
        header, b64_part = raw.split(";base64,", 1)
        mime_type = header[len("data:") :] or "image/png"
        try:
            return mime_type, base64.b64decode(b64_part)
        except Exception:
            return None
    try:
        return "image/png", base64.b64decode(raw)
    except Exception:
        return None


class _ParsedOutputCollector:
    """Collects ADK parts, grounding/citation metadata, native tool events, and usage counts."""

    def __init__(self) -> None:
        self.parts: list[types.Part] = []
        self.web_search_queries: list[str] = []
        self.grounding_chunks: list[types.GroundingChunk] = []
        self.grounding_supports: list[types.GroundingSupport] = []
        self.citations: list[types.Citation] = []
        self.native_tool_events: list[dict[str, Any]] = []
        self.native_annotations: list[dict[str, Any]] = []
        self.reasoning_metadata: list[dict[str, Any]] = []
        self.output_metadata: list[dict[str, Any]] = []
        self.unmapped_output: list[dict[str, Any]] = []
        self._chunk_index_by_uri: dict[str, int] = {}
        self._tool_usage_counts: dict[str, int] = {}
        self._code_interpreter_containers: set[str] = set()

    def _add_web_chunk(self, *, uri: str, title: Optional[str] = None) -> int:
        if uri in self._chunk_index_by_uri:
            return self._chunk_index_by_uri[uri]
        idx = len(self.grounding_chunks)
        self.grounding_chunks.append(
            types.GroundingChunk(
                web=types.GroundingChunkWeb(
                    uri=uri,
                    title=title,
                    domain=_domain_from_url(uri),
                )
            )
        )
        self._chunk_index_by_uri[uri] = idx
        return idx

    def _process_text_annotations(self, content_block: Any, text: str) -> None:
        annotations = _get_value(content_block, "annotations", []) or []
        for ann in annotations:
            ann_dict = _to_dict(ann)
            if not ann_dict:
                continue
            self.native_annotations.append(ann_dict)
            ann_type = ann_dict.get("type")
            start_idx = ann_dict.get("start_index")
            end_idx = ann_dict.get("end_index")

            if ann_type == "url_citation":
                url = str(ann_dict.get("url") or "")
                title = ann_dict.get("title")
                if url:
                    chunk_idx = self._add_web_chunk(uri=url, title=title)
                    segment_text: Optional[str] = None
                    if (
                        isinstance(start_idx, int)
                        and isinstance(end_idx, int)
                        and 0 <= start_idx <= end_idx <= len(text)
                    ):
                        segment_text = text[start_idx:end_idx]
                    self.grounding_supports.append(
                        types.GroundingSupport(
                            segment=types.Segment(
                                start_index=start_idx,
                                end_index=end_idx,
                                text=segment_text,
                            ),
                            grounding_chunk_indices=[chunk_idx],
                        )
                    )
                    self.citations.append(
                        types.Citation(
                            uri=url,
                            title=title,
                            start_index=start_idx,
                            end_index=end_idx,
                        )
                    )
            elif ann_type in (
                "file_citation",
                "container_file_citation",
                "file_path",
            ):
                title = ann_dict.get("filename") or ann_dict.get("file_id")
                self.citations.append(
                    types.Citation(
                        title=str(title) if title else None,
                        start_index=start_idx if isinstance(start_idx, int) else None,
                        end_index=end_idx if isinstance(end_idx, int) else None,
                    )
                )

    def process_item(self, item: Any) -> None:
        item_type = _get_value(item, "type")
        if item_type:
            self.output_metadata.append(_to_dict(item))

        if item_type == "message":
            self.parts.extend(_message_content_parts(item))
            for content_block in _get_value(item, "content", []) or []:
                c_type = _get_value(content_block, "type")
                text = _get_value(content_block, "text") or ""
                if c_type == "output_text" or hasattr(content_block, "annotations") or (
                    isinstance(content_block, Mapping) and "annotations" in content_block
                ):
                    self._process_text_annotations(content_block, text)
            return

        if item_type == "function_call":
            self.parts.append(_function_call_part(item))
            return

        if item_type == "reasoning":
            reasoning, metadata = _reasoning_parts(item)
            self.parts.extend(reasoning)
            if metadata:
                self.reasoning_metadata.append(metadata)
            return

        if item_type == "web_search_call":
            self._handle_web_search_call(item)
            return

        if item_type == "file_search_call":
            self._handle_file_search_call(item)
            return

        if item_type == "code_interpreter_call":
            self._handle_code_interpreter_call(item)
            return

        if item_type == "mcp_call":
            self._handle_mcp_call(item)
            return

        if item_type == "mcp_list_tools":
            self._handle_mcp_list_tools(item)
            return

        if item_type == "mcp_approval_request":
            self._handle_mcp_approval_request(item)
            return

        if item_type == "image_generation_call":
            self._handle_image_generation_call(item)
            return

        self.unmapped_output.append(_to_dict(item))

    def _handle_web_search_call(self, item: Any) -> None:
        self._tool_usage_counts["web_search_calls"] = (
            self._tool_usage_counts.get("web_search_calls", 0) + 1
        )
        action = _to_dict(_get_value(item, "action"))
        query = action.get("query")
        if isinstance(query, str) and query and query not in self.web_search_queries:
            self.web_search_queries.append(query)
        for q in action.get("queries") or []:
            if isinstance(q, str) and q and q not in self.web_search_queries:
                self.web_search_queries.append(q)
        for src in action.get("sources") or []:
            if isinstance(src, Mapping) and src.get("url"):
                self._add_web_chunk(
                    uri=str(src["url"]),
                    title=str(src["title"]) if src.get("title") else None,
                )
        self.native_tool_events.append(
            {
                "tool_type": "web_search",
                "call_id": _get_value(item, "id"),
                "status": _get_value(item, "status"),
                "action": action,
            }
        )

    def _handle_file_search_call(self, item: Any) -> None:
        self._tool_usage_counts["file_search_calls"] = (
            self._tool_usage_counts.get("file_search_calls", 0) + 1
        )
        queries = list(_get_value(item, "queries", []) or [])
        raw_results = _get_value(item, "results", []) or []
        results = [_to_dict(r) for r in raw_results]
        for res in results:
            title = res.get("filename") or res.get("file_id")
            text = res.get("text")
            if title or text:
                self.grounding_chunks.append(
                    types.GroundingChunk(
                        retrieved_context=types.GroundingChunkRetrievedContext(
                            title=str(title) if title else None,
                            text=str(text) if text else None,
                            uri=f"openai://file/{res['file_id']}" if res.get("file_id") else None,
                        )
                    )
                )
        self.native_tool_events.append(
            {
                "tool_type": "file_search",
                "call_id": _get_value(item, "id"),
                "status": _get_value(item, "status"),
                "queries": queries,
                "results": results,
            }
        )

    def _handle_code_interpreter_call(self, item: Any) -> None:
        self._tool_usage_counts["code_interpreter_calls"] = (
            self._tool_usage_counts.get("code_interpreter_calls", 0) + 1
        )
        container_id = _get_value(item, "container_id")
        if container_id:
            self._code_interpreter_containers.add(str(container_id))
        status = _get_value(item, "status")
        code = _get_value(item, "code")
        if code:
            self.parts.append(
                types.Part(
                    executable_code=types.ExecutableCode(
                        language=types.Language.PYTHON,
                        code=str(code),
                    )
                )
            )
        outputs_raw = _get_value(item, "outputs", []) or []
        outputs_serialized: list[dict[str, Any]] = []
        outcome = (
            types.Outcome.OUTCOME_FAILED
            if status == "failed"
            else types.Outcome.OUTCOME_OK
        )
        for out in outputs_raw:
            out_dict = _to_dict(out)
            outputs_serialized.append(out_dict)
            out_type = out_dict.get("type")
            if out_type == "logs":
                logs_text = str(out_dict.get("logs") or "")
                self.parts.append(
                    types.Part(
                        code_execution_result=types.CodeExecutionResult(
                            outcome=outcome,
                            output=logs_text,
                        )
                    )
                )
            elif out_type == "image":
                img_url = str(out_dict.get("url") or "")
                if img_url.startswith("data:"):
                    decoded = _decode_data_url_or_b64(img_url)
                    if decoded:
                        mime, raw_bytes = decoded
                        self.parts.append(
                            types.Part(
                                inline_data=types.Blob(mime_type=mime, data=raw_bytes)
                            )
                        )
                elif img_url:
                    self.parts.append(
                        types.Part(
                            file_data=types.FileData(
                                file_uri=img_url,
                                mime_type="image/png",
                            )
                        )
                    )
        self.native_tool_events.append(
            {
                "tool_type": "code_interpreter",
                "call_id": _get_value(item, "id"),
                "status": status,
                "container_id": container_id,
                "code": code,
                "outputs": outputs_serialized,
            }
        )

    def _handle_mcp_call(self, item: Any) -> None:
        self._tool_usage_counts["remote_mcp_calls"] = (
            self._tool_usage_counts.get("remote_mcp_calls", 0) + 1
        )
        self.native_tool_events.append(
            {
                "tool_type": "remote_mcp",
                "call_id": _get_value(item, "id"),
                "server_label": _get_value(item, "server_label"),
                "name": _get_value(item, "name"),
                "arguments": _get_value(item, "arguments"),
                "output": _get_value(item, "output"),
                "error": _get_value(item, "error"),
                "status": _get_value(item, "status"),
                "approval_request_id": _get_value(item, "approval_request_id"),
            }
        )

    def _handle_mcp_list_tools(self, item: Any) -> None:
        raw_tools = _get_value(item, "tools", []) or []
        self.native_tool_events.append(
            {
                "tool_type": "remote_mcp_list_tools",
                "call_id": _get_value(item, "id"),
                "server_label": _get_value(item, "server_label"),
                "tools": [_to_dict(t) for t in raw_tools],
                "error": _get_value(item, "error"),
            }
        )

    def _handle_mcp_approval_request(self, item: Any) -> None:
        self.native_tool_events.append(
            {
                "tool_type": "mcp_approval_request",
                "approval_request_id": _get_value(item, "id"),
                "server_label": _get_value(item, "server_label"),
                "name": _get_value(item, "name"),
                "arguments": _get_value(item, "arguments"),
            }
        )

    def _handle_image_generation_call(self, item: Any) -> None:
        self._tool_usage_counts["image_generation_calls"] = (
            self._tool_usage_counts.get("image_generation_calls", 0) + 1
        )
        result_b64 = _get_value(item, "result")
        if isinstance(result_b64, str) and result_b64:
            decoded = _decode_data_url_or_b64(result_b64)
            if decoded:
                mime, raw_bytes = decoded
                self.parts.append(
                    types.Part(inline_data=types.Blob(mime_type=mime, data=raw_bytes))
                )
        self.native_tool_events.append(
            {
                "tool_type": "image_generation",
                "call_id": _get_value(item, "id"),
                "status": _get_value(item, "status"),
                "has_result": bool(result_b64),
            }
        )

    def build_grounding_metadata(self) -> Optional[types.GroundingMetadata]:
        if (
            not self.web_search_queries
            and not self.grounding_chunks
            and not self.grounding_supports
        ):
            return None
        return types.GroundingMetadata(
            web_search_queries=self.web_search_queries or None,
            grounding_chunks=self.grounding_chunks or None,
            grounding_supports=self.grounding_supports or None,
        )

    def build_citation_metadata(self) -> Optional[types.CitationMetadata]:
        if not self.citations:
            return None
        return types.CitationMetadata(citations=self.citations)

    def build_provider_tool_usage(self) -> Optional[dict[str, Any]]:
        if not self._tool_usage_counts and not self._code_interpreter_containers:
            return None
        usage = dict(self._tool_usage_counts)
        if self._code_interpreter_containers:
            usage["code_interpreter_containers"] = sorted(
                self._code_interpreter_containers
            )
        return usage

    def ensure_actionable_parts_for_native_events(self) -> None:
        """Ensure responses carrying only ``mcp_approval_request`` survive ADK empty-response policy."""
        if self.parts or not self.native_tool_events:
            return
        approvals = [
            evt
            for evt in self.native_tool_events
            if evt.get("tool_type") == "mcp_approval_request"
        ]
        if approvals:
            summary = "; ".join(
                f"{a.get('server_label')}.{a.get('name')} ({a.get('approval_request_id')})"
                for a in approvals
            )
            self.parts.append(
                types.Part.from_text(
                    text=f"Approval required for remote MCP tool call: {summary}"
                )
            )


def _response_to_llm_response_saas(
    response: Any,
    *,
    include_response_metadata: bool = True,
) -> LlmResponse:
    """Convert an OpenAI Responses API object/dict to an enriched ADK ``LlmResponse``."""
    collector = _ParsedOutputCollector()
    for item in _get_value(response, "output", []) or []:
        collector.process_item(item)
    collector.ensure_actionable_parts_for_native_events()

    usage = _get_value(response, "usage")
    custom_metadata: dict[str, Any] = {}
    if include_response_metadata:
        openai_meta: dict[str, Any] = {
            "id": _get_value(response, "id"),
            "status": _get_value(response, "status"),
            "output": collector.output_metadata,
        }
        if usage:
            openai_meta["usage"] = _to_dict(usage)
        if collector.reasoning_metadata:
            openai_meta["reasoning"] = collector.reasoning_metadata
        if collector.unmapped_output:
            openai_meta["unmapped_output"] = collector.unmapped_output
        custom_metadata["openai_response"] = openai_meta

    if collector.native_tool_events:
        custom_metadata["provider_native_tool_events"] = collector.native_tool_events
    if collector.native_annotations:
        custom_metadata["provider_native_annotations"] = collector.native_annotations
    tool_usage = collector.build_provider_tool_usage()
    if tool_usage:
        custom_metadata["provider_tool_usage"] = tool_usage

    finish_reason = _map_finish_reason(response)
    llm_response = LlmResponse(
        content=types.Content(role="model", parts=collector.parts)
        if collector.parts
        else None,
        grounding_metadata=collector.build_grounding_metadata(),
        citation_metadata=collector.build_citation_metadata(),
        usage_metadata=_usage_metadata(usage),
        finish_reason=finish_reason,
        model_version=_get_value(response, "model"),
        interaction_id=_get_value(response, "id"),
        custom_metadata=custom_metadata or None,
    )
    if finish_reason and finish_reason != types.FinishReason.STOP:
        error = _get_value(response, "error") or _get_value(
            response, "incomplete_details"
        )
        llm_response.error_code = finish_reason
        llm_response.error_message = json.dumps(_to_dict(error)) if error else None
    return llm_response


def _extract_native_item_summary_fields(
    tool_type: str,
    item_dict: Mapping[str, Any],
) -> dict[str, Any]:
    """Extract normalized top-level summary fields for streaming native-tool payloads."""
    summary: dict[str, Any] = {}
    item_id = item_dict.get("id")
    if item_id:
        summary["call_id"] = item_id
    status = item_dict.get("status")
    if status:
        summary["status"] = status

    if tool_type == "web_search":
        raw_action = item_dict.get("action")
        if isinstance(raw_action, Mapping):
            action_dict = _to_dict(raw_action)
            summary["action"] = action_dict
            queries: list[str] = []
            q_single = action_dict.get("query")
            if isinstance(q_single, str) and q_single.strip():
                queries.append(q_single.strip())
            for q in action_dict.get("queries") or ():
                if isinstance(q, str) and q.strip() and q.strip() not in queries:
                    queries.append(q.strip())
            if queries:
                summary["query"] = queries[0]
                summary["queries"] = queries
            sources: list[dict[str, Any]] = []
            for src in action_dict.get("sources") or ():
                if isinstance(src, Mapping) and src.get("url"):
                    entry: dict[str, Any] = {"url": str(src["url"])}
                    if src.get("title"):
                        entry["title"] = str(src["title"])
                    sources.append(entry)
            if sources:
                summary["sources"] = sources
    elif tool_type == "file_search":
        raw_queries = item_dict.get("queries")
        if isinstance(raw_queries, list):
            queries = [str(q).strip() for q in raw_queries if isinstance(q, str) and q.strip()]
            if queries:
                summary["query"] = queries[0]
                summary["queries"] = queries
        raw_results = item_dict.get("results")
        if isinstance(raw_results, list) and raw_results:
            summary["results"] = [_to_dict(r) for r in raw_results]
    elif tool_type == "code_interpreter":
        for field in ("container_id", "code"):
            val = item_dict.get(field)
            if val is not None:
                summary[field] = val
        raw_outputs = item_dict.get("outputs")
        if isinstance(raw_outputs, list) and raw_outputs:
            summary["outputs"] = [_to_dict(o) for o in raw_outputs]
    elif tool_type in ("remote_mcp", "remote_mcp_list_tools", "mcp_approval_request"):
        for field in ("server_label", "name", "arguments", "output", "error"):
            val = item_dict.get(field)
            if val is not None:
                summary[field] = val
        if tool_type == "mcp_approval_request" and item_dict.get("id"):
            summary["approval_request_id"] = item_dict["id"]
    return summary


class _SaasStreamAccumulator(_StreamAccumulator):
    """Extends ADK's ``_StreamAccumulator`` with server-side native tool & annotation events."""

    def __init__(self, *, include_response_metadata: bool = True) -> None:
        super().__init__(include_response_metadata=include_response_metadata)
        self.stream_annotations: list[dict[str, Any]] = []

    @override
    def process_event(self, event: Any) -> list[LlmResponse]:
        event_type = str(_get_value(event, "type") or "")

        if event_type in _NATIVE_STREAM_EVENT_SPECS:
            responses = self._close_reasoning_stream(event)
            tool_type, phase = _NATIVE_STREAM_EVENT_SPECS[event_type]
            key = self._stream_output_key(event, _get_value(event, "item_id") or tool_type)
            if tool_type != "annotation":
                self._ensure_output_item(key, tool_type)
            payload: dict[str, Any] = {
                "tool_type": tool_type,
                "phase": phase,
                "event_type": event_type,
            }
            for field in (
                "item_id",
                "output_index",
                "content_index",
                "annotation_index",
                "status",
                "partial_image_b64",
                "partial_image_index",
            ):
                val = _get_value(event, field)
                if val is not None:
                    payload[field] = val
            if "item_id" in payload:
                payload["call_id"] = payload["item_id"]
            delta = _get_value(event, "delta")
            if delta is not None:
                payload["delta"] = delta
            code = _get_value(event, "code")
            if code is not None:
                payload["code"] = code
            arguments = _get_value(event, "arguments")
            if arguments is not None:
                payload["arguments"] = arguments
            action = _get_value(event, "action")
            if action is not None:
                action_dict = _to_dict(action)
                if isinstance(action_dict, Mapping):
                    for k, v in _extract_native_item_summary_fields(
                        tool_type, {"action": action_dict}
                    ).items():
                        payload.setdefault(k, v)
            annotation = _get_value(event, "annotation")
            if annotation is not None:
                ann_dict = _to_dict(annotation)
                payload["annotation"] = ann_dict
                self.stream_annotations.append(ann_dict)
            responses.append(
                LlmResponse(
                    partial=True,
                    content=types.Content(role="model", parts=[]),
                    model_version=self.model,
                    interaction_id=self.response_id,
                    custom_metadata={"provider_native_stream_event": payload},
                )
            )
            return responses

        responses = super().process_event(event)

        # Attach lossless raw function_call streaming metadata for incremental AG-UI TOOL_CALL_* emission.
        fc_stream_meta: dict[str, Any] | None = None
        if event_type in ("response.output_item.added", "response.output_item.done"):
            item = _get_value(event, "item")
            item_type = str(_get_value(item, "type") or "")
            if item_type == "function_call":
                key = self._stream_output_key(event, _get_value(item, "call_id"))
                call = self.function_calls.get(key) or {}
                call_id = str(
                    call.get("call_id")
                    or _get_value(item, "call_id")
                    or _get_value(item, "id")
                    or key
                )
                call_name = str(call.get("name") or _get_value(item, "name") or "")
                fc_stream_meta = {
                    "call_id": call_id,
                    "name": call_name,
                    "phase": "start" if event_type.endswith(".added") else "end",
                    "delta": "",
                }
        elif event_type == "response.function_call_arguments.delta":
            key = self._stream_output_key(event, _get_value(event, "call_id"))
            call = self.function_calls.get(key) or {}
            call_id = str(call.get("call_id") or _get_value(event, "call_id") or key)
            call_name = str(call.get("name") or _get_value(event, "name") or "")
            arg_delta = str(_get_value(event, "delta") or "")
            fc_stream_meta = {
                "call_id": call_id,
                "name": call_name,
                "phase": "delta",
                "delta": arg_delta,
            }
        elif event_type == "response.function_call_arguments.done":
            key = self._stream_output_key(event, _get_value(event, "call_id"))
            call = self.function_calls.get(key) or {}
            call_id = str(call.get("call_id") or _get_value(event, "call_id") or key)
            call_name = str(call.get("name") or _get_value(event, "name") or "")
            fc_stream_meta = {
                "call_id": call_id,
                "name": call_name,
                "phase": "end",
                "delta": "",
            }

        if fc_stream_meta is not None:
            attached = False
            for resp in reversed(responses):
                content = getattr(resp, "content", None)
                parts = getattr(content, "parts", None) or ()
                if any(getattr(p, "function_call", None) is not None for p in parts):
                    existing_meta = dict(resp.custom_metadata) if isinstance(resp.custom_metadata, dict) else {}
                    existing_meta["saas_streaming_fc"] = fc_stream_meta
                    resp.custom_metadata = existing_meta
                    attached = True
                    break
            if not attached:
                responses.append(
                    LlmResponse(
                        partial=True,
                        content=types.Content(role="model", parts=[]),
                        model_version=self.model,
                        interaction_id=self.response_id,
                        custom_metadata={"saas_streaming_fc": fc_stream_meta},
                    )
                )

        if event_type in ("response.output_item.added", "response.output_item.done"):
            item = _get_value(event, "item")
            item_type = str(_get_value(item, "type") or "")
            mapped_tool = _NATIVE_OUTPUT_ITEM_TYPE_MAP.get(item_type)
            if mapped_tool:
                phase = "added" if event_type.endswith(".added") else "done"
                item_dict = _to_dict(item)
                payload = {
                    "tool_type": mapped_tool,
                    "phase": phase,
                    "event_type": event_type,
                    "item": item_dict,
                }
                if isinstance(item_dict, Mapping):
                    payload.update(_extract_native_item_summary_fields(mapped_tool, item_dict))
                output_index = _get_value(event, "output_index")
                if output_index is not None:
                    payload["output_index"] = output_index
                responses.append(
                    LlmResponse(
                        partial=True,
                        content=types.Content(role="model", parts=[]),
                        model_version=self.model,
                        interaction_id=self.response_id,
                        custom_metadata={"provider_native_stream_event": payload},
                    )
                )
        return responses

    @override
    def final_response(self) -> LlmResponse | None:
        if self.failed:
            return None
        if self.response:
            resp = _response_to_llm_response_saas(
                self.response,
                include_response_metadata=self.include_response_metadata,
            )
            resp.partial = False
            return resp

        collector = _ParsedOutputCollector()
        for key in self.output_order:
            item = self.output_items[key]
            done_item = item.get("done_item")
            item_type = (
                _get_value(done_item, "type") if done_item else item.get("type")
            )
            if done_item is not None:
                if item_type in _NATIVE_OUTPUT_ITEM_TYPE_MAP or item_type in (
                    "message",
                    "reasoning",
                ):
                    collector.process_item(done_item)
                    continue
            if item_type == "reasoning":
                reasoning_text = self._assembled_text(item, "reasoning")
                if reasoning_text:
                    collector.parts.append(types.Part(text=reasoning_text, thought=True))
            elif item_type == "message":
                text = self._assembled_text(item, "text")
                if text:
                    collector.parts.append(types.Part.from_text(text=text))
            elif item_type == "function_call" and key in self.function_calls:
                collector.parts.append(self._function_call_part_from_accumulator(key))
        for key in self.function_calls:
            if key not in self.output_items:
                collector.parts.append(self._function_call_part_from_accumulator(key))
        collector.ensure_actionable_parts_for_native_events()

        if (
            not collector.parts
            and not collector.native_tool_events
            and not collector.grounding_chunks
            and not collector.web_search_queries
        ):
            return None

        custom_metadata: dict[str, Any] = {}
        if collector.native_tool_events:
            custom_metadata["provider_native_tool_events"] = collector.native_tool_events
        if collector.native_annotations:
            custom_metadata["provider_native_annotations"] = collector.native_annotations
        elif self.stream_annotations:
            custom_metadata["provider_native_annotations"] = list(self.stream_annotations)
        tool_usage = collector.build_provider_tool_usage()
        if tool_usage:
            custom_metadata["provider_tool_usage"] = tool_usage

        return LlmResponse(
            content=types.Content(role="model", parts=collector.parts)
            if collector.parts
            else None,
            grounding_metadata=collector.build_grounding_metadata(),
            citation_metadata=collector.build_citation_metadata(),
            partial=False,
            finish_reason=types.FinishReason.STOP,
            interaction_id=self.response_id,
            model_version=self.model,
            usage_metadata=_usage_metadata(self.usage),
            custom_metadata=custom_metadata or None,
        )


_NON_STREAM_FALLBACK_MARKERS: tuple[str, ...] = (
    "no available accounts",
    "stream must be true",
    "stream must be set to true",
    "streaming is required",
    "only streaming",
    "only stream",
    "non-streaming is not supported",
    "non-stream is not supported",
)

_STREAM_REQUIRED_QUALIFIERS: tuple[str, ...] = (
    "must",
    "only",
    "required",
    "unsupported",
    "not supported",
)


def _should_fallback_non_stream_to_stream(
    exc: BaseException, kwargs: Mapping[str, Any]
) -> bool:
    """Return True when a non-streaming Responses call should retry via SSE aggregation."""
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt)):
        return False
    if kwargs.get("service_tier") == "deferred" or kwargs.get("background") is True:
        return False

    import openai

    if not isinstance(exc, openai.APIError):
        return False

    text_parts: list[str] = [str(exc)]
    body = getattr(exc, "body", None)
    if isinstance(body, Mapping):
        raw_message = body.get("message")
        if raw_message is not None:
            text_parts.append(str(raw_message))
        raw_error = body.get("error")
        if isinstance(raw_error, Mapping):
            nested_message = raw_error.get("message")
            if nested_message is not None:
                text_parts.append(str(nested_message))
        elif raw_error is not None:
            text_parts.append(str(raw_error))

    combined = " ".join(text_parts).lower()
    if any(marker in combined for marker in _NON_STREAM_FALLBACK_MARKERS):
        return True
    if ("stream=true" in combined or "stream: true" in combined) and any(
        qualifier in combined for qualifier in _STREAM_REQUIRED_QUALIFIERS
    ):
        return True
    return False


class _SaasOpenAIResponsesMixin:
    """Shared mixin adding Provider Native Tools, Citations, and MCP Approval support."""

    @property
    @override
    def capabilities(self) -> LlmCapabilities:
        return LlmCapabilities(output_schema_and_tools=True)

    @property
    def provider_native_capabilities(self) -> frozenset[str]:
        return SUPPORTED_OPENAI_RESPONSES_CAPABILITIES

    @override
    def _get_response_input(self, llm_request: LlmRequest) -> list[Any]:
        llm_request = prepare_llm_request_inline_attachments(
            llm_request,
            extract_pdf=False,
            replace_unsupported_binary=True,
        )
        items: list[Any] = []
        sanitizer = _CallIdSanitizer()
        for content in llm_request.contents or []:
            remaining_parts: list[types.Part] = []
            for part in content.parts or []:
                fc = getattr(part, "function_call", None)
                fr = getattr(part, "function_response", None)
                if fc is not None and fc.name == "openai_mcp_approval":
                    if remaining_parts:
                        items.extend(
                            _content_to_response_input_items(
                                types.Content(role=content.role, parts=remaining_parts),
                                sanitizer,
                            )
                        )
                        remaining_parts.clear()
                    args = fc.args if isinstance(fc.args, Mapping) else {}
                    raw_args = args.get("arguments")
                    items.append(
                        {
                            "type": "mcp_approval_request",
                            "id": str(args.get("approval_request_id") or fc.id or ""),
                            "server_label": str(args.get("server_label") or ""),
                            "name": str(args.get("name") or ""),
                            "arguments": (
                                raw_args
                                if isinstance(raw_args, str)
                                else json.dumps(raw_args or {})
                            ),
                        }
                    )
                elif fr is not None and fr.name == "openai_mcp_approval":
                    if remaining_parts:
                        items.extend(
                            _content_to_response_input_items(
                                types.Content(role=content.role, parts=remaining_parts),
                                sanitizer,
                            )
                        )
                        remaining_parts.clear()
                    resp = fr.response if isinstance(fr.response, Mapping) else {}
                    approval_item: dict[str, Any] = {
                        "type": "mcp_approval_response",
                        "approval_request_id": str(
                            resp.get("approval_request_id") or fr.id or ""
                        ),
                        "approve": bool(resp.get("approve", False)),
                    }
                    if resp.get("reason") is not None:
                        approval_item["reason"] = str(resp["reason"])
                    items.append(approval_item)
                else:
                    remaining_parts.append(part)
            if remaining_parts:
                items.extend(
                    _content_to_response_input_items(
                        types.Content(role=content.role, parts=remaining_parts),
                        sanitizer,
                    )
                )
        return items

    @override
    def _get_response_create_kwargs(
        self, llm_request: LlmRequest, *, stream: bool
    ) -> dict[str, Any]:
        config = llm_request.config or types.GenerateContentConfig()
        fenced_names = fenced_tool_names(llm_request)
        adk_tools = _extract_adk_tools_from_config(config, fenced_names=fenced_names)
        native_tools = [
            to_openai_responses_tool_param(pt)
            for pt in get_request_provider_tools(llm_request)
        ]
        raw_extra_tools = self.extra_request_args.get("tools")
        extra_tools = (
            [dict(t) for t in raw_extra_tools if isinstance(t, Mapping)]
            if isinstance(raw_extra_tools, list)
            else []
        )
        merged_tools = _merge_tool_lists(adk_tools, native_tools, extra_tools)

        # Strip non-function tools from the config copy passed to base class so
        # base `_apply_config` does not emit spurious "no function declarations" warnings.
        filtered_tools: list[types.Tool] = [
            t
            for t in (config.tools or [])
            if isinstance(t, types.Tool) and t.function_declarations
        ]
        sanitized_config = config.model_copy(
            update={"tools": filtered_tools or None}
        )
        sanitized_request = llm_request.model_copy(update={"config": sanitized_config})

        kwargs = super()._get_response_create_kwargs(sanitized_request, stream=stream)
        if merged_tools:
            kwargs["tools"] = merged_tools
            if "tool_choice" not in kwargs:
                choice = _tool_choice(config)
                if choice:
                    kwargs["tool_choice"] = choice
        else:
            kwargs.pop("tools", None)
        return kwargs

    @override
    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        kwargs = self._get_response_create_kwargs(llm_request, stream=stream)
        client = self._openai_client
        model_name = str(kwargs.get("model") or getattr(self, "model", ""))
        if not stream:
            try:
                response = await client.responses.create(**kwargs)
            except Exception as exc:
                if not _should_fallback_non_stream_to_stream(exc, kwargs):
                    raise
                logger.warning(
                    "OpenAI Responses non-streaming call failed for model=%s (%s); "
                    "falling back to streaming aggregation.",
                    model_name,
                    exc,
                )
                stream_kwargs = self._get_response_create_kwargs(llm_request, stream=True)

                async def _open_fallback_stream() -> Any:
                    return await client.responses.create(**dict(stream_kwargs))

                async def _consume_non_stream_fallback(
                    response_stream: Any,
                ) -> AsyncGenerator[LlmResponse, None]:
                    accumulator = _SaasStreamAccumulator(
                        include_response_metadata=self.include_response_metadata
                    )
                    failure_response: LlmResponse | None = None
                    async for event in response_stream:
                        for emitted in accumulator.process_event(event):
                            if emitted.error_code is not None and not emitted.partial:
                                failure_response = emitted
                    final_response = accumulator.final_response()
                    if final_response is not None:
                        yield final_response
                    elif failure_response is not None:
                        yield failure_response

                async for resp in iter_openai_stream_with_retry(
                    _open_fallback_stream,
                    _consume_non_stream_fallback,
                    model_name=model_name,
                    max_retries=getattr(self, "stream_max_retries", 2),
                    initial_delay=getattr(self, "stream_retry_initial_delay_seconds", 0.8),
                    max_delay=getattr(self, "stream_retry_max_delay_seconds", 4.0),
                ):
                    yield resp
                return

            yield _response_to_llm_response_saas(
                response,
                include_response_metadata=self.include_response_metadata,
            )
            return

        async def _open_stream() -> Any:
            return await client.responses.create(**dict(kwargs))

        async def _consume_stream(
            response_stream: Any,
        ) -> AsyncGenerator[LlmResponse, None]:
            accumulator = _SaasStreamAccumulator(
                include_response_metadata=self.include_response_metadata
            )
            async for event in response_stream:
                for response in accumulator.process_event(event):
                    yield response
            final_response = accumulator.final_response()
            if final_response:
                yield final_response

        async for resp in iter_openai_stream_with_retry(
            _open_stream,
            _consume_stream,
            model_name=model_name,
            max_retries=getattr(self, "stream_max_retries", 2),
            initial_delay=getattr(self, "stream_retry_initial_delay_seconds", 0.8),
            max_delay=getattr(self, "stream_retry_max_delay_seconds", 4.0),
        ):
            yield resp


class SaasOpenAIResponsesLlm(_SaasOpenAIResponsesMixin, OpenAIResponsesLlm):
    """Production OpenAI Responses API adapter supporting Provider Native Tools."""

    stream_max_retries: int = 2
    stream_retry_initial_delay_seconds: float = 0.8
    stream_retry_max_delay_seconds: float = 4.0


class SaasAzureOpenAIResponsesLlm(_SaasOpenAIResponsesMixin, AzureOpenAIResponsesLlm):
    """Azure OpenAI Responses API adapter with full Provider Native Tools & Citations parity."""

    stream_max_retries: int = 2
    stream_retry_initial_delay_seconds: float = 0.8
    stream_retry_max_delay_seconds: float = 4.0
