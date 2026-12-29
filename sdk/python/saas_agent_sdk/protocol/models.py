"""Platform status enums and helpers matching server REST contracts."""

from __future__ import annotations

from enum import Enum


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"


def normalize_run_status(value: str) -> RunStatus:
    lowered = value.lower()
    for member in RunStatus:
        if member.value == lowered:
            return member
    return RunStatus.FAILED


def is_run_status_terminal(status: str) -> bool:
    s = normalize_run_status(status)
    return s in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED)


def is_run_status_active(status: str) -> bool:
    s = normalize_run_status(status)
    return s in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.CANCELLING)
