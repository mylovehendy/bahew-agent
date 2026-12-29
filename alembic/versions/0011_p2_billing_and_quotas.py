"""Add plans, subscriptions, credit_wallets, and credit_ledger for P2 billing and quotas.

Revision ID: 0011_p2_billing_and_quotas
Revises: 0010_p1_kbs_files_webhooks
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op
from saas_agent.domain.models import BusinessBase
from saas_agent.infra.database import build_rls_setup_sql

revision = "0011_p2_billing_and_quotas"
down_revision = "0010_p1_kbs_files_webhooks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.create_all(bind=bind)
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS credit_ledger")
    op.execute("DROP TABLE IF EXISTS credit_wallets")
    op.execute("DROP TABLE IF EXISTS subscriptions")
    op.execute("DROP TABLE IF EXISTS plans")
