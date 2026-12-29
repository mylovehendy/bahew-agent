"""Dual Scoring System Aggregator (System A: ADK Native + System B: 0-100 Weighted Composite).

Reads:
- `tests/evaluation/results/adk_eval_results.json`
- `tests/evaluation/results/saas_eval_results.json`

Outputs:
- `tests/evaluation/results/final_scorecard.json`
"""

from __future__ import annotations

import json
from pathlib import Path
import statistics
from typing import Any

RESULTS_DIR = Path(__file__).resolve().parent / "results"


def _compute_adk_case_score(case: dict[str, Any]) -> dict[str, Any]:
    """Compute per-case score from real applicable ADK quality metrics (never counting NOT_APPLICABLE as 100%)."""
    runs = case.get("runs") or []
    run_scores: list[float] = []
    metric_agg: dict[str, list[float]] = {}
    eff_agg: dict[str, list[float]] = {}

    for run in runs:
        q_metrics = run.get("quality_metrics") or {}
        applicable_scores = [
            float(m["score"])
            for m in q_metrics.values()
            if m.get("status") in ("PASSED", "FAILED") and m.get("score") is not None
        ]
        if applicable_scores and run.get("status") != "ERROR":
            run_scores.append(sum(applicable_scores) / len(applicable_scores))
        elif run.get("status") == "ERROR":
            run_scores.append(0.0)

        for m_name, m_obj in q_metrics.items():
            if m_obj.get("status") in ("PASSED", "FAILED") and m_obj.get("score") is not None:
                metric_agg.setdefault(m_name, []).append(float(m_obj["score"]))

        e_metrics = run.get("efficiency_metrics") or {}
        for e_name, e_obj in e_metrics.items():
            val = e_obj.get("total") if e_name in ("token_usage_v1", "tool_call_count_v1", "inference_call_count_v1") else e_obj.get("overall_avg_per_turn")
            if val is not None:
                eff_agg.setdefault(e_name, []).append(float(val))

    mean_score = (sum(run_scores) / len(run_scores) * 100.0) if run_scores else 0.0
    return {
        "eval_id": case["eval_id"],
        "repeats": len(runs),
        "pass_rate": case.get("pass_rate", 0.0),
        "overall_passed": bool(case.get("overall_passed")),
        "normalized_score_0_100": round(mean_score, 2),
        "run_scores_0_100": [round(s * 100.0, 2) for s in run_scores],
        "metric_means": {
            k: round(statistics.mean(v), 4) for k, v in metric_agg.items()
        },
        "efficiency_means": {
            k: round(statistics.mean(v), 3) for k, v in eff_agg.items()
        },
    }


