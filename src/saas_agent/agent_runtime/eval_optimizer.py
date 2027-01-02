"""ADK Native Evaluation (`LocalEvalService` / Direct Evaluators) & Optimization (`GridSearchAgentOptimizer` / `SimplePromptOptimizer`)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from typing import Any, Optional
import uuid

from google.adk.agents.llm_agent import LlmAgent
from google.adk.apps import App
from google.adk.evaluation.eval_case import (
    ConversationScenario,
    EvalCase,
    IntermediateData,
    Invocation,
    SessionInput,
    get_all_tool_calls,
)
from google.adk.evaluation.eval_config import EvalConfig, LiveModelConfig, MultiRunConfig
from google.adk.evaluation.eval_metrics import EvalMetric, PrebuiltMetrics, Rubric
from google.adk.evaluation.eval_result import EvalStatus
from google.adk.evaluation.evaluation_generator import EvaluationGenerator
from google.adk.events.event import Event as ADKEvent
from google.adk.evaluation.in_memory_eval_sets_manager import InMemoryEvalSetsManager
from google.adk.evaluation.simulation.user_simulator_provider import UserSimulatorProvider
from google.adk.evaluation.trajectory_evaluator import TrajectoryEvaluator
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.adk.utils.context_utils import Aclosing
from google.genai import types
from pydantic import ValidationError

from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import format_adk_app_name, format_adk_user_id
from saas_agent.domain.exceptions import DomainError, UpstreamServiceError
from saas_agent.domain.models import AgentModel

logger = logging.getLogger(__name__)


def _sanitize_upstream_error_detail(exc: BaseException, *, max_len: int = 500) -> str:
    text = " ".join(str(exc).split()).strip()
    if not text:
        text = type(exc).__name__
    if len(text) > max_len:
        return f"{text[:max_len]}..."
    return text


def _translate_upstream_llm_error(exc: BaseException) -> Optional[UpstreamServiceError]:
    """Map upstream LLM SDK / HTTP exceptions to structured `UpstreamServiceError`."""
    if isinstance(exc, (DomainError, asyncio.CancelledError, GeneratorExit, KeyboardInterrupt)):
        return None

    import httpx
    import openai
    from google.genai import errors as genai_errors

    detail = _sanitize_upstream_error_detail(exc)

    if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException)):
        return UpstreamServiceError(
            f"Upstream model request timed out: {detail}",
            code="UPSTREAM_MODEL_TIMEOUT",
            status_code=504,
        )
    if isinstance(exc, openai.RateLimitError):
        return UpstreamServiceError(
            f"Upstream model rate limited: {detail}",
            code="UPSTREAM_MODEL_RATE_LIMITED",
            status_code=503,
        )
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return UpstreamServiceError(
            f"Upstream model authentication/permission error: {detail}",
            code="UPSTREAM_MODEL_AUTH_ERROR",
            status_code=502,
        )
    if isinstance(exc, openai.APIConnectionError):
        return UpstreamServiceError(
            f"Upstream model connection error: {detail}",
            code="UPSTREAM_MODEL_CONNECTION_ERROR",
            status_code=502,
        )
    if isinstance(exc, openai.APIStatusError):
        if "no available accounts" in detail.lower() or exc.status_code in (503, 529):
            return UpstreamServiceError(
                f"Upstream model unavailable: {detail}",
                code="UPSTREAM_MODEL_UNAVAILABLE",
                status_code=503,
            )
        if exc.status_code == 504:
            return UpstreamServiceError(
                f"Upstream model request timed out: {detail}",
                code="UPSTREAM_MODEL_TIMEOUT",
                status_code=504,
            )
        return UpstreamServiceError(
            f"Upstream model error: {detail}",
            code="UPSTREAM_MODEL_ERROR",
            status_code=502,
        )
    if isinstance(exc, openai.APIError):
        return UpstreamServiceError(
            f"Upstream model error: {detail}",
            code="UPSTREAM_MODEL_ERROR",
            status_code=502,
        )
    if isinstance(exc, genai_errors.APIError):
        raw_code = getattr(exc, "code", None)
        status_code = 503 if raw_code in (429, 503, 529) else 502
        return UpstreamServiceError(
            f"Upstream model error: {detail}",
            code="UPSTREAM_MODEL_ERROR",
            status_code=status_code,
        )
    if isinstance(exc, httpx.HTTPError):
        return UpstreamServiceError(
            f"Upstream model error: {detail}",
            code="UPSTREAM_MODEL_ERROR",
            status_code=502,
        )
    return None

_INFORMATIONAL_METRICS = frozenset(
    {
        PrebuiltMetrics.TOOL_CALL_COUNT_V1.value,
        PrebuiltMetrics.INFERENCE_CALL_COUNT_V1.value,
        PrebuiltMetrics.TOKEN_USAGE_V1.value,
        PrebuiltMetrics.INVOCATION_DURATION_V1.value,
    }
)


def _build_session_input(
    *,
    app_name: str,
    user_id: str,
    case_spec: dict[str, Any],
) -> SessionInput:
    kwargs: dict[str, Any] = {
        "app_name": app_name,
        "user_id": user_id,
        "state": dict(case_spec.get("initial_state") or {}),
    }
    raw_events = case_spec.get("initial_events")
    if raw_events is not None:
        if not isinstance(raw_events, list):
            raise DomainError("Eval case 'initial_events' must be a list of ADK Event objects.")
        if "events" not in SessionInput.model_fields:
            raise DomainError("SessionInput.events requires google-adk>=2.17.0.")
        parsed_events: list[ADKEvent] = []
        for event_idx, raw_ev in enumerate(raw_events):
            try:
                parsed_events.append(
                    raw_ev if isinstance(raw_ev, ADKEvent) else ADKEvent.model_validate(raw_ev)
                )
            except (ValidationError, TypeError) as exc:
                raise DomainError(
                    f"Invalid initial_events[{event_idx}] in eval case: {exc}"
                ) from exc
        kwargs["events"] = parsed_events
    return SessionInput(**kwargs)


def _extract_metric_details(source: Any) -> dict[str, Any]:
    """Extract ADK 2.17 metric details (`rubric_scores`, `token_usage_details`, `duration_details`, legacy `rationale`/`metadata`)."""
    if source is None:
        return {}
    out: dict[str, Any] = {}
    rationale = getattr(source, "rationale", None)
    if rationale is not None:
        out["rationale"] = rationale
    metadata = getattr(source, "metadata", None)
    if metadata is not None:
        out["metadata"] = metadata

    raw_rubrics = getattr(source, "rubric_scores", None)
    if raw_rubrics is None:
        raw_rubrics = getattr(source, "overall_rubric_scores", None)
    if raw_rubrics:
        serialized_rubrics: list[dict[str, Any]] = []
        for rs in raw_rubrics:
            if isinstance(rs, dict):
                serialized_rubrics.append(dict(rs))
            else:
                serialized_rubrics.append(
                    {
                        "rubric_id": getattr(rs, "rubric_id", None),
                        "score": getattr(rs, "score", None),
                        "rationale": getattr(rs, "rationale", None),
                    }
                )
        if serialized_rubrics:
            out["rubric_scores"] = serialized_rubrics

    for field_name, overall_name in (
        ("token_usage_details", "overall_token_usage_details"),
        ("duration_details", "overall_duration_details"),
    ):
        raw_val = getattr(source, field_name, None)
        if raw_val is None:
            raw_val = getattr(source, overall_name, None)
        if raw_val is not None:
            if hasattr(raw_val, "model_dump"):
                out[field_name] = raw_val.model_dump(mode="json", exclude_none=True)
            elif isinstance(raw_val, dict):
                out[field_name] = dict(raw_val)
            else:
                out[field_name] = raw_val
    return out


def _format_invocation_metric_result(
    *,
    metric_name: str,
    score: Any,
    eval_status: str,
    threshold: Any,
    rationale: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    rubric_scores: Optional[list[dict[str, Any]]] = None,
    token_usage_details: Any = None,
    duration_details: Any = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "metric_name": metric_name,
        "score": score,
        "eval_status": eval_status,
        "threshold": threshold,
    }
    if rationale is not None:
        out["rationale"] = rationale
    if metadata is not None:
        out["metadata"] = metadata
    if rubric_scores is not None:
        out["rubric_scores"] = rubric_scores
    if token_usage_details is not None:
        out["token_usage_details"] = token_usage_details
    if duration_details is not None:
        out["duration_details"] = duration_details
    return out


def _format_model_name(model_obj: Any) -> str:
    if isinstance(model_obj, str):
        return model_obj
    inner = getattr(model_obj, "model", None)
    if isinstance(inner, str) and inner.strip():
        return inner
    return str(model_obj)


def _build_eval_set_cases(
    *,
    app_name: str,
    user_id: str,
    eval_set_id: str,
    raw_cases: list[dict[str, Any]],
) -> tuple[InMemoryEvalSetsManager, str]:
    eval_sets_manager = InMemoryEvalSetsManager()
    unique_set_id = f"{eval_set_id}_{uuid.uuid4().hex[:8]}"
    eval_sets_manager.create_eval_set(app_name=app_name, eval_set_id=unique_set_id)

    for idx, case_spec in enumerate(raw_cases):
        case_id = str(case_spec.get("eval_id") or f"case_{idx + 1}")
        rubrics = [
            Rubric.model_validate(r) if isinstance(r, dict) else r
            for r in (case_spec.get("rubrics") or [])
        ]
        session_input = _build_session_input(
            app_name=app_name,
            user_id=user_id,
            case_spec=case_spec,
        )
        scenario_raw = case_spec.get("conversation_scenario")
        if isinstance(scenario_raw, dict):
            eval_case = EvalCase(
                eval_id=case_id,
                conversation_scenario=ConversationScenario.model_validate(scenario_raw),
                session_input=session_input,
                rubrics=rubrics or None,
            )
        else:
            expected_tool_uses = [
                types.FunctionCall(
                    name=str(tc["name"]),
                    args=dict(tc.get("args") or {}),
                )
                for tc in (case_spec.get("expected_tool_calls") or [])
            ]
            exp_resp = case_spec.get("expected_response")
            expected_final_content = (
                types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=str(exp_resp))],
                )
                if exp_resp is not None
                else None
            )
            inv = Invocation(
                invocation_id=f"inv_{case_id}",
                user_content=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=str(case_spec["user_query"]))],
                ),
                final_response=expected_final_content,
                intermediate_data=IntermediateData(tool_uses=expected_tool_uses),
            )
            eval_case = EvalCase(
                eval_id=case_id,
                conversation=[inv],
                session_input=session_input,
                rubrics=rubrics or None,
            )
        eval_sets_manager.add_eval_case(
            app_name=app_name,
            eval_set_id=unique_set_id,
            eval_case=eval_case,
        )

    return eval_sets_manager, unique_set_id


def _resolve_eval_metrics(
    raw_metrics: Optional[list[dict[str, Any]]],
    default_trajectory_threshold: float = 1.0,
) -> list[EvalMetric]:
    if not raw_metrics:
        return [
            EvalMetric(
                metric_name=PrebuiltMetrics.TOOL_TRAJECTORY_AVG_SCORE.value,
                threshold=default_trajectory_threshold,
            )
        ]
    metrics: list[EvalMetric] = []
    for item in raw_metrics:
        metric_name = str(item.get("metric_name") or "").strip()
        if not metric_name:
            raise DomainError("Each metric specification requires 'metric_name'")
        is_info = metric_name in _INFORMATIONAL_METRICS
        kwargs: dict[str, Any] = {"metric_name": metric_name}
        if not is_info:
            kwargs["threshold"] = (
                float(item["threshold"]) if item.get("threshold") is not None else 0.5
            )
        if item.get("criterion") is not None and not is_info:
            crit = item["criterion"]
            if isinstance(crit, dict) and "threshold" not in crit and "threshold" in kwargs:
                crit = {**crit, "threshold": kwargs["threshold"]}
            kwargs["criterion"] = crit
        metrics.append(EvalMetric(**kwargs))
    return metrics


def _resolve_efficiency_evaluator_cls(public_name: str, legacy_name: str) -> Any:
    """Resolve ADK efficiency evaluator class across public-renamed and legacy versions."""
    import google.adk.evaluation._efficiency_evaluators as mod

    cls = getattr(mod, public_name, None) or getattr(mod, legacy_name, None)
    if cls is None:
        raise ImportError(
            f"Cannot resolve '{public_name}' or '{legacy_name}' from "
            "google.adk.evaluation._efficiency_evaluators"
        )
    return cls


def _build_local_evaluator_without_gcp(eval_metric: EvalMetric) -> Any:
    """Instantiate ADK local evaluators directly without requiring `google-cloud-agentplatform`."""
    name = eval_metric.metric_name
    if name == PrebuiltMetrics.TOOL_TRAJECTORY_AVG_SCORE.value:
        return TrajectoryEvaluator(eval_metric=eval_metric)
    if name == PrebuiltMetrics.TOOL_PARAMETER_MATCH.value:
        from google.adk.evaluation._tool_parameter_match_evaluator import (
            _ToolParameterMatchEvaluator,
        )

        return _ToolParameterMatchEvaluator(eval_metric=eval_metric)
    if name == PrebuiltMetrics.TOOL_CALL_COUNT_V1.value:
        return _resolve_efficiency_evaluator_cls(
            "ToolCallCountV1Evaluator", "_ToolCallCountV1Evaluator"
        )(eval_metric=eval_metric)
    if name == PrebuiltMetrics.INFERENCE_CALL_COUNT_V1.value:
        return _resolve_efficiency_evaluator_cls(
            "InferenceCallCountV1Evaluator", "_InferenceCallCountV1Evaluator"
        )(eval_metric=eval_metric)
    if name == PrebuiltMetrics.TOKEN_USAGE_V1.value:
        return _resolve_efficiency_evaluator_cls(
            "TokenUsageV1Evaluator", "_TokenUsageV1Evaluator"
        )(eval_metric=eval_metric)
    if name == PrebuiltMetrics.INVOCATION_DURATION_V1.value:
        return _resolve_efficiency_evaluator_cls(
            "InvocationDurationV1Evaluator", "_InvocationDurationV1Evaluator"
        )(eval_metric=eval_metric)
    if name in (
        PrebuiltMetrics.RESPONSE_MATCH_SCORE.value,
        PrebuiltMetrics.RESPONSE_EVALUATION_SCORE.value,
    ):
        from google.adk.evaluation.response_evaluator import ResponseEvaluator

        return ResponseEvaluator(eval_metric=eval_metric)
    if name == PrebuiltMetrics.FINAL_RESPONSE_MATCH_V2.value:
        from google.adk.evaluation.final_response_match_v2 import (
            FinalResponseMatchV2Evaluator,
        )

        return FinalResponseMatchV2Evaluator(eval_metric=eval_metric)
    if name == PrebuiltMetrics.RUBRIC_BASED_FINAL_RESPONSE_QUALITY_V1.value:
        from google.adk.evaluation.rubric_based_final_response_quality_v1 import (
            RubricBasedFinalResponseQualityV1Evaluator,
        )

        return RubricBasedFinalResponseQualityV1Evaluator(eval_metric=eval_metric)
    if name == PrebuiltMetrics.RUBRIC_BASED_TOOL_USE_QUALITY_V1.value:
        from google.adk.evaluation.rubric_based_tool_use_quality_v1 import (
            RubricBasedToolUseV1Evaluator,
        )

        return RubricBasedToolUseV1Evaluator(eval_metric=eval_metric)
    if name == PrebuiltMetrics.HALLUCINATIONS_V1.value:
        from google.adk.evaluation.hallucinations_v1 import HallucinationsV1Evaluator

        return HallucinationsV1Evaluator(eval_metric=eval_metric)
    if name == PrebuiltMetrics.RUBRIC_BASED_MULTI_TURN_TRAJECTORY_QUALITY_V1.value:
        from google.adk.evaluation.rubric_based_multi_turn_trajectory_evaluator import (
            RubricBasedMultiTurnTrajectoryEvaluator,
        )

        return RubricBasedMultiTurnTrajectoryEvaluator(eval_metric=eval_metric)
    raise DomainError(
        f"Metric '{name}' is not available without optional 'google-adk[gcp]' / 'google-adk[eval]'."
    )


async def _run_evaluator(
    evaluator: Any,
    actual_invocations: list[Invocation],
    expected_invocations: Optional[list[Invocation]],
    conversation_scenario: Optional[ConversationScenario],
) -> Any:
    res = evaluator.evaluate_invocations(
        actual_invocations=actual_invocations,
        expected_invocations=expected_invocations,
        conversation_scenario=conversation_scenario,
    )
    if asyncio.iscoroutine(res):
        return await res
    return res


@asynccontextmanager
async def _managed_eval_app(
    runner_adapter: ADKRunnerAdapter,
    adk_app: App,
) -> AsyncIterator[App]:
    with runner_adapter.acquire_blueprint_lease(adk_app.root_agent):
        try:
            yield adk_app
        finally:
            await runner_adapter.close_app_resources(adk_app)


async def evaluate_agent_with_local_eval_service(
    *,
    runner_adapter: ADKRunnerAdapter,
    agent: AgentModel,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    eval_set_id: str,
    cases: list[dict[str, Any]],
    metrics: Optional[list[dict[str, Any]]] = None,
    tool_trajectory_threshold: float = 1.0,
    num_runs: int = 1,
    parallelism: int = 4,
    live_model_config: Optional[dict[str, Any]] = None,
    user_simulator_config: Optional[dict[str, Any]] = None,
    multi_run_config: Optional[dict[str, Any]] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ] = None,
    extra_tools: Optional[list[Any]] = None,
) -> dict[str, Any]:
    """Run ADK's `LocalEvalService` (or direct local ADK evaluators when `agentplatform` is absent)."""
    app_name = format_adk_app_name(app_id, agent.id)
    adk_user_id = format_adk_user_id(app_id, user_id)
    adk_app: App = runner_adapter.build_resumable_adk_app(
        app_name=app_name,
        agent_model=agent,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=provider_credentials,
        extra_tools=extra_tools,
        include_agui_toolset=False,
    )
    async with _managed_eval_app(runner_adapter, adk_app):
        try:
            return await _execute_local_eval_service(
                adk_app=adk_app,
                agent=agent,
                adk_user_id=adk_user_id,
                eval_set_id=eval_set_id,
                cases=cases,
                metrics=metrics,
                tool_trajectory_threshold=tool_trajectory_threshold,
                num_runs=num_runs,
                parallelism=parallelism,
                memory_service=getattr(runner_adapter, "_memory_service", None),
                live_model_config=live_model_config,
                user_simulator_config=user_simulator_config,
                multi_run_config=multi_run_config,
            )
        except Exception as exc:
            translated = _translate_upstream_llm_error(exc)
            if translated is not None:
                logger.warning(
                    "Evaluation failed due to upstream model error (agent_id=%s, code=%s, status=%d): %s",
                    agent.id,
                    translated.code,
                    translated.status_code,
                    translated.message,
                )
                raise translated from exc
            raise


