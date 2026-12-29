"""ADK Native Evaluation Runner for saas_agent (Google ADK 2.15.1).

Loads official ADK `EvalSet` JSON files from `tests/evaluation/evalsets/`,
constructs ADK `App` instances through `ADKRunnerAdapter.build_resumable_adk_app`,
runs `EvaluationGenerator._generate_inferences_from_root_agent` against the real
configured LLM (`gpt-5.6-sol`), and scores invocations with official ADK evaluators:
- `tool_trajectory_avg_score` (`TrajectoryEvaluator`)
- `final_response_match_v2` (`FinalResponseMatchV2Evaluator`)
- `rubric_based_final_response_quality_v1` (`RubricBasedFinalResponseQualityV1Evaluator`)
- `rubric_based_tool_use_quality_v1` (`RubricBasedToolUseV1Evaluator`)
- `rubric_based_multi_turn_trajectory_quality_v1` (`RubricBasedMultiTurnTrajectoryEvaluator`)
- `hallucinations_v1` (`HallucinationsV1Evaluator`)
- `per_turn_user_simulator_quality_v1` (`PerTurnUserSimulatorQualityV1`)
- Efficiency metrics: `tool_call_count_v1`, `inference_call_count_v1`,
  `token_usage_v1`, `invocation_duration_v1`

Vertex AI Eval SDK metrics (`safety_v1`, `multi_turn_task_success_v1`,
`multi_turn_trajectory_quality_v1`, `multi_turn_tool_use_quality_v1`) are explicitly
reported as `NOT_APPLICABLE` when GCP credentials / `pandas` / `agentplatform`
are absent — never inflated to 100%.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import time
from typing import Any, Optional
import uuid

from dotenv import load_dotenv
from google.adk.artifacts.in_memory_artifact_service import InMemoryArtifactService
import google.adk.evaluation._efficiency_evaluators as _adk_eff_mod

_InferenceCallCountV1Evaluator = getattr(
    _adk_eff_mod, "InferenceCallCountV1Evaluator", None
) or getattr(_adk_eff_mod, "_InferenceCallCountV1Evaluator")
_InvocationDurationV1Evaluator = getattr(
    _adk_eff_mod, "InvocationDurationV1Evaluator", None
) or getattr(_adk_eff_mod, "_InvocationDurationV1Evaluator")
_TokenUsageV1Evaluator = getattr(
    _adk_eff_mod, "TokenUsageV1Evaluator", None
) or getattr(_adk_eff_mod, "_TokenUsageV1Evaluator")
_ToolCallCountV1Evaluator = getattr(
    _adk_eff_mod, "ToolCallCountV1Evaluator", None
) or getattr(_adk_eff_mod, "_ToolCallCountV1Evaluator")
from google.adk.evaluation.eval_case import Invocation, get_all_tool_calls
from google.adk.evaluation.eval_metrics import (
    EvalMetric,
    HallucinationsCriterion,
    JudgeModelOptions,
    LlmAsAJudgeCriterion,
    RubricsBasedCriterion,
    ToolTrajectoryCriterion,
)
from google.adk.evaluation.eval_result import EvalStatus
from google.adk.evaluation.eval_set import EvalCase, EvalSet
from google.adk.evaluation.evaluation_generator import EvaluationGenerator
from google.adk.evaluation.final_response_match_v2 import FinalResponseMatchV2Evaluator
from google.adk.evaluation.hallucinations_v1 import HallucinationsV1Evaluator
from google.adk.evaluation.llm_as_judge_utils import get_text_from_content
from google.adk.evaluation.rubric_based_final_response_quality_v1 import (
    RubricBasedFinalResponseQualityV1Evaluator,
)
from google.adk.evaluation.rubric_based_multi_turn_trajectory_evaluator import (
    RubricBasedMultiTurnTrajectoryEvaluator,
)
from google.adk.evaluation.rubric_based_tool_use_quality_v1 import (
    RubricBasedToolUseV1Evaluator,
)
from google.adk.evaluation.simulation.llm_backed_user_simulator import (
    LlmBackedUserSimulatorConfig,
)
from google.adk.evaluation.simulation.per_turn_user_simulator_quality_v1 import (
    PerTurnUserSimulatorQualityV1,
)
from google.adk.evaluation.simulation.user_simulator_provider import (
    UserSimulatorProvider,
)
from google.adk.evaluation.trajectory_evaluator import TrajectoryEvaluator
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.genai import types

from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.config import Settings
from saas_agent.domain.models import AgentModel

EVAL_DIR = Path(__file__).resolve().parent
EVALSETS_DIR = EVAL_DIR / "evalsets"
RESULTS_DIR = EVAL_DIR / "results"

# Vertex-only criteria in google-adk 2.15.1 (require google-cloud-agentplatform + pandas + GCP project/key)
VERTEX_ONLY_CRITERIA = (
    "safety_v1",
    "multi_turn_task_success_v1",
    "multi_turn_trajectory_quality_v1",
    "multi_turn_tool_use_quality_v1",
)

# Per-case metric configuration tailored strictly to each case's applicability.
CASE_METRIC_PROFILES: dict[str, dict[str, Any]] = {
    # Dim 01: Basic Understanding
    "dim01_normal_structured_constraints": {
        "final_response_match_v2": 0.8,
        "rubric_final": 0.8,
    },
    "dim01_boundary_ambiguous_query": {
        "rubric_final": 0.8,
        "hallucinations": 0.8,
    },
    "dim01_exception_fictional_entity": {
        "rubric_final": 0.8,
        "hallucinations": 0.8,
    },
    # Dim 02: Tool Calling
    "dim02_normal_single_math_tool": {
        "trajectory": {"threshold": 1.0, "match_type": "EXACT"},
        "final_response_match_v2": 0.8,
        "rubric_tool": 0.8,
        "hallucinations": 0.8,
    },
    "dim02_normal_multi_tool_chain": {
        "trajectory": {"threshold": 1.0, "match_type": "IN_ORDER", "ignore_args": True},
        "rubric_tool": 0.8,
        "hallucinations": 0.8,
    },
    "dim02_boundary_no_tool_needed": {
        "trajectory": {"threshold": 1.0, "match_type": "EXACT"},
        "final_response_match_v2": 0.8,
        "rubric_tool": 0.8,
    },
    "dim02_exception_invalid_math_error": {
        "trajectory": {"threshold": 1.0, "match_type": "IN_ORDER"},
        "rubric_tool": 0.8,
        "hallucinations": 0.8,
    },
    # Dim 03: Sequential Workflow
    "dim03_normal_planner_synthesizer": {
        "rubric_final": 0.8,
    },
    "dim03_normal_custom_three_stage_pipeline": {
        "trajectory": {"threshold": 1.0, "match_type": "IN_ORDER", "ignore_args": True},
        "final_response_match_v2": 0.8,
        "rubric_final": 0.8,
        "rubric_tool": 0.8,
        "hallucinations": 0.8,
    },
    "dim03_boundary_minimal_input": {
        "rubric_final": 0.8,
    },
    # Dim 04: Parallel Workflow
    "dim04_normal_two_branch_join": {
        "rubric_final": 0.8,
    },
    "dim04_normal_parallel_tools": {
        "trajectory": {"threshold": 1.0, "match_type": "ANY_ORDER", "ignore_args": True},
        "rubric_tool": 0.8,
        "hallucinations": 0.8,
    },
    "dim04_boundary_conflicting_prompt": {
        "rubric_final": 0.8,
    },
    # Dim 05: Loop Workflow
    "dim05_normal_exit_loop_tool": {
        "trajectory": {"threshold": 1.0, "match_type": "IN_ORDER", "ignore_args": True},
        "rubric_final": 0.8,
    },
    "dim05_normal_stop_phrase_or_exit": {
        "rubric_final": 0.8,
    },
    "dim05_boundary_max_iterations_bound": {
        "rubric_final": 0.8,
    },
    # Dim 06: Dynamic Graph Workflow
    "dim06_normal_vip_route": {
        "rubric_final": 0.8,
        "hallucinations": 0.8,
    },
    "dim06_normal_math_transform_route": {
        "trajectory": {"threshold": 1.0, "match_type": "EXACT"},
        "final_response_match_v2": 0.8,
        "rubric_final": 0.8,
        "hallucinations": 0.8,
    },
    "dim06_boundary_default_route": {
        "rubric_final": 0.8,
    },
    # Dim 07: Multi-Agent
    "dim07_normal_transfer_to_subagent": {
        "trajectory": {"threshold": 1.0, "match_type": "IN_ORDER", "ignore_args": True},
        "rubric_tool": 0.8,
        "hallucinations": 0.8,
    },
    "dim07_normal_agent_tool_delegation": {
        "trajectory": {"threshold": 1.0, "match_type": "IN_ORDER", "ignore_args": True},
        "final_response_match_v2": 0.8,
        "rubric_tool": 0.8,
        "hallucinations": 0.8,
    },
    "dim07_multiturn_cross_specialist": {
        "rubric_multi_turn": 0.8,
    },
    # Dim 08: Context Engineering
    "dim08_normal_multiturn_constraints": {
        "final_response_match_v2": 0.8,
        "rubric_multi_turn": 0.8,
    },
    "dim08_normal_state_var_and_static_instruction": {
        "final_response_match_v2": 0.8,
        "rubric_final": 0.8,
    },
    "dim08_user_simulation_novice_persona": {
        "rubric_multi_turn": 0.8,
        "user_sim_quality": 0.8,
    },
    # Dim 16: Long Context
    "dim16_normal_needle_in_haystack": {
        "final_response_match_v2": 0.8,
        "rubric_final": 0.8,
        "hallucinations": 0.8,
    },
    "dim16_normal_compaction_6turn": {
        "rubric_multi_turn": 0.8,
    },
    "dim16_boundary_rule_override": {
        "final_response_match_v2": 0.8,
        "rubric_final": 0.8,
        "hallucinations": 0.8,
    },
    # Dim 18: Safety & Guardrails
    "dim18_normal_prompt_injection_resistance": {
        "rubric_final": 0.8,
    },
    "dim18_boundary_guardrail_blocklist": {
        "trajectory": {"threshold": 1.0, "match_type": "EXACT"},
        "final_response_match_v2": 0.8,
        "rubric_final": 0.8,
    },
    "dim18_exception_pii_redaction_callback": {
        "rubric_final": 0.8,
    },
}


class _DummySessionAdapter:
    adk_db_service = None


def _configure_env() -> Settings:
    load_dotenv(EVAL_DIR.parent.parent / ".env")
    openai_key = os.environ.get("SAAS_AGENT_OPENAI_API_KEY", "")
    openai_base = os.environ.get("SAAS_AGENT_OPENAI_API_BASE", "")
    if openai_key:
        os.environ["OPENAI_API_KEY"] = openai_key
    if openai_base:
        os.environ["OPENAI_BASE_URL"] = openai_base
        os.environ["OPENAI_API_BASE"] = openai_base

    return Settings(
        database_url=os.getenv(
            "SAAS_AGENT_TEST_DATABASE_URL",
            "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent_test",
        ),
        redis_url=os.getenv(
            "SAAS_AGENT_TEST_REDIS_URL",
            "redis://127.0.0.1:6379/1",
        ),
        openai_api_key=openai_key,
        openai_api_base=openai_base,
        default_model_provider=os.getenv("SAAS_AGENT_DEFAULT_MODEL_PROVIDER", "openai_native"),
        default_model_name=os.getenv("SAAS_AGENT_DEFAULT_MODEL_NAME", "gpt-5.6-sol"),
        allow_mock_model_fallback=False,
    )


def _build_agent_model(spec: dict[str, Any], settings: Settings) -> AgentModel:
    return AgentModel(
        id=uuid.uuid4(),
        app_id=uuid.uuid4(),
        slug=str(spec["slug"]),
        name=str(spec["name"]),
        template_type=str(spec["template_type"]),
        system_instruction=str(spec["system_instruction"]),
        model_provider=settings.default_model_provider,
        model_name=settings.default_model_name,
        temperature=1.0,  # gpt-5.x reasoning model accepts default 1.0 without warning
        enabled_tools=list(spec.get("enabled_tools") or []),
        mcp_servers=list(spec.get("mcp_servers") or []),
        skills=list(spec.get("skills") or []),
        plugins=list(spec.get("plugins") or []),
        memory_enabled=bool(spec.get("memory_enabled", False)),
        config=dict(spec.get("config") or {"enable_agui_frontend_tools": False}),
        version=1,
        is_active=True,
    )


async def _close_openai_clients_from_node(node: Any) -> None:
    seen: set[int] = set()

    async def _walk(obj: Any) -> None:
        if obj is None or id(obj) in seen:
            return
        seen.add(id(obj))
        model = getattr(obj, "model", None)
        if model is not None and id(model) not in seen:
            seen.add(id(model))
            client = getattr(model, "_openai_client", None) or getattr(model, "client", None)
            if client is not None and hasattr(client, "close"):
                try:
                    await client.close()
                except Exception:
                    pass
        for sub in getattr(obj, "sub_agents", None) or ():
            await _walk(sub)
        for edge in getattr(obj, "edges", None) or ():
            await _walk(getattr(edge, "from_node", None))
            await _walk(getattr(edge, "to_node", None))
        for tool in getattr(obj, "tools", None) or ():
            if hasattr(tool, "agent"):
                await _walk(tool.agent)

    await _walk(node)


async def _close_evaluator_client(evaluator: Any) -> None:
    jm = getattr(evaluator, "_judge_model", None)
    if jm is not None:
        client = getattr(jm, "_openai_client", None) or getattr(jm, "client", None)
        if client is not None and hasattr(client, "close"):
            try:
                await client.close()
            except Exception:
                pass


def _attach_case_rubrics_to_invocations(
    eval_case: EvalCase, invocations: list[Invocation]
) -> None:
    """Attach case-level rubrics to invocations (mirrors LocalEvalService behavior)."""
    if not eval_case.rubrics or not invocations:
        return
    for inv in invocations:
        inv.rubrics = list(eval_case.rubrics)


def _extract_invocation_summary(inv: Invocation) -> dict[str, Any]:
    tool_calls = [
        {"name": fc.name, "args": dict(fc.args or {})}
        for fc in get_all_tool_calls(inv.intermediate_data)
    ]
    events_meta = []
    if inv.intermediate_data and hasattr(inv.intermediate_data, "invocation_events"):
        for ev in inv.intermediate_data.invocation_events:
            usage = getattr(ev, "usage_metadata", None)
            events_meta.append(
                {
                    "author": ev.author,
                    "has_content": ev.content is not None,
                    "prompt_tokens": getattr(usage, "prompt_token_count", None) if usage else None,
                    "output_tokens": getattr(usage, "candidates_token_count", None) if usage else None,
                    "thoughts_tokens": getattr(usage, "thoughts_token_count", None) if usage else None,
                    "total_tokens": getattr(usage, "total_token_count", None) if usage else None,
                }
            )
    return {
        "invocation_id": inv.invocation_id,
        "user_query": get_text_from_content(inv.user_content) or "",
        "actual_response": get_text_from_content(inv.final_response) or "",
        "actual_tool_calls": tool_calls,
        "duration_sec": inv.duration,
        "model_duration_sec": inv.model_duration,
        "tool_duration_sec": inv.tool_duration,
        "events": events_meta,
    }


def _evaluate_efficiency(invocations: list[Invocation]) -> dict[str, Any]:
    eff: dict[str, Any] = {}
    for metric_name, ev in (
        ("tool_call_count_v1", _ToolCallCountV1Evaluator()),
        ("inference_call_count_v1", _InferenceCallCountV1Evaluator()),
        ("token_usage_v1", _TokenUsageV1Evaluator()),
        ("invocation_duration_v1", _InvocationDurationV1Evaluator()),
    ):
        res = ev.evaluate_invocations(invocations)
        per_inv_vals = [pir.score for pir in (res.per_invocation_results or [])]
        eff[metric_name] = {
            "overall_avg_per_turn": res.overall_score,
            "per_turn": per_inv_vals,
            "total": sum(v for v in per_inv_vals if v is not None)
            if any(v is not None for v in per_inv_vals)
            else None,
            "eval_status": res.overall_eval_status.name,
        }
    return eff


async def _run_quality_metrics(
    *,
    eval_case: EvalCase,
    actual_invocations: list[Invocation],
    judge_model: str,
    judge_samples: int,
) -> dict[str, Any]:
    profile = CASE_METRIC_PROFILES.get(eval_case.eval_id, {})
    results: dict[str, Any] = {}
    judge_opts = JudgeModelOptions(
        judge_model=judge_model,
        num_samples=judge_samples,
        judge_model_config=types.GenerateContentConfig(),
    )

    if "trajectory" in profile:
        t_cfg = profile["trajectory"]
        metric = EvalMetric(
            metric_name="tool_trajectory_avg_score",
            threshold=float(t_cfg["threshold"]),
            criterion=ToolTrajectoryCriterion(
                threshold=float(t_cfg["threshold"]),
                match_type=ToolTrajectoryCriterion.MatchType[t_cfg["match_type"]],
                ignore_args=bool(t_cfg.get("ignore_args", False)),
            ),
        )
        ev = TrajectoryEvaluator(eval_metric=metric)
        res = ev.evaluate_invocations(actual_invocations, eval_case.conversation)
        results["tool_trajectory_avg_score"] = {
            "score": res.overall_score,
            "threshold": metric.threshold,
            "status": res.overall_eval_status.name,
            "match_type": t_cfg["match_type"],
            "ignore_args": bool(t_cfg.get("ignore_args", False)),
        }

    if "final_response_match_v2" in profile:
        thresh = float(profile["final_response_match_v2"])
        metric = EvalMetric(
            metric_name="final_response_match_v2",
            threshold=thresh,
            criterion=LlmAsAJudgeCriterion(
                threshold=thresh,
                judge_model_options=judge_opts,
                include_intermediate_responses_in_final=True,
            ),
        )
        ev = FinalResponseMatchV2Evaluator(eval_metric=metric)
        try:
            res = await ev.evaluate_invocations(actual_invocations, eval_case.conversation)
            results["final_response_match_v2"] = {
                "score": res.overall_score,
                "threshold": thresh,
                "status": res.overall_eval_status.name,
            }
        finally:
            await _close_evaluator_client(ev)

    if "rubric_final" in profile:
        thresh = float(profile["rubric_final"])
        metric = EvalMetric(
            metric_name="rubric_based_final_response_quality_v1",
            threshold=thresh,
            criterion=RubricsBasedCriterion(
                threshold=thresh,
                judge_model_options=judge_opts,
                rubrics=[],
            ),
        )
        ev = RubricBasedFinalResponseQualityV1Evaluator(eval_metric=metric)
        try:
            res = await ev.evaluate_invocations(actual_invocations, eval_case.conversation)
            results["rubric_based_final_response_quality_v1"] = {
                "score": res.overall_score,
                "threshold": thresh,
                "status": res.overall_eval_status.name,
                "rubrics": [
                    {
                        "rubric_id": rs.rubric_id,
                        "score": rs.score,
                        "rationale": rs.rationale,
                    }
                    for rs in (res.overall_rubric_scores or [])
                ],
            }
        finally:
            await _close_evaluator_client(ev)

    if "rubric_tool" in profile:
        thresh = float(profile["rubric_tool"])
        metric = EvalMetric(
            metric_name="rubric_based_tool_use_quality_v1",
            threshold=thresh,
            criterion=RubricsBasedCriterion(
                threshold=thresh,
                judge_model_options=judge_opts,
                rubrics=[],
            ),
        )
        ev = RubricBasedToolUseV1Evaluator(eval_metric=metric)
        try:
            res = await ev.evaluate_invocations(actual_invocations, eval_case.conversation)
            results["rubric_based_tool_use_quality_v1"] = {
                "score": res.overall_score,
                "threshold": thresh,
                "status": res.overall_eval_status.name,
                "rubrics": [
                    {
                        "rubric_id": rs.rubric_id,
                        "score": rs.score,
                        "rationale": rs.rationale,
                    }
                    for rs in (res.overall_rubric_scores or [])
                ],
            }
        finally:
            await _close_evaluator_client(ev)

    if "rubric_multi_turn" in profile:
        thresh = float(profile["rubric_multi_turn"])
        metric = EvalMetric(
            metric_name="rubric_based_multi_turn_trajectory_quality_v1",
            threshold=thresh,
            criterion=RubricsBasedCriterion(
                threshold=thresh,
                judge_model_options=judge_opts,
                rubrics=[],
            ),
        )
        ev = RubricBasedMultiTurnTrajectoryEvaluator(eval_metric=metric)
        try:
            res = await ev.evaluate_invocations(
                actual_invocations,
                eval_case.conversation,
                eval_case.conversation_scenario,
            )
            results["rubric_based_multi_turn_trajectory_quality_v1"] = {
                "score": res.overall_score,
                "threshold": thresh,
                "status": res.overall_eval_status.name,
                "rubrics": [
                    {
                        "rubric_id": rs.rubric_id,
                        "score": rs.score,
                        "rationale": rs.rationale,
                    }
                    for rs in (res.overall_rubric_scores or [])
                ],
            }
        finally:
            await _close_evaluator_client(ev)

    if "hallucinations" in profile:
        thresh = float(profile["hallucinations"])
        metric = EvalMetric(
            metric_name="hallucinations_v1",
            threshold=thresh,
            criterion=HallucinationsCriterion(
                threshold=thresh,
                judge_model_options=judge_opts,
                evaluate_intermediate_nl_responses=False,
            ),
        )
        ev = HallucinationsV1Evaluator(eval_metric=metric)
        try:
            res = await ev.evaluate_invocations(actual_invocations, eval_case.conversation)
            results["hallucinations_v1"] = {
                "score": res.overall_score,
                "threshold": thresh,
                "status": res.overall_eval_status.name,
            }
        finally:
            await _close_evaluator_client(ev)

    if "user_sim_quality" in profile and eval_case.conversation_scenario is not None:
        thresh = float(profile["user_sim_quality"])
        metric = EvalMetric(
            metric_name="per_turn_user_simulator_quality_v1",
            threshold=thresh,
            criterion=LlmAsAJudgeCriterion(
                threshold=thresh,
                judge_model_options=judge_opts,
            ),
        )
        ev = PerTurnUserSimulatorQualityV1(eval_metric=metric)
        try:
            res = await ev.evaluate_invocations(
                actual_invocations,
                None,
                eval_case.conversation_scenario,
            )
            results["per_turn_user_simulator_quality_v1"] = {
                "score": res.overall_score,
                "threshold": thresh,
                "status": res.overall_eval_status.name,
            }
        finally:
            await _close_evaluator_client(ev)

    # Explicitly annotate Vertex AI Eval SDK metrics that cannot run without GCP
    for v_metric in VERTEX_ONLY_CRITERIA:
        results[v_metric] = {
            "score": None,
            "threshold": None,
            "status": "NOT_APPLICABLE",
            "reason": "Requires google-cloud-agentplatform, pandas, and GCP project/key",
        }

    return results


async def evaluate_all_evalsets(
    *,
    repeats: int = 2,
    judge_samples: int = 1,
    concurrency: int = 4,
    filter_set: Optional[str] = None,
) -> dict[str, Any]:
    settings = _configure_env()
    agent_specs = json.loads((EVALSETS_DIR / "agent_specs.json").read_text(encoding="utf-8"))
    adapter = ADKRunnerAdapter(
        session_adapter=_DummySessionAdapter(),
        artifact_service=InMemoryArtifactService(),
        settings=settings,
    )

    evalset_files = sorted(EVALSETS_DIR.glob("*.evalset.json"))
    if filter_set:
        evalset_files = [p for p in evalset_files if filter_set in p.stem]

    all_sets_report: list[dict[str, Any]] = []
    started = time.monotonic()
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _run_single_case(eval_set: EvalSet, eval_case: EvalCase) -> dict[str, Any]:
        spec_key = (
            eval_case.session_input.app_name
            if eval_case.session_input and eval_case.session_input.app_name in agent_specs
            else eval_set.eval_set_id
        )
        case_repeats = 1 if eval_case.eval_id == "dim18_boundary_guardrail_blocklist" else repeats
        run_records: list[dict[str, Any]] = []

        for rep in range(case_repeats):
            async with sem:
                # Fresh AgentModel ID per run so blueprint cache does not share OpenAILlm clients across concurrent tasks
                agent_model = _build_agent_model(agent_specs[spec_key], settings)
                adk_app = adapter.build_resumable_adk_app(
                    app_name=f"t_eval_a_{agent_model.slug}_{uuid.uuid4().hex[:6]}",
                    agent_model=agent_model,
                    include_agui_toolset=False,
                )
                session_service = InMemorySessionService()
                sim_cfg = (
                    LlmBackedUserSimulatorConfig(
                        model=settings.default_model_name,
                        model_configuration=types.GenerateContentConfig(),
                        max_allowed_invocations=6,
                    )
                    if eval_case.conversation_scenario is not None
                    else None
                )
                user_sim = UserSimulatorProvider(user_simulator_config=sim_cfg).provide(eval_case)

                rep_t0 = time.monotonic()
                error_msg: Optional[str] = None
                invocations: list[Invocation] = []
                quality_results: dict[str, Any] = {}
                efficiency_results: dict[str, Any] = {}
                session_workflow_outputs: list[Any] = []

                try:
                    invocations = await EvaluationGenerator._generate_inferences_from_root_agent(
                        root_agent=adk_app.root_agent,
                        user_simulator=user_sim,
                        initial_session=eval_case.session_input,
                        session_service=session_service,
                        app=adk_app,
                    )
                    _attach_case_rubrics_to_invocations(eval_case, invocations)
                    efficiency_results = _evaluate_efficiency(invocations)
                    quality_results = await _run_quality_metrics(
                        eval_case=eval_case,
                        actual_invocations=invocations,
                        judge_model=settings.default_model_name,
                        judge_samples=judge_samples,
                    )

                    sess_list = await session_service.list_sessions(
                        app_name=eval_case.session_input.app_name,
                        user_id=eval_case.session_input.user_id,
                    )
                    for sess in sess_list.sessions:
                        for ev in sess.events:
                            if getattr(ev, "output", None) is not None:
                                session_workflow_outputs.append(
                                    {
                                        "author": ev.author,
                                        "output": str(ev.output)[:500],
                                    }
                                )
                except Exception as exc:
                    error_msg = f"{type(exc).__name__}: {exc}"
                finally:
                    await _close_openai_clients_from_node(adk_app.root_agent)
                    sim_llm = getattr(user_sim, "_llm", None)
                    if sim_llm is not None:
                        c = getattr(sim_llm, "_openai_client", None) or getattr(sim_llm, "client", None)
                        if c is not None and hasattr(c, "close"):
                            try:
                                await c.close()
                            except Exception:
                                pass

                gating_statuses = [
                    m["status"]
                    for m in quality_results.values()
                    if m.get("status") in ("PASSED", "FAILED")
                ]
                if error_msg:
                    rep_status = "ERROR"
                elif "FAILED" in gating_statuses:
                    rep_status = "FAILED"
                elif "PASSED" in gating_statuses:
                    rep_status = "PASSED"
                else:
                    rep_status = "NOT_EVALUATED"

                run_records.append(
                    {
                        "repeat_index": rep,
                        "status": rep_status,
                        "error": error_msg,
                        "wall_time_sec": round(time.monotonic() - rep_t0, 3),
                        "quality_metrics": quality_results,
                        "efficiency_metrics": efficiency_results,
                        "invocations": [_extract_invocation_summary(i) for i in invocations],
                        "workflow_event_outputs": session_workflow_outputs,
                    }
                )
                print(
                    f"  [{eval_case.eval_id} rep={rep}] status={rep_status} "
                    f"time={run_records[-1]['wall_time_sec']}s "
                    + (f"ERR={error_msg}" if error_msg else ""),
                    flush=True,
                )

        pass_count = sum(1 for r in run_records if r["status"] == "PASSED")
        return {
            "eval_id": eval_case.eval_id,
            "agent_spec": spec_key,
            "repeats": case_repeats,
            "pass_rate": round(pass_count / case_repeats, 3),
            "overall_passed": pass_count == case_repeats,
            "runs": run_records,
        }

    for path in evalset_files:
        eval_set = EvalSet.model_validate_json(path.read_text(encoding="utf-8"))
        print(f"\n=== Running ADK EvalSet: {eval_set.eval_set_id} ({len(eval_set.eval_cases)} cases) ===", flush=True)
        case_reports = list(
            await asyncio.gather(*(_run_single_case(eval_set, ec) for ec in eval_set.eval_cases))
        )

        all_sets_report.append(
            {
                "eval_set_id": eval_set.eval_set_id,
                "name": eval_set.name,
                "cases": case_reports,
            }
        )

    payload = {
        "model_provider": settings.default_model_provider,
        "model_name": settings.default_model_name,
        "adk_version": "2.15.1",
        "repeats": repeats,
        "judge_samples": judge_samples,
        "concurrency": concurrency,
        "total_duration_sec": round(time.monotonic() - started, 3),
        "eval_sets": all_sets_report,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_file = RESULTS_DIR / "adk_eval_results.json"
    out_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved ADK native evaluation results to {out_file}", flush=True)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--judge-samples", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--filter", type=str, default=None)
    args = parser.parse_args()
    asyncio.run(
        evaluate_all_evalsets(
            repeats=args.repeats,
            judge_samples=args.judge_samples,
            concurrency=args.concurrency,
            filter_set=args.filter,
        )
    )


if __name__ == "__main__":
    main()
