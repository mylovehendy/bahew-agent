"""Add Outbox Pattern columns and ADK Resumability columns.

Revision ID: 0002_outbox_resumability_auth
Revises: 0001_initial_schema
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op

revision = "0002_outbox_resumability_auth"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = 'tenant_api_keys'
            ) THEN
                ALTER TABLE tenant_api_keys
                ADD COLUMN IF NOT EXISTS allowed_impersonation_user_ids JSONB NOT NULL DEFAULT '[]'::jsonb;
            END IF;
        END
        $$
        """
    )
    op.execute(
        "ALTER TABLE runs ADD COLUMN IF NOT EXISTS parent_run_id UUID REFERENCES runs(id) ON DELETE SET NULL"
    )
    op.execute(
        "ALTER TABLE runs ADD COLUMN IF NOT EXISTS resumed_by_run_id UUID"
    )
    op.execute(
        "ALTER TABLE runs ADD COLUMN IF NOT EXISTS adk_invocation_id VARCHAR(128)"
    )
    op.execute(
        "ALTER TABLE run_events ADD COLUMN IF NOT EXISTS outbox_published BOOLEAN NOT NULL DEFAULT FALSE"
    )
    op.execute(
        "ALTER TABLE run_events ADD COLUMN IF NOT EXISTS outbox_published_at TIMESTAMPTZ"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE run_events DROP COLUMN IF EXISTS outbox_published_at")
    op.execute("ALTER TABLE run_events DROP COLUMN IF EXISTS outbox_published")
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS resumed_by_run_id")
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS parent_run_id")
