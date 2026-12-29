"""Add sandboxes table and PostgreSQL RLS policies.

Revision ID: 0012_sandbox_lifecycle_and_rls
Revises: 0011_p2_billing_and_quotas
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op
from saas_agent.domain.models import BusinessBase
from saas_agent.infra.database import build_rls_setup_sql

revision = "0012_sandbox_lifecycle_and_rls"
down_revision = "0011_p2_billing_and_quotas"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.create_all(bind=bind)
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS sandboxes")
