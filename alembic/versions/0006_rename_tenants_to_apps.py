"""Rename Tenant entities/columns to App (`apps`, `app_id`, `app_api_keys`, `app_credentials`) and simplify User/API Key schema.

Revision ID: 0006_rename_tenants_to_apps
Revises: 0005_p0_security_rls_idem_quotas
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op

from saas_agent.infra.database import APP_ID_RLS_TABLES, build_rls_setup_sql

revision = "0006_rename_tenants_to_apps"
down_revision = "0005_p0_security_rls_idem_quotas"
branch_labels = None
depends_on = None


_OLD_TABLES_WITH_TENANT_ID = (
    "users",
    "tenant_api_keys",
    "agents",
    "conversations",
    "adk_session_bindings",
    "runs",
    "run_events",
    "memories",
    "tenant_credentials",
    "usage_records",
    "audit_logs",
    "adk_artifacts",
    "adk_tool_credentials",
)


def upgrade() -> None:
    bind = op.get_bind()
    has_tenants = bool(
        bind.exec_driver_sql(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='tenants')"
        ).scalar()
    )

    if has_tenants:
        # 1. Drop old tenant RLS policies and helper function
        op.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON tenants")
        for table in _OLD_TABLES_WITH_TENANT_ID:
            op.execute(f"DROP POLICY IF EXISTS tenant_isolation_policy ON {table}")
        op.execute("DROP FUNCTION IF EXISTS saas_check_session_binding_tenant(VARCHAR)")

        # 2. Rename core tables
        op.execute("ALTER TABLE tenants RENAME TO apps")
        op.execute("ALTER TABLE tenant_api_keys RENAME TO app_api_keys")
        op.execute("ALTER TABLE tenant_credentials RENAME TO app_credentials")

        # 3. Rename tenant_id -> app_id across all child tables
        for table in APP_ID_RLS_TABLES:
            op.execute(
                f"""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema='public' AND table_name='{table}' AND column_name='tenant_id'
                    ) THEN
                        ALTER TABLE {table} RENAME COLUMN tenant_id TO app_id;
                    END IF;
                END
                $$
                """
            )

        # 4. Drop B2B role & impersonation allowlist columns
        op.execute("ALTER TABLE users DROP COLUMN IF EXISTS role")
        op.execute(
            "ALTER TABLE app_api_keys DROP COLUMN IF EXISTS allowed_impersonation_user_ids"
        )

        # 5. Rename constraints/indexes if present
        for old_name, new_name in (
            ("uq_users_tenant_external_sub", "uq_users_app_external_sub"),
            ("uq_agents_tenant_slug", "uq_agents_app_slug"),
            ("idx_conversations_tenant_user_created", "idx_conversations_app_user_created"),
            ("idx_adk_bindings_tenant_conv_status", "idx_adk_bindings_app_conv_status"),
            ("idx_runs_tenant_conv_created", "idx_runs_app_conv_created"),
            ("uq_runs_tenant_user_idempotency_key", "uq_runs_app_user_idempotency_key"),
            ("uq_memories_tenant_user_hash", "uq_memories_app_user_hash"),
            ("idx_memories_tenant_user", "idx_memories_app_user"),
            ("uq_tenant_credentials_provider", "uq_app_credentials_provider"),
            ("idx_usage_records_tenant_created", "idx_usage_records_app_created"),
        ):
            op.execute(
                f"""
                DO $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM pg_class WHERE relname = '{old_name}') THEN
                        ALTER INDEX {old_name} RENAME TO {new_name};
                    END IF;
                END
                $$
                """
            )

    # Ensure idempotency/usage indexes and app RLS policies exist in all cases
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_runs_app_user_idempotency_key "
        "ON runs (app_id, user_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_usage_records_app_created "
        "ON usage_records (app_id, created_at)"
    )
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    pass
