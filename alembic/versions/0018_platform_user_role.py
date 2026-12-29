"""Add role column to platform_users for superadmin support.

Revision ID: 0018_platform_user_role
Revises: 0017_media_gen_and_credits
Create Date: 2026-12-04
"""

from __future__ import annotations

from alembic import op

revision = "0018_platform_user_role"
down_revision = "0017_media_gen_and_credits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS role VARCHAR(32) NOT NULL DEFAULT 'developer'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE platform_users DROP COLUMN IF EXISTS role")