async def _execute_local_eval_service(
    *,
    adk_app: App,
    agent: AgentModel,
    adk_user_id: str,
    eval_set_id: str,
    cases: list[dict[str, Any]],
    metrics: Optional[list[dict[str, Any]]],
    tool_trajectory_threshold: float,
    num_runs: int,
    parallelism: int,
    memory_service: Optional[Any] = None,
    live_model_config: Optional[dict[str, Any]] = None,
    user_simulator_config: Optional[dict[str, Any]] = None,
    multi_run_config: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    parsed_live_cfg: Optional[LiveModelConfig] = None
    if live_model_config is not None:
        try:
            parsed_live_cfg = LiveModelConfig.model_validate(live_model_config)
        except ValidationError as exc:
            raise DomainError(f"Invalid live_model_config: {exc}") from exc

    parsed_sim_cfg: Optional[Any] = None
    if user_simulator_config is not None:
        try:
            parsed_sim_cfg = EvalConfig(
                user_simulator_config=user_simulator_config
            ).user_simulator_config
        except ValidationError as exc:
            raise DomainError(f"Invalid user_simulator_config: {exc}") from exc

    parsed_multi_run_cfg: Optional[MultiRunConfig] = None
    if multi_run_config is not None:
        try:
            parsed_multi_run_cfg = MultiRunConfig.model_validate(multi_run_config)
        except ValidationError as exc:
            raise DomainError(f"Invalid multi_run_config: {exc}") from exc

    eval_sets_manager, unique_set_id = _build_eval_set_cases(
        app_name=adk_app.name,
        user_id=adk_user_id,
        eval_set_id=eval_set_id,
        raw_cases=cases,
    )
    eval_metrics = _resolve_eval_metrics(
        metrics,
        default_trajectory_threshold=tool_trajectory_threshold,
    )
    from google.adk.evaluation.eval_config import append_default_efficiency_metrics

    eval_metrics = append_default_efficiency_metrics(eval_metrics)

    try:
        from google.adk.evaluation.base_eval_service import (
            EvaluateConfig,
            EvaluateRequest,
            InferenceConfig,
            InferenceRequest,
            InferenceResult,
            InferenceStatus,
        )
        from google.adk.evaluation.local_eval_service import LocalEvalService

        local_eval_kwargs: dict[str, Any] = {
            "root_agent": adk_app.root_agent,
            "eval_sets_manager": eval_sets_manager,
            "memory_service": memory_service,
            "app": adk_app,
        }
        if parsed_sim_cfg is not None:
            local_eval_kwargs["user_simulator_provider"] = UserSimulatorProvider(
                user_simulator_config=parsed_sim_cfg
            )
        local_eval_service = LocalEvalService(**local_eval_kwargs)
        inf_cfg_kwargs: dict[str, Any] = {
            "num_runs": num_runs,
            "parallelism": parallelism,
        }
        if parsed_live_cfg is not None:
            inf_cfg_kwargs["use_live"] = True
            inf_cfg_kwargs["live_timeout_seconds"] = parsed_live_cfg.timeout_seconds
        inference_results: list[InferenceResult] = []
        failure_errors: dict[tuple[str, int], str] = {}
        async with Aclosing(
            local_eval_service.perform_inference(
                InferenceRequest(
                    app_name=adk_app.name,
                    eval_set_id=unique_set_id,
                    inference_config=InferenceConfig(**inf_cfg_kwargs),
                )
            )
        ) as inf_stream:
            async for inf_res in inf_stream:
                inference_results.append(inf_res)
                if inf_res.status == InferenceStatus.FAILURE and inf_res.error_message:
                    failure_errors[(inf_res.eval_case_id, inf_res.repetition_index)] = str(
                        inf_res.error_message
                    )

        case_results = []
        eval_cfg_kwargs: dict[str, Any] = {
            "eval_metrics": eval_metrics,
            "parallelism": parallelism,
        }
        if parsed_multi_run_cfg is not None:
            eval_cfg_kwargs["multi_run_config"] = parsed_multi_run_cfg
        async with Aclosing(
            local_eval_service.evaluate(
                EvaluateRequest(
                    inference_results=inference_results,
                    evaluate_config=EvaluateConfig(**eval_cfg_kwargs),
                )
            )
        ) as eval_stream:
            async for case_res in eval_stream:
                case_results.append(case_res)

        formatted_cases: list[dict[str, Any]] = []
        for case_res in case_results:
            inv_summaries: list[dict[str, Any]] = []
            for per_inv in case_res.eval_metric_result_per_invocation:
                actual_inv = per_inv.actual_invocation
                actual_text = ""
                if actual_inv.final_response and actual_inv.final_response.parts:
                    actual_text = "".join(
                        p.text or ""
                        for p in actual_inv.final_response.parts
                        if not getattr(p, "thought", False)
                    ).strip()
                actual_tools = [
                    {"name": fc.name, "args": dict(fc.args or {})}
                    for fc in get_all_tool_calls(actual_inv.intermediate_data)
                ]
                inv_summaries.append(
                    {
                        "actual_response": actual_text,
                        "actual_tool_calls": actual_tools,
                        "metrics": [
                            _format_invocation_metric_result(
                                metric_name=mr.metric_name,
                                score=mr.score,
                                eval_status=mr.eval_status.name,
                                threshold=mr.threshold,
                                **_extract_metric_details(getattr(mr, "details", None)),
                            )
                            for mr in per_inv.eval_metric_results
                        ],
                    }
                )
            case_entry: dict[str, Any] = {
                "eval_id": case_res.eval_id,
                "repetition_index": case_res.repetition_index,
                "final_eval_status": case_res.final_eval_status.name,
                "overall_metrics": [
                    _format_invocation_metric_result(
                        metric_name=mr.metric_name,
                        score=mr.score,
                        eval_status=mr.eval_status.name,
                        threshold=mr.threshold,
                        **_extract_metric_details(getattr(mr, "details", None)),
                    )
                    for mr in case_res.overall_eval_metric_results
                ],
                "invocations": inv_summaries,
            }
            err_msg = failure_errors.get((case_res.eval_id, case_res.repetition_index))
            if err_msg is not None:
                case_entry["error_message"] = err_msg
            formatted_cases.append(case_entry)
        result_payload: dict[str, Any] = {
            "agent_id": str(agent.id),
            "eval_set_id": unique_set_id,
            "cases": formatted_cases,
        }
        if (parsed_multi_run_cfg is not None or num_runs > 1) and case_results:
            from google.adk.evaluation._eval_case_result_multi_run_aggregator import (
                summarize_eval_case_results,
            )

            summaries = summarize_eval_case_results(
                case_results,
                multi_run_config=parsed_multi_run_cfg,
            )
            result_payload["multi_run_summaries"] = [
                s.model_dump(mode="json", exclude_none=True) for s in summaries
            ]
        return result_payload
    except ModuleNotFoundError:
        pass

    # Fallback when optional `google-cloud-agentplatform` is not installed:
    # run ADK's `EvaluationGenerator` + direct ADK evaluators.
    eval_set = eval_sets_manager.get_eval_set(app_name=adk_app.name, eval_set_id=unique_set_id)
    assert eval_set is not None
    simulator_provider = UserSimulatorProvider(user_simulator_config=parsed_sim_cfg)
    evaluators = [
        (metric, _build_local_evaluator_without_gcp(metric)) for metric in eval_metrics
    ]

    formatted_cases = []
    for eval_case in eval_set.eval_cases:
        for rep_idx in range(num_runs):
            user_simulator = simulator_provider.provide(eval_case)
            if parsed_live_cfg is not None:
                actual_invocations = (
                    await EvaluationGenerator._generate_inferences_from_root_agent_live(
                        root_agent=adk_app.root_agent,
                        user_simulator=user_simulator,
                        initial_session=eval_case.session_input,
                        session_service=InMemorySessionService(),
                        memory_service=memory_service,
                        live_timeout_seconds=parsed_live_cfg.timeout_seconds,
                        app=adk_app,
                    )
                )
            else:
                actual_invocations = (
                    await EvaluationGenerator._generate_inferences_from_root_agent(
                        root_agent=adk_app.root_agent,
                        user_simulator=user_simulator,
                        initial_session=eval_case.session_input,
                        session_service=InMemorySessionService(),
                        memory_service=memory_service,
                        app=adk_app,
                    )
                )
            metric_results = [
                (
                    metric,
                    await _run_evaluator(
                        evaluator,
                        actual_invocations,
                        eval_case.conversation,
                        eval_case.conversation_scenario,
                    ),
                )
                for metric, evaluator in evaluators
            ]

            inv_summaries = []
            for idx, actual_inv in enumerate(actual_invocations):
                actual_text = ""
                if actual_inv.final_response and actual_inv.final_response.parts:
                    actual_text = "".join(
                        p.text or ""
                        for p in actual_inv.final_response.parts
                        if not getattr(p, "thought", False)
                    ).strip()
                actual_tools = [
                    {"name": fc.name, "args": dict(fc.args or {})}
                    for fc in get_all_tool_calls(actual_inv.intermediate_data)
                ]
                per_inv_metrics = []
                for metric, ev_res in metric_results:
                    if idx < len(ev_res.per_invocation_results):
                        pir = ev_res.per_invocation_results[idx]
                        per_inv_metrics.append(
                            _format_invocation_metric_result(
                                metric_name=metric.metric_name,
                                score=pir.score,
                                eval_status=pir.eval_status.name,
                                threshold=metric.threshold,
                                **_extract_metric_details(pir),
                            )
                        )
                inv_summaries.append(
                    {
                        "actual_response": actual_text,
                        "actual_tool_calls": actual_tools,
                        "metrics": per_inv_metrics,
                    }
                )

            overall_metrics = [
                _format_invocation_metric_result(
                    metric_name=metric.metric_name,
                    score=ev_res.overall_score,
                    eval_status=ev_res.overall_eval_status.name,
                    threshold=metric.threshold,
                    **_extract_metric_details(ev_res),
                )
                for metric, ev_res in metric_results
            ]
            gating_statuses = [
                ev_res.overall_eval_status
                for _m, ev_res in metric_results
                if ev_res.overall_eval_status in (EvalStatus.PASSED, EvalStatus.FAILED)
            ]
            if EvalStatus.FAILED in gating_statuses:
                final_status = EvalStatus.FAILED.name
            elif EvalStatus.PASSED in gating_statuses:
                final_status = EvalStatus.PASSED.name
            else:
                final_status = EvalStatus.INFORMATIONAL.name

            formatted_cases.append(
                {
                    "eval_id": eval_case.eval_id,
                    "repetition_index": rep_idx,
                    "final_eval_status": final_status,
                    "overall_metrics": overall_metrics,
                    "invocations": inv_summaries,
                }
            )

    return {
        "agent_id": str(agent.id),
        "eval_set_id": unique_set_id,
        "cases": formatted_cases,
    }


async def optimize_agent_with_adk(
    *,
    runner_adapter: ADKRunnerAdapter,
    agent: AgentModel,
    app_id: uuid.UUID,
    user_id: uuid.UUID,
    optimizer_type: str,
    eval_set_id: str,
    cases: list[dict[str, Any]],
    metrics: Optional[list[dict[str, Any]]] = None,
    param_grid: Optional[dict[str, list[Any]]] = None,
    optimizer_model: Optional[str] = None,
    optimizer_model_provider: Optional[str] = None,
    num_iterations: int = 3,
    batch_size: int = 5,
    max_concurrent_candidates: int = 4,
    scheduler: Optional[str] = None,
    seed: Optional[int] = None,
    min_quality_score: Optional[float] = None,
    max_latency_sec: Optional[float] = None,
    max_total_tokens: Optional[int] = None,
    quality_metric: Optional[str | dict[str, float]] = None,
    max_metric_calls: int = 50,
    reflection_minibatch_size: int = 3,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ] = None,
    extra_tools: Optional[list[Any]] = None,
) -> dict[str, Any]:
    """Optimize an ADK `LlmAgent` using `GridSearchAgentOptimizer`, `SimplePromptOptimizer`, or `GEPARootAgentOptimizer`."""
    app_name = format_adk_app_name(app_id, agent.id)
    adk_user_id = format_adk_user_id(app_id, user_id)
    adk_app = runner_adapter.build_resumable_adk_app(
        app_name=app_name,
        agent_model=agent,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=provider_credentials,
        extra_tools=extra_tools,
        include_agui_toolset=False,
    )
    async with _managed_eval_app(runner_adapter, adk_app):
        try:
            return await _execute_optimize_agent_with_adk(
                adk_app=adk_app,
                agent=agent,
                adk_user_id=adk_user_id,
                optimizer_type=optimizer_type,
                eval_set_id=eval_set_id,
                cases=cases,
                metrics=metrics,
                param_grid=param_grid,
                optimizer_model=optimizer_model,
                optimizer_model_provider=optimizer_model_provider,
                num_iterations=num_iterations,
                batch_size=batch_size,
                max_concurrent_candidates=max_concurrent_candidates,
                scheduler=scheduler,
                seed=seed,
                min_quality_score=min_quality_score,
                max_latency_sec=max_latency_sec,
                max_total_tokens=max_total_tokens,
                quality_metric=quality_metric,
                max_metric_calls=max_metric_calls,
                reflection_minibatch_size=reflection_minibatch_size,
                memory_service=getattr(runner_adapter, "_memory_service", None),
                runner_adapter=runner_adapter,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=provider_credentials,
            )
        except Exception as exc:
            translated = _translate_upstream_llm_error(exc)
            if translated is not None:
                logger.warning(
                    "Optimization failed due to upstream model error (agent_id=%s, code=%s, status=%d): %s",
                    agent.id,
                    translated.code,
                    translated.status_code,
                    translated.message,
                )
                raise translated from exc
            raise


