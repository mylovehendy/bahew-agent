"""Add agent_routines table for unattended scheduled agent runs with RLS.

Revision ID: 0019_agent_routines
Revises: 0018_platform_user_role
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import op
from saas_agent.infra.database import build_rls_setup_sql

revision = "0019_agent_routines"
down_revision = "0018_platform_user_role"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_routines (
            id UUID PRIMARY KEY,
            app_id UUID NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
            user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
            conversation_id UUID REFERENCES conversations(id) ON DELETE SET NULL,
            name VARCHAR(160) NOT NULL,
            description TEXT,
            prompt TEXT NOT NULL,
            cron_expression VARCHAR(128) NOT NULL,
            timezone VARCHAR(64) NOT NULL DEFAULT 'UTC',
            status VARCHAR(32) NOT NULL DEFAULT 'active',
            allowed_secret_keys JSONB NOT NULL DEFAULT '[]'::jsonb,
            config_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            next_run_at TIMESTAMPTZ,
            last_run_at TIMESTAMPTZ,
            last_run_id UUID,
            last_status VARCHAR(32),
            last_error TEXT,
            run_count INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_routines_app_id ON agent_routines (app_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_routines_user_id ON agent_routines (user_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_routines_agent_id ON agent_routines (agent_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_routines_status ON agent_routines (status)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_agent_routines_next_run_at ON agent_routines (next_run_at)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_routines_due ON agent_routines (status, next_run_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_routines_app_user ON agent_routines (app_id, user_id, created_at)"
    )
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS agent_routines CASCADE")
