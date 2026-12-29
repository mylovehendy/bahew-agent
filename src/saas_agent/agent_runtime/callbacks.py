"""Declarative ADK Agent / Model / Tool Callback Registry and Policy Builders.

Provides safe, multi-app-friendly ADK lifecycle callbacks that can be attached
to `LlmAgent` / `BaseAgent` via `agent.config["callbacks"]`, plus a Python
registration hook (`register_agent_callback`) for host extensions.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Optional

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from saas_agent.domain.exceptions import DomainError

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
_PHONE_RE = re.compile(r"\b(?:\+?\d{1,3}[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}\b")
_CITE_TAG_RE = re.compile(r'<cite\s+source\s*=\s*["\']?\s*(src-\d+)\s*["\']?\s*/>')

CALLBACK_REGISTRY: dict[str, dict[str, Callable[..., Any]]] = {
    "before_agent_callback": {},
    "after_agent_callback": {},
    "before_model_callback": {},
    "after_model_callback": {},
    "on_model_error_callback": {},
    "before_tool_callback": {},
    "after_tool_callback": {},
    "on_tool_error_callback": {},
}


def register_agent_callback(
    callback_slot: str,
    name: str,
    fn: Callable[..., Any],
) -> None:
    """Register a named ADK lifecycle callback under a specific callback slot."""
    if callback_slot not in CALLBACK_REGISTRY:
        raise ValueError(f"Unsupported ADK callback slot: '{callback_slot}'")
    key = name.strip().lower()
    if not key:
        raise ValueError("Callback name must not be empty")
    CALLBACK_REGISTRY[callback_slot][key] = fn


def _redact_pii(text: str) -> str:
    text = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    return _PHONE_RE.sub("[REDACTED_PHONE]", text)


def _extract_content_text_for_guard(content: Any) -> str:
    """Extract user text and tool function_response payloads for prompt-injection screening."""
    parts = getattr(content, "parts", None) or ()
    role = getattr(content, "role", None)
    chunks: list[str] = []
    for p in parts:
        text_val = getattr(p, "text", None)
        if text_val and role in ("user", "tool"):
            chunks.append(str(text_val))
        fr = getattr(p, "function_response", None)
        if fr is not None:
            resp_val = getattr(fr, "response", None)
            if resp_val is not None:
                try:
                    chunks.append(json.dumps(resp_val, ensure_ascii=False, default=str))
                except Exception:
                    chunks.append(str(resp_val))
    return " ".join(chunks).lower()


def _build_before_agent_blocklist(cfg: dict[str, Any]) -> Callable[..., Any]:
    blocked_terms = [str(t).lower() for t in (cfg.get("blocked_terms") or []) if t]
    rejection_msg = str(
        cfg.get("rejection_message") or "Request blocked by agent guardrail policy."
    )

    def _before_agent(callback_context: CallbackContext) -> Optional[types.Content]:
        try:
            user_content = getattr(callback_context, "user_content", None)
            if not user_content or not getattr(user_content, "parts", None):
                return None
            combined = _extract_content_text_for_guard(
                types.Content(role="user", parts=list(user_content.parts))
            )
            for term in blocked_terms:
                if term in combined:
                    return types.Content(
                        role="model",
                        parts=[types.Part.from_text(text=rejection_msg)],
                    )
        except Exception:
            logger.warning("Guardrail before_agent_callback failed safely", exc_info=True)
        return None

    return _before_agent


def _build_after_agent_collect_sources(cfg: dict[str, Any]) -> Callable[..., Any]:
    """Harvest `grounding_metadata` chunks (web + retrieved_context) into short citation IDs."""
    sources_key = str(cfg.get("sources_state_key") or "sources")
    url_map_key = str(cfg.get("url_map_state_key") or "url_to_short_id")

    def _collect_sources(callback_context: CallbackContext) -> Optional[types.Content]:
        try:
            inv_ctx = getattr(callback_context, "_invocation_context", None)
            session = getattr(inv_ctx, "session", None)
            events = getattr(session, "events", None) or ()
            url_to_short_id: dict[str, str] = dict(callback_context.state.get(url_map_key) or {})
            sources: dict[str, dict[str, Any]] = dict(callback_context.state.get(sources_key) or {})
            id_counter = len(url_to_short_id) + 1

            for event in events:
                gm = getattr(event, "grounding_metadata", None)
                chunks = getattr(gm, "grounding_chunks", None) if gm else None
                if not chunks:
                    continue
                chunks_info: dict[int, str] = {}
                for idx, chunk in enumerate(chunks):
                    web = getattr(chunk, "web", None)
                    retrieved = getattr(chunk, "retrieved_context", None)
                    source_key = ""
                    title = ""
                    url = ""
                    domain = ""
                    if web is not None and (getattr(web, "uri", None) or getattr(web, "domain", None)):
                        url = str(getattr(web, "uri", "") or "")
                        domain = str(getattr(web, "domain", "") or "")
                        raw_title = str(getattr(web, "title", "") or "")
                        title = raw_title if (raw_title and raw_title != domain) else (domain or url)
                        source_key = url or title
                    elif retrieved is not None:
                        url = str(getattr(retrieved, "uri", "") or "")
                        title = str(getattr(retrieved, "title", "") or url or "Knowledge Base")
                        domain = "knowledge_base"
                        source_key = url or f"kb:{title}"
                    else:
                        continue

                    if source_key not in url_to_short_id:
                        short_id = f"src-{id_counter}"
                        url_to_short_id[source_key] = short_id
                        sources[short_id] = {
                            "short_id": short_id,
                            "title": title,
                            "url": url,
                            "domain": domain,
                            "supported_claims": [],
                        }
                        id_counter += 1
                    chunks_info[idx] = url_to_short_id[source_key]

                supports = getattr(gm, "grounding_supports", None) or ()
                for support in supports:
                    confidence_scores = list(getattr(support, "confidence_scores", None) or ())
                    chunk_indices = list(getattr(support, "grounding_chunk_indices", None) or ())
                    segment = getattr(support, "segment", None)
                    seg_text = str(getattr(segment, "text", "") or "") if segment else ""
                    for i, c_idx in enumerate(chunk_indices):
                        short_id = chunks_info.get(c_idx)
                        if not short_id:
                            continue
                        conf = float(confidence_scores[i]) if i < len(confidence_scores) else 0.5
                        sources[short_id]["supported_claims"].append(
                            {"text_segment": seg_text, "confidence": conf}
                        )

            callback_context.state[url_map_key] = url_to_short_id
            callback_context.state[sources_key] = sources
        except Exception:
            logger.warning("collect_research_sources after_agent_callback failed safely", exc_info=True)
        return None

    return _collect_sources


def _build_after_agent_citation_replacement(cfg: dict[str, Any]) -> Callable[..., Any]:
    """Replace `<cite source="src-N"/>` tags with grounded Markdown links and drop invalid tags."""
    report_key = str(cfg.get("report_state_key") or "final_cited_report")
    sources_key = str(cfg.get("sources_state_key") or "sources")
    output_key = str(cfg.get("output_state_key") or "final_report_with_citations")

    def _replace_citations(callback_context: CallbackContext) -> Optional[types.Content]:
        try:
            raw_report = callback_context.state.get(report_key)
            if not isinstance(raw_report, str) or not raw_report.strip():
                return None
            sources = callback_context.state.get(sources_key) or {}

            def _tag_replacer(match: re.Match[str]) -> str:
                short_id = match.group(1)
                info = sources.get(short_id) if isinstance(sources, dict) else None
                if not isinstance(info, dict):
                    logger.warning("Invalid citation tag removed: %s", match.group(0))
                    return ""
                display = str(info.get("title") or info.get("domain") or short_id)
                url = str(info.get("url") or "").strip()
                return f" [{display}]({url})" if url else f" [{display}]"

            processed = _CITE_TAG_RE.sub(_tag_replacer, raw_report)
            processed = re.sub(r"\s+([.,;:])", r"\1", processed)
            callback_context.state[output_key] = processed
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text=processed)],
            )
        except Exception:
            logger.warning("citation_replacement after_agent_callback failed safely", exc_info=True)
            return None

    return _replace_citations


def _build_after_agent_state_stamp(cfg: dict[str, Any]) -> Callable[..., Any]:
    state_key = str(cfg.get("state_key") or "last_agent_completed")
    value = cfg.get("value", True)

    def _after_agent(callback_context: CallbackContext) -> Optional[types.Content]:
        try:
            callback_context.state[state_key] = value
        except Exception:
            logger.warning("State-stamp after_agent_callback failed safely", exc_info=True)
        return None

    return _after_agent


def _build_before_model_guard(cfg: dict[str, Any]) -> Callable[..., Any]:
    blocked_terms = [str(t).lower() for t in (cfg.get("blocked_terms") or []) if t]
    rejection_msg = str(
        cfg.get("rejection_message") or "Model prompt blocked by policy."
    )
    inject_instruction = cfg.get("inject_instruction")

    def _before_model(
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> Optional[LlmResponse]:
        del callback_context
        try:
            if inject_instruction:
                llm_request.append_instructions([str(inject_instruction)])
            if blocked_terms:
                for content in llm_request.contents or []:
                    text = _extract_content_text_for_guard(content)
                    if not text:
                        continue
                    for term in blocked_terms:
                        if term in text:
                            return LlmResponse(
                                content=types.Content(
                                    role="model",
                                    parts=[types.Part.from_text(text=rejection_msg)],
                                )
                            )
        except Exception:
            logger.warning("Guardrail before_model_callback failed safely", exc_info=True)
        return None

    return _before_model


def _build_after_model_pii_redact(_cfg: dict[str, Any]) -> Callable[..., Any]:
    def _after_model(
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        del callback_context
        try:
            transcription = getattr(llm_response, "output_transcription", None)
            trans_text = getattr(transcription, "text", None) if transcription else None
            if isinstance(trans_text, str) and trans_text:
                red_trans = _redact_pii(trans_text)
                if red_trans != trans_text:
                    return LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[types.Part.from_text(text=red_trans)],
                        )
                    )
            if not llm_response.content or not llm_response.content.parts:
                return None
            changed = False
            new_parts: list[types.Part] = []
            for part in llm_response.content.parts:
                if part.text and not getattr(part, "thought", False):
                    redacted = _redact_pii(part.text)
                    if redacted != part.text:
                        changed = True
                        new_parts.append(types.Part.from_text(text=redacted))
                        continue
                new_parts.append(part)
            if not changed:
                return None
            return llm_response.model_copy(
                update={
                    "content": types.Content(
                        role=llm_response.content.role or "model",
                        parts=new_parts,
                    )
                }
            )
        except Exception:
            logger.warning("PII redact after_model_callback failed safely", exc_info=True)
            return None

    return _after_model


def _build_after_model_blocklist(cfg: dict[str, Any]) -> Callable[..., Any]:
    blocked_terms = [str(t).lower() for t in (cfg.get("blocked_terms") or []) if t]
    rejection_msg = str(
        cfg.get("rejection_message") or "Model response blocked by policy."
    )

    def _after_model_guard(
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> Optional[LlmResponse]:
        del callback_context
        if not blocked_terms:
            return None
        try:
            chunks: list[str] = []
            transcription = getattr(llm_response, "output_transcription", None)
            trans_text = getattr(transcription, "text", None) if transcription else None
            if isinstance(trans_text, str) and trans_text:
                chunks.append(trans_text)
            if llm_response.content and llm_response.content.parts:
                for part in llm_response.content.parts:
                    if part.text and not getattr(part, "thought", False):
                        chunks.append(part.text)
            if not chunks:
                return None
            combined = " ".join(chunks).lower()
            for term in blocked_terms:
                if term in combined:
                    return LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[types.Part.from_text(text=rejection_msg)],
                        )
                    )
        except Exception:
            logger.warning("Guardrail after_model_callback failed safely", exc_info=True)
        return None

    return _after_model_guard


def _build_on_model_error_fallback(cfg: dict[str, Any]) -> Callable[..., Any]:
    fallback_text = str(
        cfg.get("fallback_text")
        or "The model encountered a temporary error. Please retry shortly."
    )

    def _on_model_error(
        callback_context: CallbackContext,
        llm_request: LlmRequest,
        error: Exception,
    ) -> Optional[LlmResponse]:
        del callback_context, llm_request, error
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=fallback_text)],
            )
        )

    return _on_model_error


def _build_before_tool_arg_guard(cfg: dict[str, Any]) -> Callable[..., Any]:
    blocked_tools = frozenset(str(t) for t in (cfg.get("blocked_tools") or []))
    default_args = dict(cfg.get("inject_args") or {})

    def _before_tool(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Optional[dict[str, Any]]:
        del tool_context
        tool_name = getattr(tool, "name", "")
        if tool_name in blocked_tools:
            return {
                "status": "error",
                "error": "TOOL_BLOCKED_BY_CALLBACK",
                "tool": tool_name,
            }
        for k, v in default_args.items():
            args.setdefault(k, v)
        return None

    return _before_tool


def _build_after_tool_redact(_cfg: dict[str, Any]) -> Callable[..., Any]:
    def _after_tool(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
        tool_response: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        del tool, args, tool_context
        if not isinstance(tool_response, dict):
            return None
        changed = False
        sanitized: dict[str, Any] = {}
        for k, v in tool_response.items():
            if isinstance(v, str):
                red = _redact_pii(v)
                if red != v:
                    changed = True
                sanitized[k] = red
            else:
                sanitized[k] = v
        return sanitized if changed else None

    return _after_tool


def _build_on_tool_error_fallback(cfg: dict[str, Any]) -> Callable[..., Any]:
    message = str(cfg.get("fallback_message") or "Tool execution recovered via error callback.")

    def _on_tool_error(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> Optional[dict[str, Any]]:
        del args, tool_context
        return {
            "status": "recovered_error",
            "tool": getattr(tool, "name", ""),
            "message": message,
            "error": str(error),
        }

    return _on_tool_error


_BUILTIN_CALLBACK_FACTORIES: dict[str, dict[str, Callable[[dict[str, Any]], Callable[..., Any]]]] = {
    "before_agent_callback": {
        "guardrail_blocklist": _build_before_agent_blocklist,
    },
    "after_agent_callback": {
        "state_stamp": _build_after_agent_state_stamp,
        "collect_research_sources": _build_after_agent_collect_sources,
        "citation_replacement": _build_after_agent_citation_replacement,
    },
    "before_model_callback": {
        "guardrail_blocklist": _build_before_model_guard,
        "inject_instruction": _build_before_model_guard,
    },
    "after_model_callback": {
        "pii_redact": _build_after_model_pii_redact,
        "guardrail_blocklist": _build_after_model_blocklist,
    },
    "on_model_error_callback": {
        "fallback_response": _build_on_model_error_fallback,
    },
    "before_tool_callback": {
        "tool_arg_guard": _build_before_tool_arg_guard,
    },
    "after_tool_callback": {
        "pii_redact": _build_after_tool_redact,
    },
    "on_tool_error_callback": {
        "fallback_result": _build_on_tool_error_fallback,
    },
}


def _resolve_single_callback(
    slot: str,
    spec: str | dict[str, Any] | Callable[..., Any],
) -> Callable[..., Any]:
    if callable(spec):
        return spec
    if isinstance(spec, str):
        cb_type = spec.strip().lower()
        cfg: dict[str, Any] = {}
    elif isinstance(spec, dict):
        cb_type = str(spec.get("type") or spec.get("name") or "").strip().lower()
        cfg = dict(spec.get("config") or {})
        for k, v in spec.items():
            if k not in ("type", "name", "config"):
                cfg.setdefault(k, v)
    else:
        raise DomainError(f"Unsupported callback spec in '{slot}': {type(spec).__name__}")

    registered = CALLBACK_REGISTRY.get(slot, {}).get(cb_type)
    if registered is not None:
        return registered

    factory = _BUILTIN_CALLBACK_FACTORIES.get(slot, {}).get(cb_type)
    if factory is not None:
        return factory(cfg)

    raise DomainError(f"Unknown callback '{cb_type}' for slot '{slot}'")


def resolve_agent_callbacks(agent_cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve declarative ADK lifecycle callbacks from `agent_cfg`."""
    raw_callbacks = agent_cfg.get("callbacks")
    cb_map = raw_callbacks if isinstance(raw_callbacks, dict) else {}

    resolved: dict[str, Any] = {}
    for slot in CALLBACK_REGISTRY:
        raw_val = cb_map.get(slot) if slot in cb_map else agent_cfg.get(slot)
        if not raw_val:
            continue
        if isinstance(raw_val, list):
            resolved[slot] = [_resolve_single_callback(slot, item) for item in raw_val]
        else:
            resolved[slot] = _resolve_single_callback(slot, raw_val)
    return resolved
