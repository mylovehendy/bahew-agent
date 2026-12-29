"""Add PostgreSQL Row-Level Security (RLS) policies, Run Idempotency-Key columns, and TPM index.

Revision ID: 0005_p0_security_rls_idem_quotas
Revises: 0004_native_artifacts_creds
Create Date: 2026-11-29
"""

from __future__ import annotations

from alembic import op

from saas_agent.infra.database import ALL_RLS_TABLES, build_rls_setup_sql

revision = "0005_p0_security_rls_idem_quotas"
down_revision = "0004_native_artifacts_creds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE runs ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(255)"
    )
    op.execute(
        "ALTER TABLE runs ADD COLUMN IF NOT EXISTS idempotency_fingerprint VARCHAR(64)"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'runs' AND column_name = 'app_id'
            ) THEN
                CREATE UNIQUE INDEX IF NOT EXISTS uq_runs_app_user_idempotency_key
                    ON runs (app_id, user_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_usage_records_app_created
                    ON usage_records (app_id, created_at);
            ELSIF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'runs' AND column_name = 'tenant_id'
            ) THEN
                CREATE UNIQUE INDEX IF NOT EXISTS uq_runs_tenant_user_idempotency_key
                    ON runs (tenant_id, user_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_usage_records_tenant_created
                    ON usage_records (tenant_id, created_at);
            END IF;
        END
        $$
        """
    )
    # Apply app RLS policies when schema already uses `apps`; `0006` applies them after renaming.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = 'apps'
            ) THEN
                NULL;
            END IF;
        END
        $$
        """
    )
    bind = op.get_bind()
    has_apps = bind.exec_driver_sql(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='apps')"
    ).scalar()
    if has_apps:
        for stmt in build_rls_setup_sql():
            op.execute(stmt)


def downgrade() -> None:
    for table in ALL_RLS_TABLES:
        op.execute(f"DROP POLICY IF EXISTS app_isolation_policy ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP FUNCTION IF EXISTS saas_check_session_binding_app(VARCHAR)")
    op.execute("DROP FUNCTION IF EXISTS saas_conversation_id_exists(UUID)")
    op.execute("DROP INDEX IF EXISTS idx_usage_records_app_created")
    op.execute("DROP INDEX IF EXISTS uq_runs_app_user_idempotency_key")
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS idempotency_fingerprint")
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS idempotency_key")
