"""Add agent_versions, agent_app_bindings, tool_registrations, and agents publish columns for P0-C.

Revision ID: 0009_p0c_entities_and_tools
Revises: 0008_p0b_dual_auth_and_apps
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op
from saas_agent.domain.models import BusinessBase
from saas_agent.infra.database import build_rls_setup_sql

revision = "0009_p0c_entities_and_tools"
down_revision = "0008_p0b_dual_auth_and_apps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.create_all(bind=bind)
    op.execute(
        "ALTER TABLE agents ADD COLUMN IF NOT EXISTS publish_status VARCHAR(32) NOT NULL DEFAULT 'published'"
    )
    op.execute(
        "ALTER TABLE agents ADD COLUMN IF NOT EXISTS published_version INTEGER"
    )
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS tool_registrations")
    op.execute("DROP TABLE IF EXISTS agent_app_bindings")
    op.execute("DROP TABLE IF EXISTS agent_versions")
    op.execute("ALTER TABLE agents DROP COLUMN IF EXISTS published_version")
    op.execute("ALTER TABLE agents DROP COLUMN IF EXISTS publish_status")
