"""Relax app_credentials unique index and add name, priority, model_map for LLM multi-gateway failover.

Revision ID: 0031_llm_gateway_failover
Revises: 0030_payment_orders_and_events
Create Date: 2026-12-31
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0031_llm_gateway_failover"
down_revision = "0030_payment_orders_and_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE public.app_credentials ADD COLUMN IF NOT EXISTS name VARCHAR(80)")
    op.execute(
        "ALTER TABLE public.app_credentials "
        "ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 100"
    )
    op.execute(
        "ALTER TABLE public.app_credentials "
        "ADD COLUMN IF NOT EXISTS model_map JSONB NOT NULL DEFAULT '{}'::jsonb"
    )
    op.execute(
        "ALTER TABLE public.app_credentials "
        "DROP CONSTRAINT IF EXISTS uq_app_credentials_provider"
    )
    op.execute("DROP INDEX IF EXISTS public.uq_app_credentials_provider")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_app_credentials_provider_v2 "
        "ON public.app_credentials ("
        "app_id, provider, COALESCE(api_base, ''), COALESCE(name, '')"
        ")"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_app_credentials_app_provider_priority "
        "ON public.app_credentials (app_id, provider, priority, created_at)"
    )
    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS public.idx_app_credentials_app_provider_priority")
    op.execute("DROP INDEX IF EXISTS public.uq_app_credentials_provider_v2")
    op.execute(
        "ALTER TABLE public.app_credentials "
        "ADD CONSTRAINT uq_app_credentials_provider UNIQUE (app_id, provider)"
    )
    op.execute("ALTER TABLE public.app_credentials DROP COLUMN IF EXISTS model_map")
    op.execute("ALTER TABLE public.app_credentials DROP COLUMN IF EXISTS priority")
    op.execute("ALTER TABLE public.app_credentials DROP COLUMN IF EXISTS name")
