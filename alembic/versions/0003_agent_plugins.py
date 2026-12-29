"""Add plugins column to agents table for native ADK App plugins.

Revision ID: 0003_agent_plugins
Revises: 0002_outbox_resumability_auth
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op

revision = "0003_agent_plugins"
down_revision = "0002_outbox_resumability_auth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE agents ADD COLUMN IF NOT EXISTS plugins JSONB NOT NULL DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE agents DROP COLUMN IF EXISTS plugins")