def aggregate_scores() -> dict[str, Any]:
    adk_path = RESULTS_DIR / "adk_eval_results.json"
    saas_path = RESULTS_DIR / "saas_eval_results.json"

    adk_data = json.loads(adk_path.read_text(encoding="utf-8"))
    saas_data = json.loads(saas_path.read_text(encoding="utf-8"))

    # System A: ADK Native Metric Summary
    adk_metric_samples: dict[str, list[float]] = {}
    adk_metric_pass_counts: dict[str, tuple[int, int]] = {}
    eff_samples: dict[str, list[float]] = {}
    adk_dim_scores: dict[str, dict[str, Any]] = {}

    for es in adk_data.get("eval_sets", []):
        es_id = es["eval_set_id"]
        case_summaries = [_compute_adk_case_score(c) for c in es.get("cases", [])]
        dim_score = (
            round(statistics.mean(cs["normalized_score_0_100"] for cs in case_summaries), 2)
            if case_summaries
            else 0.0
        )
        adk_dim_scores[es_id] = {
            "name": es["name"],
            "score_0_100": dim_score,
            "cases_passed": sum(1 for cs in case_summaries if cs["overall_passed"]),
            "total_cases": len(case_summaries),
            "cases": case_summaries,
        }

        for c in es.get("cases", []):
            for run in c.get("runs", []):
                for m_name, m_obj in (run.get("quality_metrics") or {}).items():
                    status = m_obj.get("status")
                    if status in ("PASSED", "FAILED") and m_obj.get("score") is not None:
                        adk_metric_samples.setdefault(m_name, []).append(float(m_obj["score"]))
                        p, t = adk_metric_pass_counts.get(m_name, (0, 0))
                        adk_metric_pass_counts[m_name] = (p + (1 if status == "PASSED" else 0), t + 1)
                for e_name, e_obj in (run.get("efficiency_metrics") or {}).items():
                    val = e_obj.get("overall_avg_per_turn")
                    if val is not None:
                        eff_samples.setdefault(e_name, []).append(float(val))

    system_a_metrics: dict[str, Any] = {}
    for m_name, vals in adk_metric_samples.items():
        p, t = adk_metric_pass_counts[m_name]
        system_a_metrics[m_name] = {
            "mean_score": round(statistics.mean(vals), 4),
            "min_score": round(min(vals), 4),
            "max_score": round(max(vals), 4),
            "passed_runs": p,
            "total_runs": t,
            "pass_rate": round(p / t, 4) if t else 0.0,
            "status": "AVAILABLE",
        }
    for v_metric in (
        "safety_v1",
        "multi_turn_task_success_v1",
        "multi_turn_trajectory_quality_v1",
        "multi_turn_tool_use_quality_v1",
    ):
        system_a_metrics[v_metric] = {
            "mean_score": None,
            "status": "NOT_APPLICABLE",
            "reason": "Requires Vertex AI Eval SDK (google-cloud-agentplatform, pandas, GCP project/key)",
        }

    system_a_efficiency = {
        e_name: {
            "mean_per_turn": round(statistics.mean(vals), 3),
            "total_across_runs": round(sum(vals), 3),
            "samples": len(vals),
        }
        for e_name, vals in eff_samples.items()
    }

    # SaaS pytest dimensions
    saas_by_dim: dict[str, list[dict[str, Any]]] = {}
    for case in saas_data.get("cases", []):
        saas_by_dim.setdefault(case["dimension"], []).append(case)

    saas_dim_scores: dict[str, dict[str, Any]] = {}
    for dim_key, cases in saas_by_dim.items():
        passed_cnt = sum(1 for c in cases if c["passed"])
        score = round((passed_cnt / len(cases)) * 100.0, 2) if cases else 0.0
        saas_dim_scores[dim_key] = {
            "score_0_100": score,
            "cases_passed": passed_cnt,
            "total_cases": len(cases),
            "total_duration_sec": round(sum(c["duration_sec"] for c in cases), 3),
            "cases": cases,
        }

    # System B: 10 Weighted Categories (0-100)
    def _dim(d: str) -> float:
        if d in adk_dim_scores:
            return adk_dim_scores[d]["score_0_100"]
        if d in saas_dim_scores:
            return saas_dim_scores[d]["score_0_100"]
        return 0.0

    # Response quality from real ADK response metrics + safety guardrails (never inflating NA Vertex metrics)
    resp_metric_scores = []
    for m_key in ("final_response_match_v2", "rubric_based_final_response_quality_v1", "hallucinations_v1"):
        if m_key in system_a_metrics and system_a_metrics[m_key].get("mean_score") is not None:
            resp_metric_scores.append(system_a_metrics[m_key]["mean_score"] * 100.0)
    resp_quality_score = round(statistics.mean(resp_metric_scores), 2) if resp_metric_scores else 0.0

    weighted_categories = [
        {
            "category": "Agent 基础能力",
            "weight": 0.10,
            "source_dimensions": ["dim01_basic_understanding"],
            "raw_score": _dim("dim01_basic_understanding"),
        },
        {
            "category": "Tool Calling",
            "weight": 0.15,
            "source_dimensions": ["dim02_tool_calling"],
            "raw_score": _dim("dim02_tool_calling"),
        },
        {
            "category": "Workflow",
            "weight": 0.15,
            "source_dimensions": [
                "dim03_sequential_workflow",
                "dim04_parallel_workflow",
                "dim05_loop_workflow",
                "dim06_dynamic_graph_workflow",
            ],
            "raw_score": round(
                statistics.mean(
                    [
                        _dim("dim03_sequential_workflow"),
                        _dim("dim04_parallel_workflow"),
                        _dim("dim05_loop_workflow"),
                        _dim("dim06_dynamic_graph_workflow"),
                    ]
                ),
                2,
            ),
        },
        {
            "category": "Multi-Agent",
            "weight": 0.10,
            "source_dimensions": ["dim07_multi_agent"],
            "raw_score": _dim("dim07_multi_agent"),
        },
        {
            "category": "Context Engineering",
            "weight": 0.10,
            "source_dimensions": ["dim08_context_engineering", "dim16_long_context"],
            "raw_score": round(
                statistics.mean(
                    [_dim("dim08_context_engineering"), _dim("dim16_long_context")]
                ),
                2,
            ),
        },
        {
            "category": "Memory / Session",
            "weight": 0.10,
            "source_dimensions": ["dim09_session", "dim10_memory", "dim17_artifacts"],
            "raw_score": round(
                statistics.mean(
                    [_dim("dim09_session"), _dim("dim10_memory"), _dim("dim17_artifacts")]
                ),
                2,
            ),
        },
        {
            "category": "MCP",
            "weight": 0.10,
            "source_dimensions": ["dim11_mcp"],
            "raw_score": _dim("dim11_mcp"),
        },
        {
            "category": "Error Recovery",
            "weight": 0.10,
            "source_dimensions": ["dim12_retry_recovery", "dim13_hitl"],
            "raw_score": round(
                statistics.mean([_dim("dim12_retry_recovery"), _dim("dim13_hitl")]),
                2,
            ),
        },
        {
            "category": "Response Quality",
            "weight": 0.05,
            "source_dimensions": [
                "final_response_match_v2",
                "rubric_based_final_response_quality_v1",
                "hallucinations_v1",
            ],
            "raw_score": resp_quality_score,
        },
        {
            "category": "AG-UI Streaming",
            "weight": 0.05,
            "source_dimensions": ["dim14_agui_sse", "dim15_concurrency", "dim18_security_saas"],
            "raw_score": round(
                statistics.mean(
                    [_dim("dim14_agui_sse"), _dim("dim15_concurrency"), _dim("dim18_security_saas")]
                ),
                2,
            ),
        },
    ]

    overall_composite_score = round(
        sum(cat["raw_score"] * cat["weight"] for cat in weighted_categories),
        2,
    )

    scorecard = {
        "overall_composite_score": overall_composite_score,
        "system_a_adk_native": {
            "quality_metrics": system_a_metrics,
            "efficiency_metrics": system_a_efficiency,
            "eval_sets": adk_dim_scores,
        },
        "system_b_project_composite": {
            "overall_score": overall_composite_score,
            "categories": weighted_categories,
            "all_18_dimensions": {
                "dim01_basic_understanding": _dim("dim01_basic_understanding"),
                "dim02_tool_calling": _dim("dim02_tool_calling"),
                "dim03_sequential_workflow": _dim("dim03_sequential_workflow"),
                "dim04_parallel_workflow": _dim("dim04_parallel_workflow"),
                "dim05_loop_workflow": _dim("dim05_loop_workflow"),
                "dim06_dynamic_graph_workflow": _dim("dim06_dynamic_graph_workflow"),
                "dim07_multi_agent": _dim("dim07_multi_agent"),
                "dim08_context_engineering": _dim("dim08_context_engineering"),
                "dim09_session": _dim("dim09_session"),
                "dim10_memory": _dim("dim10_memory"),
                "dim11_mcp": _dim("dim11_mcp"),
                "dim12_retry_recovery": _dim("dim12_retry_recovery"),
                "dim13_hitl": _dim("dim13_hitl"),
                "dim14_agui_sse": _dim("dim14_agui_sse"),
                "dim15_concurrency": _dim("dim15_concurrency"),
                "dim16_long_context": _dim("dim16_long_context"),
                "dim17_artifacts": _dim("dim17_artifacts"),
                "dim18_safety_guardrails_adk": _dim("dim18_safety_guardrails"),
                "dim18_security_saas": _dim("dim18_security_saas"),
            },
        },
        "saas_integration_details": saas_dim_scores,
    }

    out_path = RESULTS_DIR / "final_scorecard.json"
    out_path.write_text(json.dumps(scorecard, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Overall Composite Score: {overall_composite_score}/100")
    for cat in weighted_categories:
        print(f"  {cat['category']} ({int(cat['weight']*100)}%): {cat['raw_score']}")
    return scorecard


if __name__ == "__main__":
    aggregate_scores()
