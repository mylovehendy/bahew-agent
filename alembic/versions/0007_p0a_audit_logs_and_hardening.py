"""Add audit_logs.created_at timestamp and index for P0-A observability hardening.

Revision ID: 0007_p0a_audit_logs_hardening
Revises: 0006_rename_tenants_to_apps
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op

revision = "0007_p0a_audit_logs_hardening"
down_revision = "0006_rename_tenants_to_apps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now()"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_app_created ON audit_logs (app_id, created_at)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_audit_logs_app_created")
    op.execute("ALTER TABLE audit_logs DROP COLUMN IF EXISTS created_at")
