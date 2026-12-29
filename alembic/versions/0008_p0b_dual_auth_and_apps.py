"""Add platform_users, refresh_tokens, and apps.owner_user_id for P0-B dual authentication.

Revision ID: 0008_p0b_dual_auth_and_apps
Revises: 0007_p0a_audit_logs_hardening
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op
from saas_agent.domain.models import BusinessBase
from saas_agent.infra.database import RLS_APP_ROLE

revision = "0008_p0b_dual_auth_and_apps"
down_revision = "0007_p0a_audit_logs_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.create_all(bind=bind)
    op.execute(
        "ALTER TABLE apps ADD COLUMN IF NOT EXISTS owner_user_id UUID REFERENCES platform_users(id) ON DELETE SET NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_apps_owner_user_id ON apps (owner_user_id)"
    )
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {RLS_APP_ROLE}"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_apps_owner_user_id")
    op.execute("ALTER TABLE apps DROP COLUMN IF EXISTS owner_user_id")
    op.execute("DROP TABLE IF EXISTS refresh_tokens")
    op.execute("DROP TABLE IF EXISTS platform_users")
