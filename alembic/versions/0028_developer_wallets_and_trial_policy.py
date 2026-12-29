"""Add developer-level shared credit wallets, ledger, and registration anti-abuse columns.

Revision ID: 0028_dev_wallets_trial_policy
Revises: 0027_p0_perf_recovery_indexes
Create Date: 2026-12-28
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0028_dev_wallets_trial_policy"
down_revision = "0027_p0_perf_recovery_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS canonical_email VARCHAR(255)"
    )
    op.execute(
        "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS trial_credit_claimed_at TIMESTAMPTZ"
    )
    op.execute(
        "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS register_ip VARCHAR(64)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_platform_users_canonical_email "
        "ON platform_users (canonical_email)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_platform_users_register_ip "
        "ON platform_users (register_ip)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS developer_credit_wallets (
            id UUID PRIMARY KEY,
            platform_user_id UUID NOT NULL UNIQUE REFERENCES platform_users(id) ON DELETE CASCADE,
            balance_micros BIGINT NOT NULL DEFAULT 0,
            trial_balance_micros BIGINT NOT NULL DEFAULT 0,
            trial_expires_at TIMESTAMPTZ,
            has_paid_topup BOOLEAN NOT NULL DEFAULT FALSE,
            currency VARCHAR(16) NOT NULL DEFAULT 'USD_MICROS',
            enforce_balance BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_developer_credit_wallets_platform_user_id "
        "ON developer_credit_wallets (platform_user_id)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS developer_credit_ledger (
            id UUID PRIMARY KEY,
            platform_user_id UUID NOT NULL REFERENCES platform_users(id) ON DELETE CASCADE,
            wallet_id UUID NOT NULL REFERENCES developer_credit_wallets(id) ON DELETE CASCADE,
            app_id UUID REFERENCES apps(id) ON DELETE SET NULL,
            entry_type VARCHAR(32) NOT NULL,
            amount_micros BIGINT NOT NULL,
            balance_after_micros BIGINT NOT NULL,
            reference_type VARCHAR(32),
            reference_id VARCHAR(128),
            description TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_developer_credit_ledger_platform_user_id "
        "ON developer_credit_ledger (platform_user_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_developer_credit_ledger_wallet_id "
        "ON developer_credit_ledger (wallet_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_developer_credit_ledger_app_id "
        "ON developer_credit_ledger (app_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_dev_credit_ledger_user_created "
        "ON developer_credit_ledger (platform_user_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_dev_credit_ledger_app_created "
        "ON developer_credit_ledger (app_id, created_at)"
    )

    # Backfill canonical_email for existing platform_users
    op.execute(
        """
        UPDATE platform_users
        SET canonical_email = CASE
            WHEN LOWER(SPLIT_PART(TRIM(email), '@', 2)) IN ('gmail.com', 'googlemail.com')
                THEN REPLACE(SPLIT_PART(SPLIT_PART(LOWER(TRIM(email)), '@', 1), '+', 1), '.', '') || '@gmail.com'
            ELSE SPLIT_PART(SPLIT_PART(LOWER(TRIM(email)), '@', 1), '+', 1) || '@' || LOWER(SPLIT_PART(TRIM(email), '@', 2))
        END
        WHERE canonical_email IS NULL AND POSITION('@' IN email) > 0
        """
    )

    # Idempotently backfill developer_credit_wallets for existing platform_users
    op.execute("SELECT set_config('app.rls_bypass', '1', true)")
    op.execute(
        """
        DO $$
        DECLARE
            pu RECORD;
            v_migrated_sum BIGINT;
            v_any_postpaid BOOLEAN;
            v_wallet_id UUID;
        BEGIN
            FOR pu IN
                SELECT id, role
                FROM platform_users
                WHERE NOT EXISTS (
                    SELECT 1 FROM developer_credit_wallets w
                    WHERE w.platform_user_id = platform_users.id
                )
            LOOP
                SELECT
                    COALESCE(SUM(GREATEST(cw.balance_micros, 0)), 0),
                    COALESCE(BOOL_OR(cw.enforce_balance = FALSE), FALSE)
                INTO v_migrated_sum, v_any_postpaid
                FROM apps a
                JOIN credit_wallets cw ON cw.app_id = a.id
                WHERE a.owner_user_id = pu.id;

                v_wallet_id := gen_random_uuid();

                IF pu.role = 'superadmin' OR v_migrated_sum > 0 OR v_any_postpaid THEN
                    INSERT INTO developer_credit_wallets (
                        id, platform_user_id, balance_micros, trial_balance_micros,
                        trial_expires_at, has_paid_topup, currency, enforce_balance,
                        created_at, updated_at
                    ) VALUES (
                        v_wallet_id, pu.id, v_migrated_sum, 0,
                        NULL, (v_migrated_sum > 0 OR pu.role = 'superadmin'), 'USD_MICROS',
                        (NOT v_any_postpaid), NOW(), NOW()
                    );
                    IF v_migrated_sum > 0 THEN
                        INSERT INTO developer_credit_ledger (
                            id, platform_user_id, wallet_id, app_id,
                            entry_type, amount_micros, balance_after_micros,
                            reference_type, reference_id, description, created_at
                        ) VALUES (
                            gen_random_uuid(), pu.id, v_wallet_id, NULL,
                            'adjustment', v_migrated_sum, v_migrated_sum,
                            'migration_0028', pu.id::text,
                            'Migrated positive balance from owned app credit_wallets', NOW()
                        );
                    END IF;
                ELSE
                    INSERT INTO developer_credit_wallets (
                        id, platform_user_id, balance_micros, trial_balance_micros,
                        trial_expires_at, has_paid_topup, currency, enforce_balance,
                        created_at, updated_at
                    ) VALUES (
                        v_wallet_id, pu.id, 0, 1000000,
                        NOW() + INTERVAL '30 days', FALSE, 'USD_MICROS',
                        TRUE, NOW(), NOW()
                    );
                    UPDATE platform_users
                    SET trial_credit_claimed_at = NOW()
                    WHERE id = pu.id AND trial_credit_claimed_at IS NULL;
                    INSERT INTO developer_credit_ledger (
                        id, platform_user_id, wallet_id, app_id,
                        entry_type, amount_micros, balance_after_micros,
                        reference_type, reference_id, description, created_at
                    ) VALUES (
                        gen_random_uuid(), pu.id, v_wallet_id, NULL,
                        'trial_grant', 1000000, 1000000,
                        'migration_0028', pu.id::text,
                        'Initial $1.00 developer trial credit (30 days)', NOW()
                    );
                END IF;
            END LOOP;
        END
        $$
        """
    )

    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS developer_credit_ledger")
    op.execute("DROP TABLE IF EXISTS developer_credit_wallets")
    op.execute("DROP INDEX IF EXISTS ix_platform_users_register_ip")
    op.execute("DROP INDEX IF EXISTS ix_platform_users_canonical_email")
    op.execute("ALTER TABLE platform_users DROP COLUMN IF EXISTS register_ip")
    op.execute("ALTER TABLE platform_users DROP COLUMN IF EXISTS trial_credit_claimed_at")
    op.execute("ALTER TABLE platform_users DROP COLUMN IF EXISTS canonical_email")
