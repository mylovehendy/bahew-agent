"""Re-sync RLS policies, saas_app_rls grants, and default table/sequence privileges.

Revision ID: 0020_rls_grants_and_defaults
Revises: 0019_agent_routines
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op
from saas_agent.infra.database import build_rls_setup_sql

revision = "0020_rls_grants_and_defaults"
down_revision = "0019_agent_routines"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    # Idempotent privilege/RLS synchronization migration; nothing to drop on downgrade.
    pass
