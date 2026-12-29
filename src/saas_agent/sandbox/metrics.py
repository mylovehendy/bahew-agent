"""Prometheus metrics for SaaS Sandbox Manager."""

from __future__ import annotations

from prometheus_client import Counter, Gauge

SANDBOX_ACTIVE_GAUGE = Gauge(
    "saas_agent_sandboxes_active",
    "Current number of active managed sandboxes in this worker process",
    ["backend"],
)
SANDBOX_EXECUTIONS_COUNTER = Counter(
    "saas_agent_sandbox_executions_total",
    "Total number of sandbox tool operations executed",
    ["app_id", "backend", "tool_name", "status"],
)
SANDBOX_RECOVERIES_COUNTER = Counter(
    "saas_agent_sandbox_recoveries_total",
    "Total number of sandbox automatic recoveries after expiration or failure",
    ["app_id", "backend"],
)
