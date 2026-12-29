"""Add P0 performance and recovery indexes for runs and webhook_deliveries.

Revision ID: 0027_p0_perf_recovery_indexes
Revises: 0026_media_gateway_failover
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0027_p0_perf_recovery_indexes"
down_revision = "0026_media_gateway_failover"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_runs_app_created ON runs (app_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_runs_queued_created "
        "ON runs (created_at) WHERE status = 'queued'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_pending_retry "
        "ON webhook_deliveries (next_retry_at, created_at) WHERE status = 'pending'"
    )
    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_webhook_deliveries_pending_retry")
    op.execute("DROP INDEX IF EXISTS idx_runs_queued_created")
    op.execute("DROP INDEX IF EXISTS idx_runs_app_created")
