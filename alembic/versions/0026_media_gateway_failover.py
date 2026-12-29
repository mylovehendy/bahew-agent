"""Relax media_gateway_bindings unique indexes to support multi-gateway failover.

Revision ID: 0026_media_gateway_failover
Revises: 0025_kb_doc_visibility_acl
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0026_media_gateway_failover"
down_revision = "0025_kb_doc_visibility_acl"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS public.uq_media_gateway_bindings_global")
    op.execute("DROP INDEX IF EXISTS public.uq_media_gateway_bindings_app")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_global_v2 "
        "ON public.media_gateway_bindings ("
        "model_key, gateway_provider, upstream_model_name, "
        "COALESCE(api_base, ''), COALESCE(credential_provider, '')"
        ") WHERE app_id IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_app_v2 "
        "ON public.media_gateway_bindings ("
        "app_id, model_key, gateway_provider, upstream_model_name, "
        "COALESCE(api_base, ''), COALESCE(credential_provider, '')"
        ") WHERE app_id IS NOT NULL"
    )
    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS public.uq_media_gateway_bindings_global_v2")
    op.execute("DROP INDEX IF EXISTS public.uq_media_gateway_bindings_app_v2")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_global "
        "ON public.media_gateway_bindings (model_key, gateway_provider, upstream_model_name) "
        "WHERE app_id IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_app "
        "ON public.media_gateway_bindings (app_id, model_key, gateway_provider, upstream_model_name) "
        "WHERE app_id IS NOT NULL"
    )
