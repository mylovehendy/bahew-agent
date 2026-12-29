"""Add developer-level subscriptions, plan quota columns, sandbox metering, and normalized default plans.

Revision ID: 0029_dev_plans_and_metering
Revises: 0028_dev_wallets_trial_policy
Create Date: 2026-12-28
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0029_dev_plans_and_metering"
down_revision = "0028_dev_wallets_trial_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Plan quota & retention columns (0 = unlimited / global default)
    op.execute(
        "ALTER TABLE plans ADD COLUMN IF NOT EXISTS max_apps INTEGER NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE plans ADD COLUMN IF NOT EXISTS monthly_run_limit INTEGER NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE plans ADD COLUMN IF NOT EXISTS retention_days INTEGER NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE plans ADD COLUMN IF NOT EXISTS sandbox_minutes_monthly INTEGER NOT NULL DEFAULT 0"
    )

    # 2. Developer-level subscriptions table
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS developer_subscriptions (
            id UUID PRIMARY KEY,
            platform_user_id UUID NOT NULL UNIQUE REFERENCES platform_users(id) ON DELETE CASCADE,
            plan_id UUID NOT NULL REFERENCES plans(id) ON DELETE RESTRICT,
            status VARCHAR(32) NOT NULL DEFAULT 'active',
            current_period_start TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            current_period_end TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_developer_subscriptions_platform_user_id "
        "ON developer_subscriptions (platform_user_id)"
    )

    # 3. Sandbox BYOK & billing/metering columns
    op.execute(
        "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS used_byok BOOLEAN NOT NULL DEFAULT FALSE"
    )
    op.execute(
        "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS metered_seconds INTEGER NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS cost_usd_micros BIGINT NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS billed_at TIMESTAMPTZ"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_sandboxes_app_created "
        "ON sandboxes (app_id, created_at)"
    )

    # 4. Normalize legacy subsidizing seeded plans (preserve custom-edited plans)
    op.execute("SELECT set_config('app.rls_bypass', '1', true)")
    op.execute(
        """
        UPDATE plans
           SET monthly_credits_micros = 0,
               rpm_limit = 60,
               tpm_limit = 200000,
               max_concurrent_runs = 10,
               storage_quota_bytes = 524288000,
               monthly_token_limit = 0,
               max_apps = 0,
               monthly_run_limit = 0,
               retention_days = 0,
               sandbox_minutes_monthly = 0,
               features = '{"webhooks": true, "knowledge_rag": true, "sandbox": true, "routines": true, "live_voice": true, "custom_oidc": true}'::jsonb
         WHERE slug = 'free' AND monthly_credits_micros = 5000000
        """
    )
    op.execute(
        """
        UPDATE plans
           SET monthly_credits_micros = 10000000,
               storage_quota_bytes = 5368709120,
               monthly_token_limit = 0,
               retention_days = 180,
               features = '{"webhooks": true, "knowledge_rag": true, "sandbox": true, "routines": true, "live_voice": true, "custom_oidc": true, "cross_app_agents": true}'::jsonb
         WHERE slug = 'pro' AND monthly_credits_micros = 50000000
        """
    )
    op.execute(
        """
        UPDATE plans
           SET monthly_credits_micros = 60000000,
               retention_days = 365,
               features = '{"webhooks": true, "knowledge_rag": true, "sandbox": true, "routines": true, "live_voice": true, "custom_oidc": true, "cross_app_agents": true, "sla": true}'::jsonb
         WHERE slug = 'enterprise' AND monthly_credits_micros = 500000000
        """
    )
    op.execute(
        """
        INSERT INTO plans (
            id, slug, name, description,
            price_cents_monthly, monthly_credits_micros,
            rpm_limit, tpm_limit, max_concurrent_runs,
            storage_quota_bytes, monthly_token_limit,
            max_apps, monthly_run_limit, retention_days, sandbox_minutes_monthly,
            features, is_active, created_at
        )
        SELECT
            gen_random_uuid(),
            'indie',
            'Indie Plan',
            'Solo developer & early production apps',
            1900,
            4000000,
            120,
            500000,
            15,
            1073741824,
            0,
            0,
            0,
            90,
            0,
            '{"webhooks": true, "knowledge_rag": true, "sandbox": true, "routines": true, "live_voice": true, "custom_oidc": true}'::jsonb,
            TRUE,
            NOW()
        WHERE NOT EXISTS (SELECT 1 FROM plans WHERE slug = 'indie')
        """
    )

    # 5. Backfill developer_subscriptions from highest-price active app subscription per developer
    op.execute(
        """
        INSERT INTO developer_subscriptions (
            id, platform_user_id, plan_id, status,
            current_period_start, current_period_end, created_at, updated_at
        )
        SELECT DISTINCT ON (a.owner_user_id)
            gen_random_uuid(),
            a.owner_user_id,
            s.plan_id,
            s.status,
            s.current_period_start,
            s.current_period_end,
            s.created_at,
            s.updated_at
        FROM subscriptions s
        JOIN apps a ON a.id = s.app_id
        JOIN plans p ON p.id = s.plan_id
        WHERE a.owner_user_id IS NOT NULL
          AND a.status != 'deleted'
          AND s.status = 'active'
          AND NOT EXISTS (
              SELECT 1 FROM developer_subscriptions ds
              WHERE ds.platform_user_id = a.owner_user_id
          )
        ORDER BY a.owner_user_id, p.price_cents_monthly DESC, s.updated_at DESC
        """
    )

    # 6. Apply RLS policies and grants for saas_app_rls
    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_sandboxes_app_created")
    op.execute("ALTER TABLE sandboxes DROP COLUMN IF EXISTS billed_at")
    op.execute("ALTER TABLE sandboxes DROP COLUMN IF EXISTS cost_usd_micros")
    op.execute("ALTER TABLE sandboxes DROP COLUMN IF EXISTS metered_seconds")
    op.execute("ALTER TABLE sandboxes DROP COLUMN IF EXISTS used_byok")
    op.execute("DROP TABLE IF EXISTS developer_subscriptions")
    op.execute("ALTER TABLE plans DROP COLUMN IF EXISTS sandbox_minutes_monthly")
    op.execute("ALTER TABLE plans DROP COLUMN IF EXISTS retention_days")
    op.execute("ALTER TABLE plans DROP COLUMN IF EXISTS monthly_run_limit")
    op.execute("ALTER TABLE plans DROP COLUMN IF EXISTS max_apps")