def _resolve_optimizer_byok_llm(
    *,
    runner_adapter: Optional[ADKRunnerAdapter],
    agent: AgentModel,
    model_name: str,
    model_provider: Optional[str] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ] = None,
) -> Any:
    """Resolve an optimizer/candidate model string through unified BYOK + model router."""
    from saas_agent.agent_runtime.runner import resolve_adk_model_compat

    eff_provider = str(model_provider or agent.model_provider or "gemini").strip()
    if runner_adapter is not None:
        node_key, node_base = runner_adapter._resolve_node_credentials(
            node_provider=eff_provider,
            node_model_name=model_name,
            root_provider=agent.model_provider,
            root_api_key=api_key,
            root_api_base=api_base,
            provider_credentials=provider_credentials,
            node_cfg=None,
        )
        settings = runner_adapter._settings
    else:
        from saas_agent.config import get_settings

        node_key, node_base = api_key, api_base
        settings = get_settings()
    return resolve_adk_model_compat(
        model_provider=eff_provider,
        model_name=model_name,
        api_key=node_key,
        api_base=node_base,
        provider_credentials=provider_credentials,
        settings=settings,
    )


def _resolve_param_grid_models(
    param_grid: dict[str, list[Any]],
    *,
    runner_adapter: Optional[ADKRunnerAdapter],
    agent: AgentModel,
    api_key: Optional[str],
    api_base: Optional[str],
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ],
) -> dict[str, list[Any]]:
    """Pre-resolve string model entries in `param_grid` through BYOK routing when applicable."""
    use_byok_resolution = bool(
        api_key
        or api_base
        or provider_credentials
        or (agent.model_provider or "").strip().lower() != "gemini"
    )
    if not use_byok_resolution:
        return param_grid
    resolved_grid: dict[str, list[Any]] = {}
    for key, values in param_grid.items():
        if (key == "model" or key.endswith(".model")) and isinstance(values, list):
            resolved_grid[key] = [
                _resolve_optimizer_byok_llm(
                    runner_adapter=runner_adapter,
                    agent=agent,
                    model_name=val,
                    api_key=api_key,
                    api_base=api_base,
                    provider_credentials=provider_credentials,
                )
                if isinstance(val, str) and val.strip()
                else val
                for val in values
            ]
        else:
            resolved_grid[key] = values
    return resolved_grid


