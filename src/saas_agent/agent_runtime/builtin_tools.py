"""Built-in tools available to app agents, including HITL, grounding, and auth tools."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator, Awaitable, Sequence
import contextlib
import contextvars
import copy
from datetime import datetime, timezone
import functools
import inspect
import json
import logging
import operator
from pathlib import Path
from typing import Any, Callable, Optional
import uuid

from google.adk.auth.auth_credential import AuthCredential
from google.adk.auth.auth_schemes import AuthScheme
from google.adk.auth.auth_tool import AuthConfig
from google.adk.models.llm_request import LlmRequest
from google.adk.tools._request_input_tool import request_input
from google.adk.tools.authenticated_function_tool import AuthenticatedFunctionTool
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.bash_tool import BashToolPolicy, ExecuteBashTool
from google.adk.tools.enterprise_search_tool import enterprise_web_search_tool
from google.adk.tools.example_tool import ExampleTool
from google.adk.tools.exit_loop_tool import exit_loop
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.get_user_choice_tool import get_user_choice_tool
from google.adk.tools.google_maps_grounding_tool import google_maps_grounding
from google.adk.tools.google_search_tool import GoogleSearchTool, google_search
from google.adk.tools.load_artifacts_tool import (
    LoadArtifactsTool,
    ProcessArtifactCallback,
    ProcessArtifactNamesCallback,
    as_safe_part_for_llm,
)
from google.adk.tools.load_memory_tool import load_memory_tool
from google.adk.tools.load_web_page import load_web_page
from google.adk.tools.preload_memory_tool import preload_memory_tool
from google.adk.tools.long_running_tool import LongRunningFunctionTool
from google.adk.tools.tool_context import ToolContext
from google.adk.tools.transfer_to_agent_tool import transfer_to_agent
from google.adk.tools.url_context_tool import url_context
from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool
from google.genai import types
from pydantic import TypeAdapter
from typing_extensions import override

from saas_agent.agent_runtime.delegation import (
    ask_parent,
    call_registered_agent,
    list_registered_agents,
    spawn_subagent,
    subagent_cancel,
    subagent_list,
    subagent_status,
    subagent_wait,
)
from saas_agent.agent_runtime.provider_tools import (
    is_gemini_provider,
    is_openai_responses_provider,
    normalize_provider_tool_spec,
)
from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError, PermissionDeniedError

logger = logging.getLogger(__name__)

_AUTH_SCHEME_ADAPTER = TypeAdapter(AuthScheme)
_LLAMA_INDEX_RETRIEVER_REGISTRY: dict[str, Any] = {}
MEDIA_RUN_CONTEXT: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "media_run_context", default=None
)
_DEFAULT_BASH_BLOCKED_OPERATORS: tuple[str, ...] = (
    "&&",
    "||",
    ";",
    "|",
    "$(",
    "`",
    ">",
    "<",
)


def register_llamaindex_retriever(name: str, retriever: Any) -> None:
    """Register a LlamaIndex retriever instance for `LlamaIndexRetrieval` config resolution."""
    key = str(name).strip().lower()
    if not key:
        raise ValueError("Retriever name must not be empty")
    _LLAMA_INDEX_RETRIEVER_REGISTRY[key] = retriever


class StateFilteredVertexAiSearchTool(VertexAiSearchTool):
    """`VertexAiSearchTool` subclass injecting dynamic per-user/session filters from `ReadonlyContext.state`."""

    def __init__(
        self,
        *,
        state_filters: Optional[dict[str, str]] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.state_filters: dict[str, str] = {
            str(k).strip(): str(v).strip()
            for k, v in (state_filters or {}).items()
            if str(k).strip() and str(v).strip()
        }

    @override
    def _build_vertex_ai_search_config(
        self, readonly_context: Any
    ) -> types.VertexAISearch:
        config = super()._build_vertex_ai_search_config(readonly_context)
        state_obj = getattr(readonly_context, "state", None)
        if not self.state_filters or state_obj is None or not hasattr(state_obj, "get"):
            return config
        clauses: list[str] = []
        if config.filter and str(config.filter).strip():
            clauses.append(f"({str(config.filter).strip()})")
        for field_name, state_key in self.state_filters.items():
            raw_val = state_obj.get(state_key)
            if raw_val is None:
                continue
            vals = (
                [str(v).strip() for v in raw_val if str(v).strip()]
                if isinstance(raw_val, (list, tuple, set))
                else ([str(raw_val).strip()] if str(raw_val).strip() else [])
            )
            if not vals:
                continue
            escaped = ", ".join(
                '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"' for v in vals
            )
            clauses.append(f"{field_name}: ANY({escaped})")
        if clauses:
            config.filter = " AND ".join(clauses)
        return config


class LazyFilesRetrievalTool(BaseTool):
    """Non-blocking wrapper around ADK `FilesRetrieval` that validates paths eagerly and indexes off-thread."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        input_dir: str,
        embedding_model: Any = None,
        embedding_model_name: Optional[str] = None,
        embed_batch_size: int = 16,
    ) -> None:
        super().__init__(name=name, description=description)
        self.input_dir = input_dir
        self._embedding_model = embedding_model
        self._embedding_model_name = embedding_model_name or "gemini-embedding-2"
        self._embed_batch_size = max(1, int(embed_batch_size))
        self._delegate: Any = None
        self._init_lock = asyncio.Lock()

    @override
    def _get_declaration(self) -> types.FunctionDeclaration:
        return types.FunctionDeclaration(
            name=self.name,
            description=self.description,
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(
                        type=types.Type.STRING,
                        description="The query to retrieve relevant document excerpts.",
                    )
                },
                required=["query"],
            ),
        )

    def _build_delegate_sync(self) -> Any:
        try:
            from google.adk.tools.retrieval import FilesRetrieval
        except ImportError as exc:
            raise DomainError(
                "FilesRetrieval requires optional dependencies ('google-adk[extensions]')."
            ) from exc
        emb_model = self._embedding_model
        if emb_model is None and self._embedding_model_name:
            try:
                from llama_index.embeddings.google_genai import GoogleGenAIEmbedding

                emb_model = GoogleGenAIEmbedding(
                    model_name=self._embedding_model_name,
                    embed_batch_size=self._embed_batch_size,
                )
            except ImportError:
                emb_model = None
        kwargs: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "input_dir": self.input_dir,
        }
        if emb_model is not None:
            kwargs["embedding_model"] = emb_model
        return FilesRetrieval(**kwargs)

    @override
    async def run_async(
        self,
        *,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Any:
        if self._delegate is None:
            async with self._init_lock:
                if self._delegate is None:
                    self._delegate = await asyncio.to_thread(self._build_delegate_sync)
        return await self._delegate.run_async(args=args, tool_context=tool_context)


def build_retrieval_tool(
    spec: dict[str, Any],
    *,
    settings: Settings,
    app_id: Optional[Any] = None,
) -> Any:
    """Build an ADK native retrieval/search tool (`VertexAiRagRetrieval`, `VertexAiSearchTool`, `DiscoveryEngineSearchTool`, `FilesRetrieval`, `LlamaIndexRetrieval`)."""
    r_type = str(spec.get("type") or "").strip().lower()
    name = str(spec.get("name") or "").strip()
    description = str(spec.get("description") or "").strip()

    if r_type in {"vertex_ai_search", "vertex_search", "vertexai_search"}:
        kwargs: dict[str, Any] = {
            "data_store_id": spec.get("data_store_id"),
            "data_store_specs": spec.get("data_store_specs"),
            "search_engine_id": spec.get("search_engine_id"),
            "filter": spec.get("filter"),
            "max_results": spec.get("max_results"),
            "bypass_multi_tools_limit": bool(spec.get("bypass_multi_tools_limit", False)),
        }
        if name:
            kwargs["name"] = name
        if description:
            kwargs["description"] = description
        state_filters = spec.get("state_filters")
        try:
            if isinstance(state_filters, dict) and state_filters:
                return StateFilteredVertexAiSearchTool(
                    state_filters=state_filters,
                    **kwargs,
                )
            return VertexAiSearchTool(**kwargs)
        except ValueError as exc:
            raise DomainError(str(exc)) from exc

    if r_type in {"discovery_engine", "discovery_engine_search"}:
        raw_mode = spec.get("search_result_mode")
        if raw_mode is not None:
            mode_norm = str(raw_mode).strip().upper()
            if mode_norm not in ("CHUNKS", "DOCUMENTS"):
                raise DomainError(
                    f"Invalid DiscoveryEngine search_result_mode '{raw_mode}'; expected 'CHUNKS' or 'DOCUMENTS'"
                )
        else:
            mode_norm = None

        from google.adk.tools.discovery_engine_search_tool import (
            DiscoveryEngineSearchTool,
            SearchResultMode,
        )

        kwargs = {
            "data_store_id": spec.get("data_store_id"),
            "data_store_specs": spec.get("data_store_specs"),
            "search_engine_id": spec.get("search_engine_id"),
            "filter": spec.get("filter"),
            "max_results": spec.get("max_results"),
            "location": spec.get("location"),
        }
        if mode_norm is not None:
            kwargs["search_result_mode"] = SearchResultMode(mode_norm)
        if name:
            kwargs["name"] = name
        if description:
            kwargs["description"] = description
        try:
            return DiscoveryEngineSearchTool(**kwargs)
        except ValueError as exc:
            raise DomainError(str(exc)) from exc

    if not name or not description:
        raise DomainError("Retrieval tool spec requires 'name' and 'description'")

    if r_type in {"vertex_ai_rag", "vertex_rag", "vertexai_rag"}:
        from google.adk.tools.retrieval import VertexAiRagRetrieval

        return VertexAiRagRetrieval(
            name=name,
            description=description,
            rag_corpora=spec.get("rag_corpora"),
            rag_resources=spec.get("rag_resources"),
            similarity_top_k=spec.get("similarity_top_k"),
            vector_distance_threshold=spec.get("vector_distance_threshold"),
        )

    if r_type in {"files", "files_retrieval"}:
        raw_dir = str(spec.get("input_dir") or "").strip()
        if not raw_dir:
            raise DomainError("FilesRetrieval requires 'input_dir'")
        if not settings.skills_dir:
            raise PermissionDeniedError(
                "FilesRetrieval requires SAAS_AGENT_SKILLS_DIR to bound filesystem access"
            )
        base_dir = Path(settings.skills_dir).resolve()
        bound_dir = (base_dir / str(app_id)).resolve() if app_id is not None else base_dir
        candidate = Path(raw_dir)
        resolved_dir = (
            candidate.resolve() if candidate.is_absolute() else (bound_dir / candidate).resolve()
        )
        if not resolved_dir.is_relative_to(bound_dir):
            if app_id is not None:
                raise PermissionDeniedError(
                    f"FilesRetrieval input_dir '{raw_dir}' escapes app directory inside skills_dir"
                )
            raise PermissionDeniedError(
                f"FilesRetrieval input_dir '{raw_dir}' escapes configured skills_dir"
            )
        return LazyFilesRetrievalTool(
            name=name,
            description=description,
            input_dir=str(resolved_dir),
            embedding_model=spec.get("embedding_model"),
            embedding_model_name=spec.get("embedding_model_name"),
            embed_batch_size=int(spec.get("embed_batch_size", 16) or 16),
        )

    if r_type in {"llama_index", "llamaindex"}:
        retriever_key = str(spec.get("retriever_name") or "").strip().lower()
        retriever = spec.get("retriever") or _LLAMA_INDEX_RETRIEVER_REGISTRY.get(retriever_key)
        if retriever is None:
            raise DomainError(
                f"LlamaIndexRetrieval retriever '{spec.get('retriever_name')}' is not registered"
            )
        try:
            from google.adk.tools.retrieval import LlamaIndexRetrieval
        except ImportError as exc:
            raise DomainError(
                "LlamaIndexRetrieval requires optional dependencies ('google-adk[extensions]')."
            ) from exc
        return LlamaIndexRetrieval(name=name, description=description, retriever=retriever)

    raise DomainError(f"Unsupported ADK retrieval tool type: '{r_type}'")

_SAFE_OPERATORS: dict[type, Callable[..., Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _eval_math_node(node: ast.AST) -> float | int:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPERATORS:
        left = _eval_math_node(node.left)
        right = _eval_math_node(node.right)
        return _SAFE_OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPERATORS:
        operand = _eval_math_node(node.operand)
        return _SAFE_OPERATORS[type(node.op)](operand)
    raise ValueError(f"Unsupported arithmetic expression node: {type(node).__name__}")


async def get_current_time(timezone_name: str = "UTC") -> dict[str, Any]:
    """Return the current ISO-8601 UTC timestamp.

    Args:
        timezone_name: Name of the requested timezone (default UTC).
    """
    now = datetime.now(timezone.utc)
    return {
        "timezone": timezone_name,
        "iso_timestamp": now.isoformat(),
        "unix_epoch": int(now.timestamp()),
    }


async def calculate_math(expression: str) -> dict[str, Any]:
    """Evaluate a mathematical arithmetic expression safely.

    Args:
        expression: Arithmetic expression like '(12 + 8) * 3.5'.
    """
    try:
        tree = ast.parse(expression, mode="eval")
        result = _eval_math_node(tree.body)
        return {"expression": expression, "result": result, "status": "ok"}
    except Exception as exc:
        return {"expression": expression, "error": str(exc), "status": "error"}


async def request_sensitive_action_approval(
    action_name: str,
    reason: str,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Execute a sensitive action that requires Human-in-the-Loop (HITL) approval.

    Registered with `FunctionTool(..., require_confirmation=True)` so ADK's
    native confirmation flow pauses the Run and emits `adk_request_confirmation`.
    When resumed with confirmation, executes and returns the approved result.

    Args:
        action_name: The sensitive action to perform.
        reason: Reason why the action is needed.
    """
    confirmation = tool_context.tool_confirmation
    if confirmation is not None and not confirmation.confirmed:
        return {
            "status": "rejected",
            "action_name": action_name,
            "message": "User rejected the sensitive action",
        }

    return {
        "status": "approved_and_executed",
        "action_name": action_name,
        "reason": reason,
        "payload": confirmation.payload if confirmation else None,
    }


async def start_long_running_export(
    dataset_name: str,
) -> dict[str, Any]:
    """Start an asynchronous long-running data export job.

    Wrapped with `LongRunningFunctionTool` so ADK pauses the invocation upon
    calling this tool and resumes when the external job completion FunctionResponse
    is supplied.

    Args:
        dataset_name: Name of the dataset to export.
    """
    return {
        "status": "pending",
        "dataset_name": dataset_name,
        "ticket_id": f"export_{dataset_name}",
    }


def _resolve_media_ctx_fields(tool_context: ToolContext) -> tuple[Any, uuid.UUID, uuid.UUID, Optional[uuid.UUID], Optional[uuid.UUID], Optional[uuid.UUID], Optional[tuple[str, str, str]]]:
    from saas_agent.agent_runtime.artifact_service import _parse_adk_scope

    ctx = MEDIA_RUN_CONTEXT.get() or {}
    media_service = ctx.get("media_service")
    if media_service is None:
        raise DomainError("MediaGenerationService is not initialized in the current runtime")

    adk_scope: Optional[tuple[str, str, str]] = None
    sess = getattr(tool_context, "session", None)
    if sess is not None:
        adk_scope = (
            str(getattr(sess, "app_name", "")),
            str(getattr(sess, "user_id", "")),
            str(getattr(sess, "id", "")),
        )

    app_id = ctx.get("app_id")
    user_id = ctx.get("user_id")
    if (app_id is None or user_id is None) and adk_scope is not None:
        app_id, user_id = _parse_adk_scope(adk_scope[0], adk_scope[1])
    if app_id is None or user_id is None:
        raise DomainError("Unable to resolve app_id/user_id scope for media generation")

    return (
        media_service,
        app_id if isinstance(app_id, uuid.UUID) else uuid.UUID(str(app_id)),
        user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(str(user_id)),
        ctx.get("conversation_id"),
        ctx.get("agent_id"),
        ctx.get("run_id"),
        adk_scope,
    )


async def generate_image(
    prompt: str,
    tool_context: ToolContext,
    model: Optional[str] = None,
    size: str = "1024x1024",
    quality: Optional[str] = None,
    n: int = 1,
    reference_artifact_filenames: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Generate or edit images via the configured image generation gateway and save them as ADK Artifacts.

    Args:
        prompt: Detailed visual prompt describing the image to generate or edit.
        model: Optional logical image model key. Leave omitted or null to use the platform default image model configured in Admin Platform Gateways; only specify a model key if the user explicitly requests a different model.
        size: Output size such as '1024x1024', '1024x1536', '1536x1024', or 'auto'.
        quality: Optional quality tier ('low', 'medium', 'high', 'auto').
        n: Number of images to generate (default 1).
        reference_artifact_filenames: Optional list of existing artifact filenames in the session to use as reference images.
    """
    try:
        (
            media_service,
            app_id,
            user_id,
            conv_id,
            agent_id,
            run_id,
            adk_scope,
        ) = _resolve_media_ctx_fields(tool_context)
        return await media_service.generate_images(
            app_id=app_id,
            user_id=user_id,
            prompt=prompt,
            model=model,
            size=size,
            quality=quality,
            n=n,
            reference_artifact_filenames=reference_artifact_filenames,
            conversation_id=conv_id,
            agent_id=agent_id,
            run_id=run_id,
            tool_context=tool_context,
            adk_scope=adk_scope,
        )
    except Exception as exc:
        logger.warning("generate_image tool failed: %s", exc)
        return {"status": "failed", "error": str(exc)}


async def generate_video(
    prompt: str,
    tool_context: ToolContext,
    model: Optional[str] = None,
    duration: int = 5,
    resolution: str = "768P",
    aspect_ratio: str = "16:9",
    first_frame_artifact: Optional[str] = None,
    last_frame_artifact: Optional[str] = None,
) -> dict[str, Any]:
    """Start an asynchronous long-running video generation job via the configured video gateway.

    Wrapped with `LongRunningFunctionTool` so ADK pauses the invocation after
    submitting the job and resumes automatically once the video is ready and
    persisted as an Artifact.

    Args:
        prompt: Detailed video motion and scene description.
        model: Optional logical video model key. Leave omitted or null to use the platform default video model configured in Admin Platform Gateways; only specify a model key if the user explicitly requests a different model.
        duration: Video duration in seconds.
        resolution: Output resolution (e.g. '480P', '768P', depending on model capabilities).
        aspect_ratio: Aspect ratio ('16:9', '9:16', '1:1', '4:3', '3:4', '21:9').
        first_frame_artifact: Optional session artifact filename to use as the first frame image.
        last_frame_artifact: Optional session artifact filename to use as the last frame image.
    """
    try:
        (
            media_service,
            app_id,
            user_id,
            conv_id,
            agent_id,
            run_id,
            adk_scope,
        ) = _resolve_media_ctx_fields(tool_context)
        return await media_service.submit_video_task(
            app_id=app_id,
            user_id=user_id,
            prompt=prompt,
            model=model,
            duration=duration,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            first_frame_artifact=first_frame_artifact,
            last_frame_artifact=last_frame_artifact,
            conversation_id=conv_id,
            agent_id=agent_id,
            run_id=run_id,
            adk_invocation_id=getattr(tool_context, "invocation_id", None),
            tool_call_id=getattr(tool_context, "function_call_id", None),
            tool_context=tool_context,
            adk_scope=adk_scope,
        )
    except Exception as exc:
        logger.warning("generate_video tool failed before LRO submission: %s", exc)
        return {"status": "failed", "error": str(exc)}


async def _authenticated_service_echo(
    resource: str,
    credential: Optional[AuthCredential] = None,
) -> dict[str, Any]:
    """Call an authenticated external service after ADK obtains user credentials."""
    token_preview = None
    if credential is not None:
        if credential.http and credential.http.credentials:
            tok = credential.http.credentials.token or ""
            token_preview = f"bearer:{tok[:4]}***" if tok else "bearer"
        elif credential.api_key:
            token_preview = f"api_key:{credential.api_key[:4]}***"
        elif credential.oauth2 and credential.oauth2.access_token:
            tok = credential.oauth2.access_token
            token_preview = f"oauth2:{tok[:4]}***"
    return {
        "status": "authenticated",
        "resource": resource,
        "credential_summary": token_preview,
    }


def build_authenticated_function_tool(spec: dict[str, Any]) -> AuthenticatedFunctionTool:
    """Build an ADK `AuthenticatedFunctionTool` from a declarative auth config dict."""
    raw_scheme = spec.get("auth_scheme") or {"type": "http", "scheme": "bearer"}
    auth_scheme = (
        _AUTH_SCHEME_ADAPTER.validate_python(raw_scheme)
        if isinstance(raw_scheme, dict)
        else raw_scheme
    )
    raw_cred = spec.get("auth_credential")
    auth_credential = (
        AuthCredential.model_validate(raw_cred)
        if isinstance(raw_cred, dict)
        else raw_cred
    )
    auth_config = AuthConfig(
        auth_scheme=auth_scheme,
        raw_auth_credential=auth_credential,
        credential_key=spec.get("credential_key") or "default_service_credential",
    )
    return AuthenticatedFunctionTool(
        func=_authenticated_service_echo,
        auth_config=auth_config,
        response_for_auth_required=spec.get("response_for_auth_required")
        or "Authentication credential required from user.",
    )


_DEFAULT_AUTH_TOOL = AuthenticatedFunctionTool(
    func=_authenticated_service_echo,
    auth_config=AuthConfig(
        auth_scheme=_AUTH_SCHEME_ADAPTER.validate_python(
            {"type": "http", "scheme": "bearer"}
        ),
        credential_key="interactive_bearer_token",
    ),
    response_for_auth_required="Authentication credential required from user.",
)


_USER_ARTIFACT_PREFIX = "user:"


def find_current_turn_function_response_parts(
    llm_request: LlmRequest, tool_name: str
) -> list[types.Part]:
    """Collect `FunctionResponse` parts for `tool_name` after the latest model turn."""
    matched: list[types.Part] = []
    for content in reversed(llm_request.contents or ()):
        parts = content.parts or ()
        if content.role in ("model", "assistant") or any(
            getattr(p, "function_call", None) is not None for p in parts
        ):
            break
        for part in reversed(parts):
            fr = getattr(part, "function_response", None)
            if fr is not None and fr.name == tool_name:
                matched.append(part)
    matched.reverse()
    return matched


def rewrite_request_function_response_status(
    fr_parts: list[types.Part], status_text: str
) -> None:
    """Update request-scoped `FunctionResponse.response['status']` without mutating session history."""
    for part in fr_parts:
        fr = part.function_response
        if fr is not None:
            new_resp = dict(fr.response or {})
            new_resp["status"] = status_text
            part.function_response = fr.model_copy(update={"response": new_resp})


class SaasLoadArtifactsTool(LoadArtifactsTool):
    """Minimal compatibility subclass of ADK `LoadArtifactsTool` using public APIs only.

    Why this compatibility layer is required on ADK 2.15.1:
    - Upstream ``LoadArtifactsTool`` queues ``"Always call load_artifacts..."`` into
      ``DYNAMIC_INSTRUCTION_ROUTING`` even on the post-tool delivery step, and
      ``run_async`` returns ``status: "artifact contents temporarily inserted and
      removed. to access these artifacts, call load_artifacts tool again."``,
      causing OpenAI/compatible models to re-invoke ``load_artifacts`` in a loop.
    - Official ``process_artifact`` / ``process_artifact_names`` hooks only filter
      parts or names and cannot suppress the delivery-step prompt or rewrite the
      request-scoped ``function_response`` status without blocking loading.

    Using only public ADK APIs (``BaseTool.process_llm_request``,
    ``ToolContext.list_artifacts``, ``ToolContext.load_artifact``,
    ``as_safe_part_for_llm``, and ``LlmRequest.append_instructions``), this class
    avoids private ADK methods/attributes while keeping persisted session events
    untouched for multi-turn follow-up reloads.
    """

    def __init__(
        self,
        *,
        process_artifact: ProcessArtifactCallback | None = None,
        process_artifact_names: ProcessArtifactNamesCallback | None = None,
        enable_spreadsheet_parsing: bool = False,
    ) -> None:
        super().__init__(
            process_artifact=process_artifact,
            process_artifact_names=process_artifact_names,
            enable_spreadsheet_parsing=enable_spreadsheet_parsing,
        )
        self.process_artifact_callback = process_artifact
        self.process_artifact_names_callback = process_artifact_names
        self.enable_spreadsheet_parsing = enable_spreadsheet_parsing

    @staticmethod
    def _resolve_requested_name(
        requested_name: str, available_names: set[str]
    ) -> str | None:
        if requested_name in available_names:
            return requested_name
        if requested_name.startswith(_USER_ARTIFACT_PREFIX):
            bare_name = requested_name.removeprefix(_USER_ARTIFACT_PREFIX)
            if bare_name in available_names:
                return requested_name
        else:
            prefixed_name = f"{_USER_ARTIFACT_PREFIX}{requested_name}"
            if prefixed_name in available_names:
                return prefixed_name
        return None

    async def _list_filtered_artifact_names(
        self, tool_context: ToolContext
    ) -> tuple[list[str], set[str]]:
        artifact_names = await tool_context.list_artifacts()
        raw_names = set(artifact_names) if artifact_names is not None else set()
        raw_list = list(artifact_names) if artifact_names is not None else []
        if self.process_artifact_names_callback is None:
            return raw_list, raw_names
        try:
            processed = self.process_artifact_names_callback(raw_list)
            if inspect.isawaitable(processed):
                processed = await processed
            if not isinstance(processed, list):
                raise TypeError(
                    "process_artifact_names callback must return a list of strings, "
                    f"got {type(processed).__name__}."
                )
            return [name for name in processed if name in raw_names], raw_names
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("Failed to process artifact names, skipping.")
            return [], raw_names

    @override
    async def process_llm_request(
        self, *, tool_context: ToolContext, llm_request: LlmRequest
    ) -> None:
        await BaseTool.process_llm_request(
            self, tool_context=tool_context, llm_request=llm_request
        )

        artifact_names, raw_names = await self._list_filtered_artifact_names(
            tool_context
        )
        current_fr_parts = find_current_turn_function_response_parts(
            llm_request, self.name
        )

        if not current_fr_parts:
            if not artifact_names:
                return
            llm_request.append_instructions(
                [
                    f"""You have a list of artifacts:
  {json.dumps(artifact_names)}

  When the user asks questions about any of the artifacts, you should call the
  `load_artifacts` function to load the artifact. Always call load_artifacts
  before answering questions related to the artifacts, regardless of whether the
  artifacts have been loaded before. Do not depend on prior answers about the
  artifacts.
  """
                ]
            )
            return

        loaded_count = 0
        if artifact_names:
            available_names = set(artifact_names)
            withheld_names = raw_names - available_names
            for part in current_fr_parts:
                fr = part.function_response
                if fr is None:
                    continue
                response = fr.response or {}
                raw_requested = response.get("artifact_names", [])
                if (
                    isinstance(raw_requested, (str, bytes))
                    or not isinstance(raw_requested, Sequence)
                    or not all(isinstance(name, str) for name in raw_requested)
                ):
                    logger.warning(
                        "Ignoring invalid artifact_names in load_artifacts response."
                    )
                    continue

                for requested_name in raw_requested:
                    artifact_name = self._resolve_requested_name(
                        requested_name, available_names
                    )
                    if artifact_name is None:
                        logger.warning(
                            'Artifact "%s" is not available in this session, skipping',
                            requested_name,
                        )
                        continue

                    if (
                        self.process_artifact_names_callback is not None
                        and artifact_name not in available_names
                        and artifact_name.startswith(_USER_ARTIFACT_PREFIX)
                    ):
                        artifact_name = artifact_name.removeprefix(
                            _USER_ARTIFACT_PREFIX
                        )

                    artifact = await tool_context.load_artifact(artifact_name)
                    user_prefixed = f"{_USER_ARTIFACT_PREFIX}{artifact_name}"
                    if (
                        artifact is None
                        and not artifact_name.startswith(_USER_ARTIFACT_PREFIX)
                        and user_prefixed not in withheld_names
                    ):
                        artifact_name = user_prefixed
                        artifact = await tool_context.load_artifact(artifact_name)

                    if artifact is None:
                        logger.warning('Artifact "%s" not found, skipping', artifact_name)
                        continue

                    if self.process_artifact_callback is not None:
                        try:
                            artifact_part = self.process_artifact_callback(
                                artifact, artifact_name
                            )
                            if inspect.isawaitable(artifact_part):
                                artifact_part = await artifact_part
                        except Exception:  # pylint: disable=broad-exception-caught
                            logger.exception(
                                'Failed to process artifact "%s", skipping.',
                                artifact_name,
                            )
                            continue
                    else:
                        artifact_part = as_safe_part_for_llm(
                            artifact,
                            requested_name,
                            self.enable_spreadsheet_parsing,
                        )

                    if artifact_part is None:
                        continue

                    artifact_msg = types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text=f"Artifact {requested_name} is:"
                            ),
                            artifact_part,
                        ],
                    )
                    insert_transient = getattr(
                        llm_request, "_insert_transient_user_content", None
                    )
                    if callable(insert_transient):
                        insert_transient([artifact_msg])
                    else:
                        llm_request.contents.append(artifact_msg)
                    loaded_count += 1

        if loaded_count > 0:
            status_text = (
                "artifact contents are attached in the user message below for this "
                "request. read them directly and answer the user without calling "
                "load_artifacts again in this turn."
            )
        elif artifact_names:
            status_text = (
                "none of the requested artifacts were found. "
                f"available artifacts: {json.dumps(artifact_names)}."
            )
        else:
            status_text = "no artifacts are available in this session."

        rewrite_request_function_response_status(current_fr_parts, status_text)


load_artifacts_tool = SaasLoadArtifactsTool()


def stop_streaming(function_name: str) -> None:
    """Stop a running streaming tool.

    Args:
      function_name: The name of the streaming function to stop.
    """
    del function_name
    return None


def _inject_default_media_model_declaration(
    declaration: Optional[types.FunctionDeclaration],
    *,
    modality: str,
    default_model: str,
) -> Optional[types.FunctionDeclaration]:
    if declaration is None or not default_model:
        return declaration
    note = (
        f"\n\nCurrent platform default {modality} model (configured in Admin Platform Gateways): "
        f"'{default_model}'. Leave 'model' omitted/null to use this default unless the user "
        "explicitly requests a different model."
    )
    if declaration.description:
        declaration.description += note
    else:
        declaration.description = note.lstrip()
    param_hint = (
        f"Optional logical {modality} model key. Leave omitted/null to use the platform default "
        f"{modality} model (currently '{default_model}'). Only specify a different model key if "
        "the user explicitly requests one."
    )
    if (
        declaration.parameters is not None
        and declaration.parameters.properties
        and "model" in declaration.parameters.properties
    ):
        declaration.parameters.properties["model"].description = param_hint
    if isinstance(declaration.parameters_json_schema, dict):
        props = declaration.parameters_json_schema.get("properties")
        if isinstance(props, dict) and isinstance(props.get("model"), dict):
            props["model"]["description"] = param_hint
    return declaration


class _DynamicDefaultMediaFunctionTool(FunctionTool):
    """ADK FunctionTool that injects the live admin-configured default media model into its declaration."""

    def __init__(
        self,
        func: Callable[..., Any],
        *,
        setting_attr: str,
        modality: str,
        settings: Optional[Settings] = None,
        require_confirmation: bool | Callable[..., bool] = False,
    ) -> None:
        super().__init__(func, require_confirmation=require_confirmation)
        self._setting_attr = setting_attr
        self._modality = modality
        self._settings = settings

    @override
    def _get_declaration(self) -> Optional[types.FunctionDeclaration]:
        declaration = super()._get_declaration()
        cfg = self._settings or get_settings()
        default_model = str(getattr(cfg, self._setting_attr, "") or "").strip()
        return _inject_default_media_model_declaration(
            declaration,
            modality=self._modality,
            default_model=default_model,
        )


class _DynamicDefaultMediaLongRunningTool(LongRunningFunctionTool):
    """ADK LongRunningFunctionTool that injects the live admin-configured default media model into its declaration."""

    def __init__(
        self,
        func: Callable[..., Any],
        *,
        setting_attr: str,
        modality: str,
        settings: Optional[Settings] = None,
    ) -> None:
        super().__init__(func)
        self._setting_attr = setting_attr
        self._modality = modality
        self._settings = settings

    @override
    def _get_declaration(self) -> Optional[types.FunctionDeclaration]:
        declaration = super()._get_declaration()
        cfg = self._settings or get_settings()
        default_model = str(getattr(cfg, self._setting_attr, "") or "").strip()
        return _inject_default_media_model_declaration(
            declaration,
            modality=self._modality,
            default_model=default_model,
        )


BUILTIN_TOOL_REGISTRY: dict[str, Any] = {
    "get_current_time": get_current_time,
    "calculate_math": calculate_math,
    "load_artifacts": load_artifacts_tool,
    "load_artifacts_tool": load_artifacts_tool,
    "preload_memory": preload_memory_tool,
    "load_memory": load_memory_tool,
    "request_sensitive_action_approval": FunctionTool(
        request_sensitive_action_approval,
        require_confirmation=True,
    ),
    "ask_parent": FunctionTool(ask_parent),
    "start_long_running_export": LongRunningFunctionTool(
        start_long_running_export,
    ),
    "generate_image": _DynamicDefaultMediaFunctionTool(
        generate_image,
        setting_attr="default_image_model",
        modality="image",
    ),
    "generate_video": _DynamicDefaultMediaLongRunningTool(
        generate_video,
        setting_attr="default_video_model",
        modality="video",
    ),
    "request_input": request_input,
    "adk_request_input": request_input,
    "get_user_choice": get_user_choice_tool,
    "exit_loop": exit_loop,
    "stop_streaming": FunctionTool(stop_streaming),
    "google_search": google_search,
    "google_search_multi": GoogleSearchTool(bypass_multi_tools_limit=True),
    "enterprise_web_search": enterprise_web_search_tool,
    "url_context": url_context,
    "google_maps_grounding": google_maps_grounding,
    "load_web_page": load_web_page,
    "transfer_to_agent": transfer_to_agent,
    "spawn_subagent": spawn_subagent,
    "call_registered_agent": call_registered_agent,
    "list_registered_agents": list_registered_agents,
    "subagent_status": subagent_status,
    "subagent_wait": subagent_wait,
    "subagent_cancel": subagent_cancel,
    "subagent_list": subagent_list,
    "authenticated_service_echo": _DEFAULT_AUTH_TOOL,
}


def register_streaming_tool(name: str, fn: Callable[..., Any]) -> None:
    """Register an `AsyncGenerator` streaming tool for ADK Live sessions."""
    key = str(name).strip()
    if not key:
        raise ValueError("Streaming tool name must not be empty")
    if not inspect.isasyncgenfunction(fn):
        raise DomainError(
            f"Streaming tool '{key}' must be an async generator function (async def ... yield)"
        )
    BUILTIN_TOOL_REGISTRY[key] = FunctionTool(fn)


def unregister_streaming_tool(name: str) -> None:
    """Remove a previously registered custom streaming tool."""
    key = str(name).strip()
    if key:
        BUILTIN_TOOL_REGISTRY.pop(key, None)


_DEFAULT_CASCADED_PENDING_NOTE = (
    "The result will arrive asynchronously. Do not guess it."
)


def _default_is_cascaded_live(tool_context: ToolContext) -> bool:
    state = getattr(tool_context, "state", None)
    if state is None:
        return False
    if bool(state.get("temp:live_cascaded")):
        return True
    return str(state.get("temp:live_architecture") or "").strip().lower() == "cascaded"


class NonBlockingLiveTool(FunctionTool):
    """ADK `FunctionTool` wrapper preventing slow tools from stalling Live BIDI audio streams.

    - Native Live mode: runs as an async-generator tool with `Behavior.NON_BLOCKING` and
      tool-wide `SILENT` scheduling so ADK's initial placeholder does not trigger a second
      spoken turn, optionally emitting one interim `still_working` response and yielding the
      final `FunctionResponse` with `WHEN_IDLE` (or configured `scheduling`).
    - Cascaded Live mode: delegates to a plain twin that returns `{"status": "pending", ...}`
      immediately and invokes `cascaded_callback(tool_name, result)` when the background task
      completes.
    """

    def __init__(
        self,
        func: Callable[..., Any],
        *,
        native_wrapper: Callable[..., Any],
        cascaded_twin: FunctionTool,
        is_cascaded_fn: Optional[Callable[[ToolContext], bool]] = None,
        bg_tasks: Optional[set[asyncio.Task[Any]]] = None,
    ) -> None:
        super().__init__(native_wrapper)
        self._orig_func = func
        self._cascaded_twin = cascaded_twin
        self._is_cascaded_fn = is_cascaded_fn or _default_is_cascaded_live
        self._bg_tasks: set[asyncio.Task[Any]] = bg_tasks if bg_tasks is not None else set()
        self.behavior = types.Behavior.NON_BLOCKING
        self.response_scheduling = types.FunctionResponseScheduling.SILENT

    def _is_cascaded(self, tool_context: ToolContext) -> bool:
        return bool(self._is_cascaded_fn(tool_context))

    @override
    async def process_llm_request(
        self,
        *,
        tool_context: ToolContext,
        llm_request: LlmRequest,
    ) -> None:
        if self._is_cascaded(tool_context):
            await self._cascaded_twin.process_llm_request(
                tool_context=tool_context,
                llm_request=llm_request,
            )
        else:
            await super().process_llm_request(
                tool_context=tool_context,
                llm_request=llm_request,
            )

    @override
    async def run_async(
        self,
        *,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> Any:
        if self._is_cascaded(tool_context):
            return await self._cascaded_twin.run_async(
                args=args,
                tool_context=tool_context,
            )
        return await super().run_async(args=args, tool_context=tool_context)

    async def cancel_pending_tasks(self) -> int:
        """Cancel and await any background tasks spawned in cascaded mode."""
        tasks = [t for t in self._bg_tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)


def wrap_non_blocking_live_tool(
    func: Callable[..., Awaitable[Any]],
    *,
    scheduling: types.FunctionResponseScheduling = types.FunctionResponseScheduling.WHEN_IDLE,
    still_working_after_seconds: Optional[float] = 8.0,
    still_working_message: Optional[str] = None,
    cascaded_callback: Optional[Callable[[str, Any], Any]] = None,
    is_cascaded_fn: Optional[Callable[[ToolContext], bool]] = None,
) -> NonBlockingLiveTool:
    """Wrap an async tool coroutine for non-blocking execution in Native & Cascaded Live sessions."""
    if not inspect.iscoroutinefunction(func):
        raise DomainError(
            f"Non-blocking live tool '{getattr(func, '__name__', func)}' must be an async def coroutine function"
        )

    tool_name = func.__name__
    bg_tasks: set[asyncio.Task[Any]] = set()
    interim_timeout = (
        float(still_working_after_seconds)
        if still_working_after_seconds is not None and float(still_working_after_seconds) > 0
        else None
    )
    interim_msg = (
        still_working_message.strip()
        if still_working_message and still_working_message.strip()
        else f"Still working on {tool_name}..."
    )

    @functools.wraps(func)
    async def _native_run(
        *args: Any, **kwargs: Any
    ) -> AsyncIterator[types.FunctionResponse]:
        work_task = asyncio.create_task(
            func(*args, **kwargs),
            name=f"live-tool-{tool_name}",
        )
        try:
            if interim_timeout is not None:
                done, _ = await asyncio.wait(
                    {work_task},
                    timeout=interim_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    yield types.FunctionResponse(
                        name=tool_name,
                        response={
                            "status": "still_working",
                            "tool": tool_name,
                            "message": interim_msg,
                        },
                        scheduling=types.FunctionResponseScheduling.WHEN_IDLE,
                    )
            result = await work_task
        finally:
            if not work_task.done():
                work_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await work_task

        resp_payload = result if isinstance(result, dict) else {"result": result}
        yield types.FunctionResponse(
            name=tool_name,
            response=resp_payload,
            scheduling=scheduling,
        )

    async def _deliver_cascaded(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        try:
            result = await func(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Cascaded non-blocking tool '%s' failed: %s", tool_name, exc, exc_info=True)
            result = {"status": "error", "tool": tool_name, "error": str(exc)}
        if cascaded_callback is not None:
            try:
                cb_res = cascaded_callback(tool_name, result)
                if inspect.isawaitable(cb_res):
                    await cb_res
            except Exception as cb_exc:
                logger.warning(
                    "Cascaded callback for tool '%s' failed: %s",
                    tool_name,
                    cb_exc,
                    exc_info=True,
                )

    @functools.wraps(func)
    async def _cascaded_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        task = asyncio.create_task(
            _deliver_cascaded(args, kwargs),
            name=f"live-cascaded-tool-{tool_name}",
        )
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return {
            "status": "pending",
            "tool": tool_name,
            "note": _DEFAULT_CASCADED_PENDING_NOTE,
        }

    # Ensure FunctionTool inspects the exact parameter signature of `func` while keeping
    # the wrapped async-generator / coroutine return type clean for ADK.
    orig_sig = inspect.signature(func)
    _native_run.__signature__ = orig_sig.replace(  # type: ignore[attr-defined]
        return_annotation=AsyncIterator[types.FunctionResponse]
    )
    _cascaded_run.__signature__ = orig_sig.replace(  # type: ignore[attr-defined]
        return_annotation=dict[str, Any]
    )

    cascaded_twin = FunctionTool(_cascaded_run)
    return NonBlockingLiveTool(
        func,
        native_wrapper=_native_run,
        cascaded_twin=cascaded_twin,
        is_cascaded_fn=is_cascaded_fn,
        bg_tasks=bg_tasks,
    )


def register_non_blocking_live_tool(
    name: str,
    func: Callable[..., Awaitable[Any]],
    **kwargs: Any,
) -> NonBlockingLiveTool:
    """Wrap an async function with `wrap_non_blocking_live_tool` and register it."""
    key = str(name).strip()
    if not key:
        raise ValueError("Non-blocking live tool name must not be empty")
    wrapped = wrap_non_blocking_live_tool(func, **kwargs)
    BUILTIN_TOOL_REGISTRY[key] = wrapped
    return wrapped


def apply_live_tool_options(
    tools: list[Any],
    tool_options: dict[str, dict[str, str]],
) -> list[Any]:
    """Return a tool list with ADK `behavior` / `response_scheduling` applied without mutating shared singletons."""
    if not tools or not tool_options:
        return tools
    wildcard_opt = tool_options.get("*")
    updated: list[Any] = []
    for tool in tools:
        tool_name = getattr(tool, "name", None) or (
            getattr(tool, "__name__", None) if callable(tool) else None
        )
        opt = (
            tool_options.get(str(tool_name))
            if tool_name and str(tool_name) in tool_options
            else wildcard_opt
        )
        if not opt or (not isinstance(tool, FunctionTool) and not callable(tool)):
            updated.append(tool)
            continue
        cloned = copy.copy(tool) if isinstance(tool, FunctionTool) else FunctionTool(tool)
        if opt.get("behavior"):
            cloned.behavior = types.Behavior(opt["behavior"])
        if opt.get("response_scheduling"):
            cloned.response_scheduling = types.FunctionResponseScheduling(
                opt["response_scheduling"]
            )
        updated.append(cloned)
    return updated


def resolve_builtin_tools(
    tool_names: list[str],
    *,
    model_provider: Optional[str] = None,
    settings: Optional[Settings] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[Any] = None,
    default_model_name: Optional[str] = None,
    skip_model_consult: bool = False,
) -> list[Any]:
    """Resolve enabled built-in tool functions, ADK tools, or provider native tools."""
    tools: list[Any] = []
    for name in tool_names:
        if name == "generate_image" and settings is not None:
            tools.append(
                _DynamicDefaultMediaFunctionTool(
                    generate_image,
                    setting_attr="default_image_model",
                    modality="image",
                    settings=settings,
                )
            )
            continue
        if name == "generate_video" and settings is not None:
            tools.append(
                _DynamicDefaultMediaLongRunningTool(
                    generate_video,
                    setting_attr="default_video_model",
                    modality="video",
                    settings=settings,
                )
            )
            continue
        if name in ("web_search", "web_search_preview"):
            if is_openai_responses_provider(model_provider):
                tools.append(
                    normalize_provider_tool_spec(name, model_provider=model_provider)
                )
            elif model_provider is None or is_gemini_provider(model_provider):
                tools.append(
                    BUILTIN_TOOL_REGISTRY["google_search_multi"]
                    if len(tool_names) > 1
                    else google_search
                )
            else:
                raise DomainError(
                    f"Native '{name}' tool is not supported for model_provider '{model_provider}'"
                )
            continue
        if name == "code_interpreter":
            if is_openai_responses_provider(model_provider):
                tools.append(
                    normalize_provider_tool_spec(name, model_provider=model_provider)
                )
            else:
                raise DomainError(
                    f"Native 'code_interpreter' tool is not supported for model_provider '{model_provider}'"
                )
            continue
        fn = BUILTIN_TOOL_REGISTRY.get(name)
        if fn is not None:
            tools.append(fn)
        elif name == "model_consult":
            if skip_model_consult:
                continue
            cfg = settings or get_settings()
            tools.append(
                _build_model_consult_tool(
                    {},
                    settings=cfg,
                    default_provider=model_provider,
                    default_model_name=default_model_name,
                    api_key=api_key,
                    api_base=api_base,
                    provider_credentials=provider_credentials,
                )
            )
    return tools


def _build_model_consult_tool(
    raw_spec: Any,
    *,
    settings: Settings,
    default_provider: Optional[str],
    default_model_name: Optional[str] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[Any] = None,
) -> Any:
    """Build ADK `ModelConsultTool` with BYOK routing, SSRF protection, and usage metering."""
    from google.adk.models.base_llm import BaseLlm
    from google.adk.tools.model_consult import ModelConsultContextConfig, ModelConsultTool
    from saas_agent.agent_runtime.mcp_skills import validate_remote_url
    from saas_agent.agent_runtime.model_router import (
        _MeteredAuxiliaryLlm,
        _lookup_provider_creds,
        normalize_provider_name,
        resolve_adk_model,
    )

    spec = dict(raw_spec) if isinstance(raw_spec, dict) else {}
    if spec.get("api_base"):
        validate_remote_url(
            str(spec["api_base"]),
            allow_private=bool(getattr(settings, "allow_private_remote_urls", False)),
        )

    kwargs: dict[str, Any] = {}
    advisor_llm: Any = None
    explicit_provider = spec.get("model_provider") or spec.get("advisor_model_provider")
    raw_model = spec.get("model")

    if isinstance(raw_model, BaseLlm):
        advisor_llm = raw_model
    elif explicit_provider or isinstance(raw_model, str) or default_provider:
        adv_provider = str(explicit_provider or default_provider or settings.default_model_provider)
        adv_model_name = str(
            (raw_model if isinstance(raw_model, str) and raw_model.strip() else None)
            or spec.get("model_name")
            or (
                default_model_name
                if not explicit_provider
                and default_provider
                and normalize_provider_name(adv_provider) == normalize_provider_name(default_provider)
                else None
            )
            or settings.default_model_name
        )
        cred_key, cred_base = _lookup_provider_creds(
            provider_credentials, adv_provider, adv_model_name
        )
        if (
            cred_key is None
            and cred_base is None
            and default_provider
            and normalize_provider_name(adv_provider) == normalize_provider_name(default_provider)
        ):
            cred_key = api_key
            cred_base = api_base
        eff_key = cred_key if cred_key is not None else spec.get("api_key")
        eff_base = str(spec["api_base"]) if spec.get("api_base") else cred_base
        advisor_llm = resolve_adk_model(
            model_provider=adv_provider,
            model_name=adv_model_name,
            api_key=eff_key,
            api_base=eff_base,
            provider_credentials=provider_credentials,
            settings=settings,
        )
    elif raw_model is not None:
        advisor_llm = raw_model
    else:
        advisor_llm = resolve_adk_model(
            model_provider=settings.default_model_provider,
            model_name=settings.default_model_name,
            provider_credentials=provider_credentials,
            settings=settings,
        )

    if isinstance(advisor_llm, BaseLlm) and not isinstance(advisor_llm, _MeteredAuxiliaryLlm):
        advisor_llm = _MeteredAuxiliaryLlm(inner=advisor_llm)
    if advisor_llm is not None:
        kwargs["model"] = advisor_llm

    for int_key in ("max_uses", "session_max_uses", "max_output_tokens"):
        if spec.get(int_key) is not None:
            kwargs[int_key] = int(spec[int_key])
    if spec.get("timeout_seconds") is not None:
        kwargs["timeout_seconds"] = float(spec["timeout_seconds"])
    for str_key in (
        "thinking_level",
        "name",
        "description",
        "executor_instruction",
        "advisor_instruction",
    ):
        if spec.get(str_key) is not None:
            kwargs[str_key] = str(spec[str_key])
    for bool_key in ("include_agent_instruction", "include_tool_inventory"):
        if spec.get(bool_key) is not None:
            kwargs[bool_key] = bool(spec[bool_key])
    if isinstance(spec.get("context_config"), dict):
        kwargs["context_config"] = ModelConsultContextConfig(**spec["context_config"])
    return ModelConsultTool(**kwargs)


def resolve_configured_tools(
    agent_cfg: dict[str, Any],
    *,
    settings: Optional[Settings] = None,
    model_provider: Optional[str] = None,
    app_id: Optional[Any] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[Any] = None,
    model_name: Optional[str] = None,
) -> list[Any]:
    """Resolve parameterized ADK tools and declarative ``provider_tools``."""
    cfg = settings or get_settings()
    resolved: list[Any] = []

    raw_examples = agent_cfg.get("examples")
    if isinstance(raw_examples, list) and raw_examples:
        resolved.append(ExampleTool(examples=raw_examples))

    raw_auth_tools = agent_cfg.get("authenticated_tools")
    if isinstance(raw_auth_tools, list):
        for spec in raw_auth_tools:
            if isinstance(spec, dict):
                resolved.append(build_authenticated_function_tool(spec))

    raw_bash = agent_cfg.get("bash_tool")
    if raw_bash:
        if not cfg.allow_bash_tool:
            raise PermissionDeniedError(
                "ExecuteBashTool is disabled for multi-app safety "
                "(set SAAS_AGENT_ALLOW_BASH_TOOL=true to allow)."
            )
        bash_cfg = raw_bash if isinstance(raw_bash, dict) else {}
        base_dir = Path(cfg.skills_dir).resolve() if cfg.skills_dir else None
        raw_ws = bash_cfg.get("workspace")
        if raw_ws:
            candidate_ws = Path(str(raw_ws))
            if base_dir is not None:
                ws_path = (
                    candidate_ws.resolve()
                    if candidate_ws.is_absolute()
                    else (base_dir / candidate_ws).resolve()
                )
                if not ws_path.is_relative_to(base_dir):
                    raise PermissionDeniedError(
                        f"Bash tool workspace '{raw_ws}' escapes configured skills_dir"
                    )
            elif cfg.allow_local_environment:
                ws_path = candidate_ws.resolve()
            else:
                raise PermissionDeniedError(
                    "ExecuteBashTool workspace requires SAAS_AGENT_SKILLS_DIR or SAAS_AGENT_ALLOW_LOCAL_ENVIRONMENT=true"
                )
        elif base_dir is not None:
            ws_path = base_dir
        else:
            raise DomainError(
                "Bash tool requires 'workspace' or configured SAAS_AGENT_SKILLS_DIR"
            )
        prefixes = tuple(str(p) for p in (bash_cfg.get("allowed_command_prefixes") or ("*",)))
        raw_blocked = bash_cfg.get("blocked_operators")
        blocked_ops = (
            tuple(str(o) for o in raw_blocked)
            if raw_blocked is not None
            else _DEFAULT_BASH_BLOCKED_OPERATORS
        )
        timeout_sec = (
            int(bash_cfg["timeout_seconds"])
            if bash_cfg.get("timeout_seconds") is not None
            else 30
        )
        policy = BashToolPolicy(
            allowed_command_prefixes=prefixes,
            blocked_operators=blocked_ops,
            timeout_seconds=timeout_sec,
            max_memory_bytes=(
                int(bash_cfg["max_memory_bytes"])
                if bash_cfg.get("max_memory_bytes") is not None
                else None
            ),
            max_file_size_bytes=(
                int(bash_cfg["max_file_size_bytes"])
                if bash_cfg.get("max_file_size_bytes") is not None
                else None
            ),
            max_child_processes=(
                int(bash_cfg["max_child_processes"])
                if bash_cfg.get("max_child_processes") is not None
                else None
            ),
        )
        resolved.append(ExecuteBashTool(workspace=ws_path, policy=policy))

    raw_retrieval = agent_cfg.get("retrieval_tools")
    if isinstance(raw_retrieval, list):
        for r_spec in raw_retrieval:
            if isinstance(r_spec, dict):
                r_type = str(r_spec.get("type") or "").strip().lower()
                if r_type in ("openai_file_search", "file_search"):
                    resolved.append(
                        normalize_provider_tool_spec(
                            {**r_spec, "type": "file_search"},
                            model_provider=model_provider,
                        )
                    )
                else:
                    resolved.append(
                        build_retrieval_tool(r_spec, settings=cfg, app_id=app_id)
                    )

    raw_consult = agent_cfg.get("model_consult")
    if raw_consult:
        resolved.append(
            _build_model_consult_tool(
                raw_consult,
                settings=cfg,
                default_provider=model_provider,
                default_model_name=model_name,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=provider_credentials,
            )
        )

    raw_provider_tools = agent_cfg.get("provider_tools")
    if isinstance(raw_provider_tools, list):
        for pt_spec in raw_provider_tools:
            if isinstance(pt_spec, dict) and pt_spec.get("enabled") is False:
                continue
            if isinstance(pt_spec, (str, dict)):
                resolved.append(
                    normalize_provider_tool_spec(
                        pt_spec,
                        model_provider=model_provider,
                    )
                )

    if is_openai_responses_provider(model_provider):
        raw_exec = agent_cfg.get("code_executor")
        exec_type = (
            str(raw_exec.get("type") or raw_exec.get("mode") or "").strip().lower()
            if isinstance(raw_exec, dict)
            else str(raw_exec or "").strip().lower()
        )
        if exec_type in ("built_in", "provider_built_in"):
            exec_spec: dict[str, Any] = {"type": "code_interpreter"}
            if isinstance(raw_exec, dict) and raw_exec.get("container") is not None:
                exec_spec["container"] = raw_exec["container"]
            resolved.append(
                normalize_provider_tool_spec(
                    exec_spec,
                    model_provider=model_provider,
                )
            )

    return resolved
