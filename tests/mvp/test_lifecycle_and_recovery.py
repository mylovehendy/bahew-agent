"""Tests for Requirements #1, #2, #5:
- Official Google ADK 2.0 Resumability (`App`, `ResumabilityConfig(is_resumable=True)`, `invocation_id`,
  `Workflow` (`sequential_workflow`) crash recovery without re-running completed nodes)
- Strict AG-UI 1.0 Schema for outcomes:
  - Cancel uses `RUN_FINISHED` with `outcome.type == "cancelled"` (NOT `RUN_ERROR`)
  - Interrupt (both HITL confirmation and `LongRunningFunctionTool`) uses `RUN_FINISHED` with
    `outcome.type == "interrupt"` and `outcome.interrupts` array
  - True execution failure uses `RUN_ERROR`
- Resume API (`POST /v1/runs/{id}/resume`) creates a NEW resumption Run linked via `parent_run_id`
  and AG-UI 1.0 `RunAgentInput.resume` (`ResumeEntry`).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import uuid

from ag_ui.core import EventType
import pytest

from saas_agent.agent_runtime.model_router import DeterministicMockLlm
from saas_agent.domain.models import RunModel, RunStatus, utcnow
from tests.conftest import parse_sse_frames


@pytest.mark.asyncio
async def test_cancel_running_task_emits_agui_1_0_cancelled_outcome(app_client) -> None:
    """Verify cancelling an active Run emits RUN_FINISHED with outcome.type='cancelled' (never RUN_ERROR)."""
    _app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "cancel-t", "name": "Cancel"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "slow-agent", "name": "Slow Agent"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    start_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Start [SLOW_STREAM] generation"},
    )
    assert start_resp.status_code == 202
    run_id = start_resp.json()["id"]

    await asyncio.sleep(0.25)

    cancel_resp = await client.post(f"/v1/runs/{run_id}/cancel", headers=headers)
    assert cancel_resp.status_code == 200

    for _ in range(30):
        r = (await client.get(f"/v1/runs/{run_id}", headers=headers)).json()
        if r["status"] == "cancelled":
            break
        await asyncio.sleep(0.05)

    final_run = (await client.get(f"/v1/runs/{run_id}", headers=headers)).json()
    assert final_run["status"] == "cancelled"

    sse_resp = await client.get(f"/v1/runs/{run_id}/events", headers=headers)
    frames = parse_sse_frames(sse_resp.text)
    event_types = [f["data"]["type"] for f in frames]

    # Must NOT emit RUN_ERROR on cancel; must emit RUN_FINISHED with outcome.type == "cancelled"
    assert EventType.RUN_ERROR.value not in event_types
    terminal_event = frames[-1]["data"]
    assert terminal_event["type"] == EventType.RUN_FINISHED.value
    assert terminal_event["outcome"] == {"type": "cancelled"}


@pytest.mark.asyncio
async def test_hitl_and_lro_interrupt_outcomes_and_new_run_resume(app_client) -> None:
    """Verify HITL confirmation and LongRunningFunctionTool emit AG-UI 1.0 interrupt outcomes and resume via a NEW Run."""
    _app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "hitl-t", "name": "HITL"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "approver-agent",
                "name": "Approver Agent",
                "enabled_tools": [
                    "request_sensitive_action_approval",
                    "start_long_running_export",
                ],
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # --- Part 1: HITL Confirmation Tool ---
    start_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Please execute [CALL_APPROVAL: drop_legacy_table]"},
    )
    assert start_resp.status_code == 202
    original_run_id = start_resp.json()["id"]

    for _ in range(30):
        r = (await client.get(f"/v1/runs/{original_run_id}", headers=headers)).json()
        if r["status"] == "paused":
            break
        await asyncio.sleep(0.05)

    paused_run = (
        await client.get(f"/v1/runs/{original_run_id}", headers=headers)
    ).json()
    assert paused_run["status"] == "paused"
    assert paused_run["adk_invocation_id"] is not None

    # Verify AG-UI 1.0 RUN_FINISHED outcome structure on original paused Run
    paused_sse = await client.get(
        f"/v1/runs/{original_run_id}/events", headers=headers
    )
    paused_frames = parse_sse_frames(paused_sse.text)
    terminal_paused_evt = paused_frames[-1]["data"]
    assert terminal_paused_evt["type"] == EventType.RUN_FINISHED.value
    assert terminal_paused_evt["outcome"]["type"] == "interrupt"
    assert isinstance(terminal_paused_evt["outcome"]["interrupts"], list)
    assert len(terminal_paused_evt["outcome"]["interrupts"]) == 1
    interrupt_obj = terminal_paused_evt["outcome"]["interrupts"][0]
    assert interrupt_obj["reason"] == "confirmation"
    interrupt_id = interrupt_obj["id"]

    # Resume via POST /v1/runs/{original_run_id}/resume -> must create a NEW Run with parent_run_id
    resume_resp = await client.post(
        f"/v1/runs/{original_run_id}/resume",
        headers=headers,
        json={
            "interrupt_id": interrupt_id,
            "confirmed": True,
            "payload": {"approved_by": "security-lead"},
        },
    )
    assert resume_resp.status_code == 200
    resumed_run_data = resume_resp.json()
    new_run_id = resumed_run_data["id"]
    assert new_run_id != original_run_id
    assert resumed_run_data["parent_run_id"] == original_run_id

    for _ in range(40):
        r = (await client.get(f"/v1/runs/{new_run_id}", headers=headers)).json()
        if r["status"] == "completed":
            break
        await asyncio.sleep(0.05)

    completed_new_run = (
        await client.get(f"/v1/runs/{new_run_id}", headers=headers)
    ).json()
    assert completed_new_run["status"] == "completed"
    assert completed_new_run["parent_run_id"] == original_run_id

    # Verify the new Run's stream starts at seq=1 with RUN_STARTED carrying parentRunId
    new_run_sse = await client.get(
        f"/v1/runs/{new_run_id}/events", headers=headers
    )
    new_run_frames = parse_sse_frames(new_run_sse.text)
    assert new_run_frames[0]["id"] == 1
    assert new_run_frames[0]["data"]["type"] == EventType.RUN_STARTED.value
    assert new_run_frames[0]["data"]["parentRunId"] == original_run_id
    assert new_run_frames[-1]["data"]["type"] == EventType.RUN_FINISHED.value

    # --- Part 2: Long-Running Tool (LongRunningFunctionTool) ---
    conv2 = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()
    lro_start = await client.post(
        f"/v1/conversations/{conv2['id']}/runs",
        headers=headers,
        json={"message": "Export dataset [CALL_LRO: billing_2026]"},
    )
    lro_run_id = lro_start.json()["id"]

    for _ in range(30):
        r = (await client.get(f"/v1/runs/{lro_run_id}", headers=headers)).json()
        if r["status"] == "paused":
            break
        await asyncio.sleep(0.05)

    lro_paused = (await client.get(f"/v1/runs/{lro_run_id}", headers=headers)).json()
    assert lro_paused["status"] == "paused"
    assert lro_paused["interrupt_payload"]["type"] == "interrupt"
    lro_int = lro_paused["interrupt_payload"]["interrupts"][0]
    assert lro_int["reason"] == "long_running_tool"

    # Resume LongRunningFunctionTool with final job completion payload
    lro_resume = await client.post(
        f"/v1/runs/{lro_run_id}/resume",
        headers=headers,
        json={
            "interrupt_id": lro_int["id"],
            "confirmed": True,
            "payload": {"status": "completed", "download_url": "s3://exports/billing_2026.parquet"},
        },
    )
    assert lro_resume.status_code == 200
    lro_new_run_id = lro_resume.json()["id"]
    assert lro_new_run_id != lro_run_id

    for _ in range(40):
        r = (await client.get(f"/v1/runs/{lro_new_run_id}", headers=headers)).json()
        if r["status"] == "completed":
            break
        await asyncio.sleep(0.05)

    assert (
        await client.get(f"/v1/runs/{lro_new_run_id}", headers=headers)
    ).json()["status"] == "completed"


@pytest.mark.asyncio
async def test_adk_sequential_workflow_crash_and_invocation_id_resumability(
    app_client,
) -> None:
    """Verify Requirement #1:
    - Multi-agent ADK 2.0 `Workflow` (`sequential_workflow`) wrapped in `App(..., resumability_config=ResumabilityConfig(is_resumable=True))`
    - Step 1 (`planner`) completes and persists its ADK event checkpoint + `invocation_id`;
      Step 2 (`synthesizer`) crashes mid-run.
    - Resuming via ADK `Runner.run_async(..., invocation_id=...)` restores Step 1's completion state,
      does NOT re-run Step 1 (`planner` count stays 1), and finishes Step 2 (`synthesizer`).
    """
    _app, client = app_client

    DeterministicMockLlm.workflow_step_counts.clear()
    DeterministicMockLlm.simulate_step2_crash = True

    t = (
        await client.post("/v1/apps", json={"slug": "adk-resume-t", "name": "ADKResume"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={
                "slug": "seq-pipeline",
                "name": "Sequential Pipeline",
                "template_type": "sequential_workflow",
            },
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    # 1. Start workflow run that succeeds in Step 1 (planner) and crashes in Step 2 (synthesizer)
    start_resp = await client.post(
        f"/v1/conversations/{conv['id']}/runs",
        headers=headers,
        json={"message": "Execute [WORKFLOW_CRASH_STEP2] pipeline"},
    )
    crashed_run_id = start_resp.json()["id"]

    for _ in range(30):
        r = (await client.get(f"/v1/runs/{crashed_run_id}", headers=headers)).json()
        if r["status"] == "failed":
            break
        await asyncio.sleep(0.05)

    failed_run = (
        await client.get(f"/v1/runs/{crashed_run_id}", headers=headers)
    ).json()
    assert failed_run["status"] == "failed"
    assert failed_run["adk_invocation_id"] is not None
    assert DeterministicMockLlm.workflow_step_counts.get("planner") == 1
    assert DeterministicMockLlm.workflow_step_counts.get("synthesizer") == 1

    # 2. Resume the crashed workflow invocation via POST /v1/runs/{crashed_run_id}/resume
    resume_resp = await client.post(
        f"/v1/runs/{crashed_run_id}/resume",
        headers=headers,
        json={},
    )
    assert resume_resp.status_code == 200
    recovery_run_id = resume_resp.json()["id"]
    assert recovery_run_id != crashed_run_id
    assert resume_resp.json()["parent_run_id"] == crashed_run_id
    assert resume_resp.json()["adk_invocation_id"] == failed_run["adk_invocation_id"]

    for _ in range(40):
        r = (await client.get(f"/v1/runs/{recovery_run_id}", headers=headers)).json()
        if r["status"] == "completed":
            break
        await asyncio.sleep(0.05)

    recovered_run = (
        await client.get(f"/v1/runs/{recovery_run_id}", headers=headers)
    ).json()
    assert recovered_run["status"] == "completed"

    # CRITICAL PROOF of official ADK Resumability:
    # Step 1 (planner) was NOT re-executed (count remains 1), while Step 2 (synthesizer) ran and succeeded!
    assert DeterministicMockLlm.workflow_step_counts.get("planner") == 1
    assert DeterministicMockLlm.workflow_step_counts.get("synthesizer") == 2


@pytest.mark.asyncio
async def test_worker_crash_expired_lease_recovery(app_client) -> None:
    """Verify WorkerRecoveryManager detects expired worker leases and converges unrecoverable orphan Runs to RUN_ERROR."""
    app, client = app_client

    t = (
        await client.post("/v1/apps", json={"slug": "crash-t", "name": "Crash"})
    ).json()
    headers = {"Authorization": f"Bearer {t['access_token']}"}
    agent = (
        await client.post(
            "/v1/agents",
            headers=headers,
            json={"slug": "crash-agent", "name": "Crash Agent"},
        )
    ).json()
    conv = (
        await client.post(
            "/v1/conversations",
            headers=headers,
            json={"agent_id": agent["id"]},
        )
    ).json()

    db_manager = app.state.db_manager
    orphan_run_id = uuid.uuid4()
    async with db_manager.session(app_id=uuid.UUID(t["app_id"])) as db_session:
        orphan = RunModel(
            id=orphan_run_id,
            app_id=uuid.UUID(t["app_id"]),
            user_id=uuid.UUID(t["default_user_id"]),
            conversation_id=uuid.UUID(conv["id"]),
            agent_id=uuid.UUID(agent["id"]),
            adk_session_id=conv["active_adk_session_id"],
            status=RunStatus.RUNNING.value,
            worker_id="dead-worker-99",
            lease_expires_at=utcnow() - timedelta(seconds=30),
            checkpoint_seq=4,
            last_event_seq=4,
            input_payload={"threadId": conv["id"], "runId": str(orphan_run_id)},
            auto_resume_on_crash=False,
        )
        db_session.add(orphan)

    recovery_manager = app.state.recovery_manager
    recovered = await recovery_manager.sweep_expired_runs()
    assert orphan_run_id in recovered

    run_status = (
        await client.get(f"/v1/runs/{orphan_run_id}", headers=headers)
    ).json()
    assert run_status["status"] == "failed"
    assert run_status["error_code"] == "WORKER_CRASHED"
    assert run_status["last_event_seq"] == 5

    history = (
        await client.get(
            f"/v1/runs/{orphan_run_id}/events/history?after_seq=4",
            headers=headers,
        )
    ).json()
    assert len(history) == 1
    assert history[0]["seq"] == 5
    assert history[0]["event_type"] == EventType.RUN_ERROR.value
    assert history[0]["payload"]["code"] == "WORKER_CRASHED"