async def _execute_optimize_agent_with_adk(
    *,
    adk_app: App,
    agent: AgentModel,
    adk_user_id: str,
    optimizer_type: str,
    eval_set_id: str,
    cases: list[dict[str, Any]],
    metrics: Optional[list[dict[str, Any]]],
    param_grid: Optional[dict[str, list[Any]]],
    optimizer_model: Optional[str],
    optimizer_model_provider: Optional[str] = None,
    num_iterations: int,
    batch_size: int,
    max_concurrent_candidates: int,
    scheduler: Optional[str] = None,
    seed: Optional[int] = None,
    min_quality_score: Optional[float] = None,
    max_latency_sec: Optional[float] = None,
    max_total_tokens: Optional[int] = None,
    quality_metric: Optional[str | dict[str, float]] = None,
    max_metric_calls: int = 50,
    reflection_minibatch_size: int = 3,
    memory_service: Optional[Any] = None,
    runner_adapter: Optional[ADKRunnerAdapter] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider_credentials: Optional[
        dict[tuple[str, Optional[str]], tuple[Optional[str], Optional[str]]]
    ] = None,
) -> dict[str, Any]:
    if not isinstance(adk_app.root_agent, LlmAgent):
        raise DomainError("Agent optimization requires an LlmAgent root")

    eval_sets_manager, unique_set_id = _build_eval_set_cases(
        app_name=adk_app.name,
        user_id=adk_user_id,
        eval_set_id=eval_set_id,
        raw_cases=cases,
    )
    eval_metrics = _resolve_eval_metrics(metrics, default_trajectory_threshold=0.5)
    opt_kind = optimizer_type.strip().lower()

    try:
        from google.adk.evaluation.base_eval_service import (
            EvaluateConfig,
            EvaluateRequest,
            InferenceConfig,
            InferenceRequest,
        )
        from google.adk.evaluation.eval_config import get_eval_metrics_from_config
        from google.adk.evaluation.local_eval_service import LocalEvalService
        from google.adk.optimization._grid_search_agent_optimizer import (
            GridSearchAgentOptimizer,
            GridSearchAgentOptimizerConfig,
        )
        from google.adk.optimization.local_eval_sampler import (
            LocalEvalSampler,
            LocalEvalSamplerConfig,
        )
        from google.adk.optimization.simple_prompt_optimizer import (
            SimplePromptOptimizer,
            SimplePromptOptimizerConfig,
        )

        class _SaasLocalEvalSampler(LocalEvalSampler):
            """`LocalEvalSampler` propagating `memory_service` and `App` plugins to candidate runs."""

            def __init__(
                self,
                *,
                config: LocalEvalSamplerConfig,
                eval_sets_manager: InMemoryEvalSetsManager,
                adk_app: App,
                memory_service: Optional[Any] = None,
            ) -> None:
                super().__init__(config=config, eval_sets_manager=eval_sets_manager)
                self._adk_app = adk_app
                self._memory_service = memory_service

            async def _evaluate_agent(
                self,
                candidate_agent: Any,
                eval_set_id: str,
                eval_case_ids: list[str],
            ) -> list[Any]:
                if not eval_case_ids:
                    return []
                candidate_app = self._adk_app.model_copy(
                    update={
                        "root_agent": candidate_agent,
                        "plugins": list(self._adk_app.plugins or ()),
                    }
                )
                user_simulator_provider = UserSimulatorProvider(
                    self._config.eval_config.user_simulator_config
                )
                eval_service = LocalEvalService(
                    root_agent=candidate_agent,
                    eval_sets_manager=self._eval_sets_manager,
                    metric_evaluator_registry=self._metric_evaluator_registry,
                    user_simulator_provider=user_simulator_provider,
                    memory_service=self._memory_service,
                    app=candidate_app,
                )
                inference_request = InferenceRequest(
                    app_name=self._config.app_name,
                    eval_set_id=eval_set_id,
                    eval_case_ids=eval_case_ids,
                    inference_config=InferenceConfig(),
                )
                async with Aclosing(
                    eval_service.perform_inference(inference_request=inference_request)
                ) as agen:
                    inference_results = [r async for r in agen]

                ev_metrics = get_eval_metrics_from_config(self._config.eval_config)
                evaluate_request = EvaluateRequest(
                    inference_results=inference_results,
                    evaluate_config=EvaluateConfig(eval_metrics=ev_metrics),
                )
                async with Aclosing(
                    eval_service.evaluate(evaluate_request=evaluate_request)
                ) as agen:
                    return [r async for r in agen]

        class _ByokSimplePromptOptimizer(SimplePromptOptimizer):
            """Thin subclass injecting a BYOK-resolved `BaseLlm` without mutating ADK registry."""

            def __init__(self, config: SimplePromptOptimizerConfig, *, llm: Any) -> None:
                self._config = config
                self._llm = llm

        criteria = {
            m.metric_name: (
                m.criterion
                if m.criterion is not None
                else (m.threshold if m.threshold is not None else 0.5)
            )
            for m in eval_metrics
            if m.metric_name not in _INFORMATIONAL_METRICS
        }
        sampler = _SaasLocalEvalSampler(
            config=LocalEvalSamplerConfig(
                eval_config=EvalConfig(criteria=criteria),
                app_name=adk_app.name,
                train_eval_set=unique_set_id,
            ),
            eval_sets_manager=eval_sets_manager,
            adk_app=adk_app,
            memory_service=memory_service,
        )
        if opt_kind == "grid_search":
            if not param_grid:
                raise DomainError("grid_search optimizer requires non-empty 'param_grid'")
            effective_grid = _resolve_param_grid_models(
                param_grid,
                runner_adapter=runner_adapter,
                agent=agent,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=provider_credentials,
            )
            cfg_kwargs: dict[str, Any] = {
                "param_grid": effective_grid,
                "max_concurrent_candidates": max_concurrent_candidates,
            }
            if scheduler is not None or seed is not None:
                fields = GridSearchAgentOptimizerConfig.model_fields
                if "scheduler" not in fields:
                    if scheduler == "successive_halving" or seed is not None:
                        raise DomainError(
                            "GridSearchAgentOptimizerConfig.scheduler/seed requires a newer google-adk version."
                        )
                else:
                    if scheduler is not None:
                        cfg_kwargs["scheduler"] = scheduler
                    if seed is not None:
                        cfg_kwargs["seed"] = seed
            for opt_field, opt_val in (
                ("min_quality_score", min_quality_score),
                ("max_latency_sec", max_latency_sec),
                ("max_total_tokens", max_total_tokens),
                ("quality_metric", quality_metric),
            ):
                if opt_val is not None:
                    cfg_kwargs[opt_field] = opt_val
            try:
                opt_cfg = GridSearchAgentOptimizerConfig(**cfg_kwargs)
            except ValidationError as exc:
                raise DomainError(f"Invalid GridSearchAgentOptimizerConfig: {exc}") from exc
            opt = GridSearchAgentOptimizer(config=opt_cfg)
            res = await opt.optimize(initial_agent=adk_app.root_agent, sampler=sampler)
            candidates_out = [
                {
                    "overall_score": cand.overall_score,
                    "instruction": cand.optimized_agent.instruction,
                    "model": _format_model_name(cand.optimized_agent.model),
                    "temperature": (
                        cand.optimized_agent.generate_content_config.temperature
                        if cand.optimized_agent.generate_content_config
                        else None
                    ),
                    "mean_latency_sec": getattr(cand, "latency_sec", None),
                    "mean_total_tokens": (
                        getattr(cand, "token_usage", None) or {}
                    ).get("total_tokens"),
                    "metadata": cand.metadata,
                }
                for cand in res.optimized_agents
            ]
        elif opt_kind == "simple_prompt":
            eff_opt_model = optimizer_model or agent.model_name
            opt_llm = _resolve_optimizer_byok_llm(
                runner_adapter=runner_adapter,
                agent=agent,
                model_name=eff_opt_model,
                model_provider=optimizer_model_provider,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=provider_credentials,
            )
            opt = _ByokSimplePromptOptimizer(
                config=SimplePromptOptimizerConfig(
                    optimizer_model=eff_opt_model,
                    num_iterations=num_iterations,
                    batch_size=batch_size,
                ),
                llm=opt_llm,
            )
            res = await opt.optimize(initial_agent=adk_app.root_agent, sampler=sampler)
            candidates_out = [
                {
                    "overall_score": cand.overall_score,
                    "instruction": cand.optimized_agent.instruction,
                    "model": _format_model_name(cand.optimized_agent.model),
                }
                for cand in res.optimized_agents
            ]
        elif opt_kind == "gepa":
            try:
                from google.adk.optimization.gepa_root_agent_optimizer import (
                    GEPARootAgentOptimizer,
                    GEPARootAgentOptimizerConfig,
                )
            except (ImportError, ModuleNotFoundError) as exc:
                raise DomainError(
                    "Optimizer 'gepa' requires optional dependency 'gepa'."
                ) from exc

            class _ByokGEPARootAgentOptimizer(GEPARootAgentOptimizer):
                """Thin subclass injecting a BYOK-resolved `BaseLlm` into GEPA reflection."""

                def __init__(
                    self, config: GEPARootAgentOptimizerConfig, *, llm: Any
                ) -> None:
                    self._config = config
                    self._llm_class = lambda *, model=None, **_kw: llm

            eff_opt_model = optimizer_model or agent.model_name
            opt_llm = _resolve_optimizer_byok_llm(
                runner_adapter=runner_adapter,
                agent=agent,
                model_name=eff_opt_model,
                model_provider=optimizer_model_provider,
                api_key=api_key,
                api_base=api_base,
                provider_credentials=provider_credentials,
            )
            opt = _ByokGEPARootAgentOptimizer(
                config=GEPARootAgentOptimizerConfig(
                    optimizer_model=eff_opt_model,
                    max_metric_calls=max_metric_calls,
                    reflection_minibatch_size=reflection_minibatch_size,
                ),
                llm=opt_llm,
            )
            try:
                res = await opt.optimize(initial_agent=adk_app.root_agent, sampler=sampler)
            except (ImportError, ModuleNotFoundError) as exc:
                raise DomainError(
                    "Optimizer 'gepa' requires optional dependency 'gepa'."
                ) from exc
            candidates_out = [
                {
                    "overall_score": cand.overall_score,
                    "instruction": cand.optimized_agent.instruction,
                    "model": _format_model_name(cand.optimized_agent.model),
                }
                for cand in res.optimized_agents
            ]
        else:
            raise DomainError(f"Unsupported optimizer_type: '{optimizer_type}'")

        return {
            "agent_id": str(agent.id),
            "optimizer_type": opt_kind,
            "eval_set_id": unique_set_id,
            "optimized_agents": candidates_out,
        }
    except ModuleNotFoundError:
        if opt_kind != "grid_search":
            raise DomainError(
                f"Optimizer '{opt_kind}' requires optional 'google-adk[gcp]' / 'google-adk[eval]'."
            )

    # Pure local ADK fallback for GridSearch using `clone_agent_with_params` + direct evaluators
    from google.adk.optimization._agent_tree_cloner import clone_agent_with_params
    from google.adk.optimization._grid_search_agent_optimizer import _expand_param_grid

    if not param_grid:
        raise DomainError("grid_search optimizer requires non-empty 'param_grid'")
    effective_grid = _resolve_param_grid_models(
        param_grid,
        runner_adapter=runner_adapter,
        agent=agent,
        api_key=api_key,
        api_base=api_base,
        provider_credentials=provider_credentials,
    )
    eval_set = eval_sets_manager.get_eval_set(app_name=adk_app.name, eval_set_id=unique_set_id)
    assert eval_set is not None
    simulator_provider = UserSimulatorProvider()
    evaluators = [
        (metric, _build_local_evaluator_without_gcp(metric)) for metric in eval_metrics
    ]

    candidates_out = []
    for candidate_params in _expand_param_grid(effective_grid):
        cloned_agent = clone_agent_with_params(adk_app.root_agent, candidate_params)
        scores: list[float] = []
        for eval_case in eval_set.eval_cases:
            user_simulator = simulator_provider.provide(eval_case)
            actual_invocations = (
                await EvaluationGenerator._generate_inferences_from_root_agent(
                    root_agent=cloned_agent,
                    user_simulator=user_simulator,
                    initial_session=eval_case.session_input,
                    session_service=InMemorySessionService(),
                    memory_service=memory_service,
                    app=adk_app,
                )
            )
            for _m, evaluator in evaluators:
                ev_res = await _run_evaluator(
                    evaluator,
                    actual_invocations,
                    eval_case.conversation,
                    eval_case.conversation_scenario,
                )
                if ev_res.overall_score is not None:
                    scores.append(float(ev_res.overall_score))
        overall_score = sum(scores) / len(scores) if scores else 0.0
        candidates_out.append(
            {
                "overall_score": overall_score,
                "instruction": cloned_agent.instruction,
                "model": _format_model_name(cloned_agent.model),
                "temperature": (
                    cloned_agent.generate_content_config.temperature
                    if cloned_agent.generate_content_config
                    else None
                ),
                "metadata": {"params": {k: _format_model_name(v) if (k == "model" or k.endswith(".model")) else v for k, v in candidate_params.items()}},
            }
        )

    candidates_out.sort(key=lambda c: c["overall_score"], reverse=True)
    return {
        "agent_id": str(agent.id),
        "optimizer_type": opt_kind,
        "eval_set_id": unique_set_id,
        "optimized_agents": candidates_out,
    }
