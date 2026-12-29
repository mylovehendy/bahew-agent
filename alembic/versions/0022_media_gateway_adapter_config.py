"""Add declarative adapter_config JSONB column to media_gateway_bindings.

Revision ID: 0022_media_gw_adapter_cfg
Revises: 0021_app_scoped_media_gw
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op

revision = "0022_media_gw_adapter_cfg"
down_revision = "0021_app_scoped_media_gw"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'media_gateway_bindings'
                  AND column_name = 'adapter_config'
            ) THEN
                ALTER TABLE public.media_gateway_bindings
                    ADD COLUMN adapter_config JSONB NOT NULL DEFAULT '{}'::jsonb;
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    op.drop_column("media_gateway_bindings", "adapter_config")
