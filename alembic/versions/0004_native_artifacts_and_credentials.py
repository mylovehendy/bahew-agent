"""Add adk_artifacts and adk_tool_credentials tables for native ADK services.

Revision ID: 0004_native_artifacts_creds
Revises: 0003_agent_plugins
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op
from saas_agent.domain.models import BusinessBase

revision = "0004_native_artifacts_creds"
down_revision = "0003_agent_plugins"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.create_all(bind=bind)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS adk_tool_credentials")
    op.execute("DROP TABLE IF EXISTS adk_artifacts")
