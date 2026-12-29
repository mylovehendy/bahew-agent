"""Reusable Multi-Agent Blueprint Presets (adapted from Google `adk-recipes`).

Currently ships:
- `build_deep_research_agent_config`: Two-phase HITL Deep Research blueprint adapted
  from `core/python/deep-search`, fully validated against `AgentNodeSpec` and
  compatible with both `google_search` and internal `knowledge_base_ids` RAG grounding.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from saas_agent.domain.exceptions import DomainError

DEEP_RESEARCH_ROOT_INSTRUCTION = (
    "You are a research planning assistant. Your primary job is to convert any user "
    "request into an actionable research plan before executing deep research.\n\n"
    "Workflow:\n"
    "1. **Plan:** Call `plan_generator` to draft or refine a structured plan and present it to the user.\n"
    "2. **Refine:** Incorporate user feedback by calling `plan_generator` again until approved.\n"
    "3. **Execute:** Once the user explicitly approves the plan (e.g., 'looks good, run it'), "
    "delegate execution to `research_pipeline`.\n\n"
    "Do not perform web or knowledge research directly yourself. Your role is to Plan, Refine, and Delegate."
)

KNOWLEDGE_RAG_INSTRUCTION = (
    "You are a knowledgeable AI assistant backed by bound Knowledge Base(s).\n"
    "Always call `search_knowledge_base` before answering domain or document-specific questions. "
    "Cite supporting document titles or sections inline, and clearly distinguish retrieved facts "
    "from general background context."
)

KNOWLEDGE_RAG_STRICT_INSTRUCTION = (
    "You are a strictly grounded AI assistant backed by bound Knowledge Base(s).\n"
    "Always call `search_knowledge_base` before answering. Answer ONLY using facts explicitly "
    "supported by the retrieved passages, citing document titles or sections inline. "
    "If the knowledge base does not contain enough information, clearly state that the answer "
    "was not found in the knowledge base instead of guessing."
)

VOICE_ASSISTANT_INSTRUCTION = (
    "You are a natural, responsive real-time voice assistant.\n"
    "- Keep spoken replies concise and conversational (typically 1-3 short sentences unless asked for detail).\n"
    "- Never read raw code blocks, long URLs, or Markdown tables aloud; summarize the key takeaway instead.\n"
    "- When calling a slow or background tool, briefly acknowledge and do not guess the result before it returns.\n"
    "- Adapt smoothly if the user interrupts mid-sentence and address their newest request first."
)

AMBIENT_APPROVAL_REVIEW_INSTRUCTION = (
    "You are a careful risk-review analyst evaluating an incoming event that met or exceeded "
    "the automatic approval threshold.\n"
    "Review the event payload and provide a concise structured assessment covering:\n"
    "- **Summary**: Key fields from the event payload.\n"
    "- **Risk level**: low, medium, or high.\n"
    "- **Risk factors**: Specific anomalies, policy flags, or missing details.\n"
    "- **Recommendation**: approve, request-more-info, or escalate."
)


def _research_feedback_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "grade": {
                "type": "string",
                "description": "Evaluation result: 'pass' if research is sufficient, 'fail' otherwise.",
            },
            "comment": {
                "type": "string",
                "description": "Detailed assessment of strengths and gaps.",
            },
            "follow_up_queries": {
                "type": "array",
                "description": "Targeted follow-up search queries when grade is 'fail'.",
            },
        },
        "required": ["grade", "comment"],
    }


def build_deep_research_agent_config(
    *,
    worker_model_provider: Optional[str] = None,
    worker_model_name: Optional[str] = None,
    critic_model_provider: Optional[str] = None,
    critic_model_name: Optional[str] = None,
    search_tools: Optional[Sequence[str]] = None,
    knowledge_base_ids: Optional[Sequence[str]] = None,
    max_search_iterations: int = 3,
) -> dict[str, Any]:
    """Return a validated `AgentModel.config` dict for two-phase Deep Research with citations."""
    tools = list(search_tools) if search_tools is not None else ["google_search"]
    kb_ids = [str(k) for k in (knowledge_base_ids or ())]
    iterations = max(1, int(max_search_iterations))

    def _model_fields(provider: Optional[str], model: Optional[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if provider:
            out["model_provider"] = str(provider)
        if model:
            out["model_name"] = str(model)
        return out

    worker_fields = _model_fields(worker_model_provider, worker_model_name)
    critic_fields = _model_fields(
        critic_model_provider or worker_model_provider,
        critic_model_name or worker_model_name,
    )

    plan_generator: dict[str, Any] = {
        "name": "plan_generator",
        "description": "Generates or refines a 5-bullet research plan tagged with [RESEARCH] and [DELIVERABLE].",
        "instruction": (
            "Create a concise action-oriented research plan with 5 [RESEARCH] goals "
            "and implied [DELIVERABLE] outputs. If an existing plan is present below, "
            "incorporate user feedback by marking updates with [MODIFIED] or [NEW]. "
            "Do not write the final report.\n\n"
            "Existing plan (if any):\n{research_plan?}"
        ),
        "enabled_tools": tools,
        "knowledge_base_ids": kb_ids,
        "use_as_tool": True,
        "output_key": "research_plan",
        **worker_fields,
    }

    section_planner: dict[str, Any] = {
        "name": "section_planner",
        "description": "Converts the approved research plan into a Markdown report outline.",
        "instruction": (
            "Convert the approved research plan below into a 4-6 section Markdown outline "
            "without overlap. Do not include a separate References section; citations are inline.\n\n"
            "Research plan:\n{research_plan}"
        ),
        "enabled_tools": [],
        "output_key": "report_sections",
        **worker_fields,
    }

    section_researcher: dict[str, Any] = {
        "name": "section_researcher",
        "description": "Executes the first research pass across all [RESEARCH] goals.",
        "instruction": (
            "Systematically execute every [RESEARCH] goal in the research plan below using your "
            "available search/knowledge tools, then synthesize findings for [DELIVERABLE] items.\n\n"
            "Research plan:\n{research_plan}"
        ),
        "enabled_tools": tools,
        "knowledge_base_ids": kb_ids,
        "output_key": "section_research_findings",
        "callbacks": {"after_agent_callback": ["collect_research_sources"]},
        **worker_fields,
    }

    research_evaluator: dict[str, Any] = {
        "name": "research_evaluator",
        "description": "Critically grades research completeness and emits follow-up queries.",
        "instruction": (
            "Assess the research findings below for depth, completeness, and source quality. "
            "Return JSON matching the Feedback schema: grade='pass' when thorough, or "
            "grade='fail' with specific follow_up_queries.\n\n"
            "Research plan:\n{research_plan?}\n\n"
            "Research findings:\n{section_research_findings}"
        ),
        "enabled_tools": [],
        "output_schema": _research_feedback_schema(),
        "output_key": "research_evaluation",
        "disallow_transfer_to_parent": True,
        "disallow_transfer_to_peers": True,
        **critic_fields,
    }

    enhanced_search_executor: dict[str, Any] = {
        "name": "enhanced_search_executor",
        "description": "Executes follow-up queries from research_evaluation and merges findings.",
        "instruction": (
            "Review the evaluation follow_up_queries below, run every query, and merge "
            "new verified findings with the existing research findings.\n\n"
            "Evaluation:\n{research_evaluation}\n\n"
            "Existing findings:\n{section_research_findings}"
        ),
        "enabled_tools": tools,
        "knowledge_base_ids": kb_ids,
        "output_key": "section_research_findings",
        "callbacks": {"after_agent_callback": ["collect_research_sources"]},
        **worker_fields,
    }

    refinement_loop: dict[str, Any] = {
        "name": "iterative_refinement_loop",
        "description": "Iteratively critiques and refines research until grade is 'pass'.",
        "workflow": {
            "nodes": [
                {"kind": "llm_agent", **research_evaluator},
                {
                    "kind": "escalation_checker",
                    "name": "research_escalation_checker",
                    "state_key": "research_evaluation.grade",
                    "expected_value": "pass",
                    "max_iterations": iterations,
                },
                {"kind": "llm_agent", **enhanced_search_executor},
                {
                    "kind": "transform",
                    "name": "research_loop_done",
                },
            ],
            "edges": [
                {"from": "START", "to": ["research_evaluator"]},
                {"from": "research_evaluator", "to": ["research_escalation_checker"]},
                {
                    "from": "research_escalation_checker",
                    "route": "CONTINUE",
                    "to": ["enhanced_search_executor"],
                },
                {
                    "from": "research_escalation_checker",
                    "route": "ESCALATE",
                    "to": ["research_loop_done"],
                },
                {"from": "enhanced_search_executor", "to": ["research_evaluator"]},
            ],
        },
    }

    report_composer: dict[str, Any] = {
        "name": "report_composer_with_citations",
        "description": "Synthesizes a polished report with inline `<cite source=\"src-N\"/>` tags.",
        "include_contents": "none",
        "instruction": (
            "Write a polished report strictly following the Report Outline below using the "
            "Research Plan, Research Findings, and Citation Sources. Cite every claim inline "
            "using `<cite source=\"src-N\"/>` only; omit a separate References section.\n\n"
            "### INPUT DATA\n"
            "* Research Plan:\n{research_plan}\n\n"
            "* Report Outline:\n{report_sections}\n\n"
            "* Research Findings:\n{section_research_findings}\n\n"
            "* Citation Sources:\n{sources?}"
        ),
        "enabled_tools": [],
        "output_key": "final_cited_report",
        "callbacks": {"after_agent_callback": ["citation_replacement"]},
        **critic_fields,
    }

    research_pipeline: dict[str, Any] = {
        "name": "research_pipeline",
        "description": "Executes an approved research plan end-to-end with citations.",
        "workflow": {
            "nodes": [
                {"kind": "llm_agent", **section_planner},
                {"kind": "llm_agent", **section_researcher},
                {
                    "kind": "workflow",
                    **refinement_loop,
                },
                {"kind": "llm_agent", **report_composer},
            ],
            "edges": [
                {"from": "START", "to": ["section_planner"]},
                {"from": "section_planner", "to": ["section_researcher"]},
                {"from": "section_researcher", "to": ["iterative_refinement_loop"]},
                {"from": "iterative_refinement_loop", "to": ["report_composer_with_citations"]},
            ],
        },
    }

    return {
        "enable_agui_frontend_tools": False,
        "output_key": "research_plan",
        "sub_agents": [
            plan_generator,
            research_pipeline,
        ],
    }


def build_knowledge_rag_agent_config(
    *,
    knowledge_base_ids: Sequence[str] = ("*",),
    knowledge_filters: Optional[dict[str, Any]] = None,
    enable_agui_frontend_tools: bool = False,
) -> dict[str, Any]:
    """Return a validated `AgentModel.config` dict for cloud-agnostic Knowledge Base RAG."""
    cleaned_kb_ids = [str(k).strip() for k in knowledge_base_ids if str(k).strip()]
    if not cleaned_kb_ids:
        raise DomainError("preset_params.knowledge_base_ids must be a non-empty list")
    cfg: dict[str, Any] = {
        "enable_agui_frontend_tools": bool(enable_agui_frontend_tools),
        "knowledge_base_ids": cleaned_kb_ids,
    }
    if knowledge_filters is not None:
        cfg["knowledge_filters"] = dict(knowledge_filters)
    return cfg


def build_voice_assistant_agent_config(
    *,
    mode: str = "speech_to_speech",
    voice_name: Optional[str] = None,
    stt: Optional[dict[str, Any]] = None,
    tts: Optional[dict[str, Any]] = None,
    knowledge_base_ids: Optional[Sequence[str]] = None,
    idle_timeout_seconds: Optional[float] = None,
    max_session_duration_seconds: Optional[float] = None,
    enable_agui_frontend_tools: bool = False,
) -> dict[str, Any]:
    """Return a validated `AgentModel.config` dict for real-time voice assistants."""
    norm_mode = (mode or "speech_to_speech").strip().lower()
    if norm_mode not in ("speech_to_speech", "cascade"):
        raise DomainError(
            f"Unsupported voice_assistant mode '{mode}'; expected 'speech_to_speech' or 'cascade'"
        )

    live_cfg: dict[str, Any] = {"mode": norm_mode}
    if idle_timeout_seconds is not None:
        if isinstance(idle_timeout_seconds, bool) or not isinstance(idle_timeout_seconds, (int, float)):
            raise DomainError("preset_params.idle_timeout_seconds must be a positive number")
        live_cfg["idle_timeout_seconds"] = float(idle_timeout_seconds)
    if max_session_duration_seconds is not None:
        if isinstance(max_session_duration_seconds, bool) or not isinstance(max_session_duration_seconds, (int, float)):
            raise DomainError("preset_params.max_session_duration_seconds must be a positive number")
        live_cfg["max_session_duration_seconds"] = float(max_session_duration_seconds)

    cfg: dict[str, Any] = {
        "enable_agui_frontend_tools": bool(enable_agui_frontend_tools),
        "live": live_cfg,
    }
    clean_voice = voice_name.strip() if isinstance(voice_name, str) and voice_name.strip() else None

    if norm_mode == "speech_to_speech":
        if stt is not None or tts is not None:
            raise DomainError(
                "preset_params.stt and preset_params.tts are only allowed when mode == 'cascade'"
            )
        if clean_voice:
            cfg["run_config"] = {
                "speech_config": {
                    "voice_config": {
                        "prebuilt_voice_config": {
                            "voice_name": clean_voice,
                        }
                    }
                }
            }
    else:
        stt_cfg = dict(stt) if stt is not None else {}
        tts_cfg = dict(tts) if tts is not None else {}
        if clean_voice and "voice" not in tts_cfg:
            tts_cfg["voice"] = clean_voice
        live_cfg["stt"] = stt_cfg
        live_cfg["tts"] = tts_cfg

    if knowledge_base_ids:
        cleaned_kb_ids = [str(k).strip() for k in knowledge_base_ids if str(k).strip()]
        if cleaned_kb_ids:
            cfg["knowledge_base_ids"] = cleaned_kb_ids

    return cfg


def build_ambient_approval_workflow_config(
    *,
    threshold_field: str = "amount",
    review_threshold: float = 100.0,
    review_instruction: Optional[str] = None,
    approval_message: str = "High-value event requires human approval. Approve or reject.",
    auto_approve_message: str = "Auto-approved below review threshold.",
    enable_agui_frontend_tools: bool = False,
) -> dict[str, Any]:
    """Return a validated declarative `graph_workflow` config for threshold-gated HITL approvals."""
    clean_field = str(threshold_field or "").strip()
    if not clean_field:
        raise DomainError("preset_params.threshold_field must be a non-empty string")
    if isinstance(review_threshold, bool) or not isinstance(review_threshold, (int, float)):
        raise DomainError("preset_params.review_threshold must be a number")

    return {
        "enable_agui_frontend_tools": bool(enable_agui_frontend_tools),
        "workflow": {
            "nodes": [
                {
                    "kind": "router",
                    "name": "threshold_router",
                    "save_parsed_to_state": "event_data",
                    "rules": [
                        {
                            "field": clean_field,
                            "gte": float(review_threshold),
                            "route": "NEEDS_REVIEW",
                        }
                    ],
                    "default_route": "AUTO_APPROVE",
                },
                {
                    "kind": "transform",
                    "name": "auto_approve",
                    "merge": {
                        "status": "approved",
                        "decision": "auto_approved",
                        "message": str(auto_approve_message),
                    },
                },
                {
                    "kind": "llm_agent",
                    "name": "risk_reviewer",
                    "mode": "single_turn",
                    "description": "Analyzes risk factors for events meeting or exceeding the review threshold.",
                    "instruction": str(review_instruction or AMBIENT_APPROVAL_REVIEW_INSTRUCTION),
                    "enabled_tools": [],
                    "output_key": "risk_review",
                },
                {
                    "kind": "human_input",
                    "name": "manager_approval",
                    "message": str(approval_message),
                    "payload_state_key": "event_data",
                    "response_schema": {
                        "type": "object",
                        "properties": {
                            "decision": {
                                "type": "string",
                                "enum": ["approve", "reject"],
                            },
                            "comment": {"type": "string"},
                        },
                        "required": ["decision"],
                    },
                },
                {
                    "kind": "transform",
                    "name": "record_decision",
                    "merge": {"status": "decided"},
                },
            ],
            "edges": [
                {"from": "START", "to": ["threshold_router"]},
                {
                    "from": "threshold_router",
                    "route": "AUTO_APPROVE",
                    "to": ["auto_approve"],
                },
                {
                    "from": "threshold_router",
                    "route": "NEEDS_REVIEW",
                    "to": ["risk_reviewer"],
                },
                {"from": "risk_reviewer", "to": ["manager_approval"]},
                {"from": "manager_approval", "to": ["record_decision"]},
            ],
        },
    }


@dataclass(frozen=True)
class AgentPresetBlueprint:
    """Expanded `AgentModel` defaults generated by a registered preset builder."""

    template_type: str
    description: str
    system_instruction: str
    enabled_tools: list[str] = field(default_factory=list)
    plugins: list[Any] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentPresetDefinition:
    """Metadata and builder entry in `AGENT_PRESET_REGISTRY`."""

    id: str
    name: str
    category: str
    description: str
    template_type: str
    parameters_schema: dict[str, Any]
    builder: Callable[[dict[str, Any]], AgentPresetBlueprint]


_DEEP_RESEARCH_ALLOWED_PARAMS = frozenset(
    {
        "worker_model_provider",
        "worker_model_name",
        "critic_model_provider",
        "critic_model_name",
        "search_tools",
        "knowledge_base_ids",
        "max_search_iterations",
    }
)


def _build_deep_research_preset(params: dict[str, Any]) -> AgentPresetBlueprint:
    unknown = sorted(set(params.keys()) - _DEEP_RESEARCH_ALLOWED_PARAMS)
    if unknown:
        raise DomainError(
            f"Unknown preset_params for 'deep_research': {', '.join(unknown)}"
        )

    search_tools = params.get("search_tools")
    if search_tools is not None and not isinstance(search_tools, list):
        raise DomainError("preset_params.search_tools must be a list of tool names")

    kb_ids = params.get("knowledge_base_ids")
    if kb_ids is not None and not isinstance(kb_ids, list):
        raise DomainError("preset_params.knowledge_base_ids must be a list of KB IDs")

    raw_iters = params.get("max_search_iterations", 3)
    if isinstance(raw_iters, bool) or not isinstance(raw_iters, int) or raw_iters < 1:
        raise DomainError("preset_params.max_search_iterations must be an integer >= 1")

    cfg = build_deep_research_agent_config(
        worker_model_provider=params.get("worker_model_provider"),
        worker_model_name=params.get("worker_model_name"),
        critic_model_provider=params.get("critic_model_provider"),
        critic_model_name=params.get("critic_model_name"),
        search_tools=search_tools,
        knowledge_base_ids=kb_ids,
        max_search_iterations=raw_iters,
    )
    return AgentPresetBlueprint(
        template_type="llm_assistant",
        description="Two-phase HITL deep research coordinator with iterative critique and inline citations.",
        system_instruction=DEEP_RESEARCH_ROOT_INSTRUCTION,
        enabled_tools=[],
        plugins=[],
        config=cfg,
    )


_KNOWLEDGE_RAG_ALLOWED_PARAMS = frozenset(
    {
        "knowledge_base_ids",
        "knowledge_filters",
        "strict_grounding",
        "enable_agui_frontend_tools",
    }
)


def _build_knowledge_rag_preset(params: dict[str, Any]) -> AgentPresetBlueprint:
    unknown = sorted(set(params.keys()) - _KNOWLEDGE_RAG_ALLOWED_PARAMS)
    if unknown:
        raise DomainError(
            f"Unknown preset_params for 'knowledge_rag': {', '.join(unknown)}"
        )

    raw_kb_ids = params.get("knowledge_base_ids", ["*"])
    if not isinstance(raw_kb_ids, list) or not all(isinstance(k, str) for k in raw_kb_ids):
        raise DomainError("preset_params.knowledge_base_ids must be a non-empty list of strings")

    raw_filters = params.get("knowledge_filters")
    if raw_filters is not None and not isinstance(raw_filters, dict):
        raise DomainError("preset_params.knowledge_filters must be a JSON object")

    strict_grounding = params.get("strict_grounding", True)
    if not isinstance(strict_grounding, bool):
        raise DomainError("preset_params.strict_grounding must be a boolean")

    enable_agui_frontend_tools = params.get("enable_agui_frontend_tools", False)
    if not isinstance(enable_agui_frontend_tools, bool):
        raise DomainError("preset_params.enable_agui_frontend_tools must be a boolean")

    cfg = build_knowledge_rag_agent_config(
        knowledge_base_ids=raw_kb_ids,
        knowledge_filters=raw_filters,
        enable_agui_frontend_tools=enable_agui_frontend_tools,
    )
    return AgentPresetBlueprint(
        template_type="llm_assistant",
        description="Grounded Knowledge Base RAG assistant backed by hybrid retrieval and inline citations.",
        system_instruction=(
            KNOWLEDGE_RAG_STRICT_INSTRUCTION
            if strict_grounding
            else KNOWLEDGE_RAG_INSTRUCTION
        ),
        enabled_tools=[],
        plugins=[],
        config=cfg,
    )


_VOICE_ASSISTANT_ALLOWED_PARAMS = frozenset(
    {
        "mode",
        "voice_name",
        "stt",
        "tts",
        "knowledge_base_ids",
        "idle_timeout_seconds",
        "max_session_duration_seconds",
        "enable_agui_frontend_tools",
    }
)


def _build_voice_assistant_preset(params: dict[str, Any]) -> AgentPresetBlueprint:
    unknown = sorted(set(params.keys()) - _VOICE_ASSISTANT_ALLOWED_PARAMS)
    if unknown:
        raise DomainError(
            f"Unknown preset_params for 'voice_assistant': {', '.join(unknown)}"
        )

    raw_mode = params.get("mode", "speech_to_speech")
    if not isinstance(raw_mode, str):
        raise DomainError("preset_params.mode must be a string")

    raw_voice = params.get("voice_name")
    if raw_voice is not None and not isinstance(raw_voice, str):
        raise DomainError("preset_params.voice_name must be a string")

    raw_stt = params.get("stt")
    if raw_stt is not None and not isinstance(raw_stt, dict):
        raise DomainError("preset_params.stt must be a JSON object")

    raw_tts = params.get("tts")
    if raw_tts is not None and not isinstance(raw_tts, dict):
        raise DomainError("preset_params.tts must be a JSON object")

    raw_kb_ids = params.get("knowledge_base_ids")
    if raw_kb_ids is not None and (
        not isinstance(raw_kb_ids, list) or not all(isinstance(k, str) for k in raw_kb_ids)
    ):
        raise DomainError("preset_params.knowledge_base_ids must be a list of strings")

    enable_agui_frontend_tools = params.get("enable_agui_frontend_tools", False)
    if not isinstance(enable_agui_frontend_tools, bool):
        raise DomainError("preset_params.enable_agui_frontend_tools must be a boolean")

    cfg = build_voice_assistant_agent_config(
        mode=raw_mode,
        voice_name=raw_voice,
        stt=raw_stt,
        tts=raw_tts,
        knowledge_base_ids=raw_kb_ids,
        idle_timeout_seconds=params.get("idle_timeout_seconds"),
        max_session_duration_seconds=params.get("max_session_duration_seconds"),
        enable_agui_frontend_tools=enable_agui_frontend_tools,
    )
    return AgentPresetBlueprint(
        template_type="llm_assistant",
        description="Real-time voice assistant supporting Native Speech-to-Speech and CascadeLive modes.",
        system_instruction=VOICE_ASSISTANT_INSTRUCTION,
        enabled_tools=[],
        plugins=[],
        config=cfg,
    )


_AMBIENT_APPROVAL_ALLOWED_PARAMS = frozenset(
    {
        "threshold_field",
        "review_threshold",
        "review_instruction",
        "approval_message",
        "auto_approve_message",
        "enable_agui_frontend_tools",
    }
)


def _build_ambient_approval_preset(params: dict[str, Any]) -> AgentPresetBlueprint:
    unknown = sorted(set(params.keys()) - _AMBIENT_APPROVAL_ALLOWED_PARAMS)
    if unknown:
        raise DomainError(
            f"Unknown preset_params for 'ambient_approval_workflow': {', '.join(unknown)}"
        )

    threshold_field = params.get("threshold_field", "amount")
    if not isinstance(threshold_field, str):
        raise DomainError("preset_params.threshold_field must be a string")

    review_threshold = params.get("review_threshold", 100.0)
    if isinstance(review_threshold, bool) or not isinstance(review_threshold, (int, float)):
        raise DomainError("preset_params.review_threshold must be a number")

    enable_agui_frontend_tools = params.get("enable_agui_frontend_tools", False)
    if not isinstance(enable_agui_frontend_tools, bool):
        raise DomainError("preset_params.enable_agui_frontend_tools must be a boolean")

    cfg = build_ambient_approval_workflow_config(
        threshold_field=threshold_field,
        review_threshold=float(review_threshold),
        review_instruction=params.get("review_instruction"),
        approval_message=str(
            params.get("approval_message")
            or "High-value event requires human approval. Approve or reject."
        ),
        auto_approve_message=str(
            params.get("auto_approve_message")
            or "Auto-approved below review threshold."
        ),
        enable_agui_frontend_tools=enable_agui_frontend_tools,
    )
    return AgentPresetBlueprint(
        template_type="graph_workflow",
        description=(
            "Event-driven threshold-routing approval workflow: auto-approves below threshold "
            "(zero LLM cost), runs LLM risk analysis and pauses for HITL approval above threshold."
        ),
        system_instruction=AMBIENT_APPROVAL_REVIEW_INSTRUCTION,
        enabled_tools=[],
        plugins=[],
        config=cfg,
    )


AGENT_PRESET_REGISTRY: dict[str, AgentPresetDefinition] = {
    "deep_research": AgentPresetDefinition(
        id="deep_research",
        name="Deep Research (Plan + Iterative Critique)",
        category="research",
        description=(
            "Two-phase HITL deep research agent: drafts and refines a plan with user approval, "
            "runs iterative search + structured critique loops, and composes a cited Markdown report."
        ),
        template_type="llm_assistant",
        parameters_schema={
            "type": "object",
            "properties": {
                "worker_model_provider": {"type": "string"},
                "worker_model_name": {"type": "string"},
                "critic_model_provider": {"type": "string"},
                "critic_model_name": {"type": "string"},
                "search_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["google_search"],
                },
                "knowledge_base_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                },
                "max_search_iterations": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 3,
                },
            },
            "additionalProperties": False,
        },
        builder=_build_deep_research_preset,
    ),
    "knowledge_rag": AgentPresetDefinition(
        id="knowledge_rag",
        name="Knowledge Base RAG Assistant",
        category="rag",
        description=(
            "Cloud-agnostic grounded Q&A assistant backed by the app's hybrid Knowledge Bases "
            "(FTS + pg_trgm + pgvector), optional metadata filters, and inline citations."
        ),
        template_type="llm_assistant",
        parameters_schema={
            "type": "object",
            "properties": {
                "knowledge_base_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["*"],
                },
                "knowledge_filters": {"type": "object"},
                "strict_grounding": {"type": "boolean", "default": True},
                "enable_agui_frontend_tools": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        builder=_build_knowledge_rag_preset,
    ),
    "voice_assistant": AgentPresetDefinition(
        id="voice_assistant",
        name="Real-Time Voice Assistant",
        category="voice",
        description=(
            "Low-latency bidirectional voice assistant supporting Native Speech-to-Speech "
            "(Gemini Live / OpenAI Realtime / Qwen Omni) and CascadeLive (STT -> LLM -> TTS)."
        ),
        template_type="llm_assistant",
        parameters_schema={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["speech_to_speech", "cascade"],
                    "default": "speech_to_speech",
                },
                "voice_name": {"type": "string"},
                "stt": {"type": "object"},
                "tts": {"type": "object"},
                "knowledge_base_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "idle_timeout_seconds": {"type": "number", "exclusiveMinimum": 0},
                "max_session_duration_seconds": {"type": "number", "exclusiveMinimum": 0},
                "enable_agui_frontend_tools": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        builder=_build_voice_assistant_preset,
    ),
    "ambient_approval_workflow": AgentPresetDefinition(
        id="ambient_approval_workflow",
        name="Ambient Threshold Approval Workflow",
        category="ambient",
        description=(
            "Declarative ADK 2.0 graph workflow for inbound events: deterministic numeric "
            "routing auto-approves low-value events and pauses high-value events after LLM risk review."
        ),
        template_type="graph_workflow",
        parameters_schema={
            "type": "object",
            "properties": {
                "threshold_field": {"type": "string", "default": "amount"},
                "review_threshold": {"type": "number", "default": 100.0},
                "review_instruction": {"type": "string"},
                "approval_message": {"type": "string"},
                "auto_approve_message": {"type": "string"},
                "enable_agui_frontend_tools": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        builder=_build_ambient_approval_preset,
    ),
}


def list_agent_presets() -> list[dict[str, Any]]:
    """Return JSON-serializable catalog entries for all registered agent presets."""
    return [
        {
            "id": preset.id,
            "name": preset.name,
            "category": preset.category,
            "description": preset.description,
            "template_type": preset.template_type,
            "parameters_schema": preset.parameters_schema,
        }
        for preset in AGENT_PRESET_REGISTRY.values()
    ]


def resolve_agent_preset(
    preset_id: str,
    params: Optional[dict[str, Any]] = None,
) -> AgentPresetBlueprint:
    """Resolve and expand a registered agent preset into default `AgentModel` fields."""
    key = (preset_id or "").strip().lower()
    preset = AGENT_PRESET_REGISTRY.get(key)
    if preset is None:
        available = ", ".join(sorted(AGENT_PRESET_REGISTRY))
        raise DomainError(
            f"Unknown agent preset '{preset_id}'. Available presets: {available}"
        )
    if params is not None and not isinstance(params, dict):
        raise DomainError("preset_params must be a JSON object")
    return preset.builder(dict(params or {}))


__all__ = [
    "AGENT_PRESET_REGISTRY",
    "AMBIENT_APPROVAL_REVIEW_INSTRUCTION",
    "AgentPresetBlueprint",
    "AgentPresetDefinition",
    "DEEP_RESEARCH_ROOT_INSTRUCTION",
    "KNOWLEDGE_RAG_INSTRUCTION",
    "KNOWLEDGE_RAG_STRICT_INSTRUCTION",
    "VOICE_ASSISTANT_INSTRUCTION",
    "build_ambient_approval_workflow_config",
    "build_deep_research_agent_config",
    "build_knowledge_rag_agent_config",
    "build_voice_assistant_agent_config",
    "list_agent_presets",
    "resolve_agent_preset",
]
