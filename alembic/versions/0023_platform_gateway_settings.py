"""Add platform_gateway_settings table with system-only RLS grants.

Revision ID: 0023_platform_gateway_settings
Revises: 0022_media_gw_adapter_cfg
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from saas_agent.infra.database import build_rls_setup_sql

revision = "0023_platform_gateway_settings"
down_revision = "0022_media_gw_adapter_cfg"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.platform_gateway_settings (
            setting_key VARCHAR(64) PRIMARY KEY,
            category VARCHAR(32) NOT NULL,
            is_secret BOOLEAN NOT NULL DEFAULT FALSE,
            value_json JSONB,
            encrypted_value TEXT,
            updated_by_user_id UUID REFERENCES public.platform_users(id) ON DELETE SET NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_platform_gateway_settings_category "
        "ON public.platform_gateway_settings (category)"
    )
    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.drop_index(
        "ix_platform_gateway_settings_category",
        table_name="platform_gateway_settings",
    )
    op.drop_table("platform_gateway_settings")
