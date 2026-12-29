"""Add unified payment_orders and payment_events tables with RLS policies.

Revision ID: 0030_payment_orders_and_events
Revises: 0029_dev_plans_and_metering
Create Date: 2026-12-28
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0030_payment_orders_and_events"
down_revision = "0029_dev_plans_and_metering"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS payment_orders (
            id UUID PRIMARY KEY,
            order_no VARCHAR(64) NOT NULL UNIQUE,
            app_id UUID NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
            platform_user_id UUID REFERENCES platform_users(id) ON DELETE SET NULL,
            provider VARCHAR(32) NOT NULL,
            kind VARCHAR(32) NOT NULL,
            plan_slug VARCHAR(64),
            amount_micros BIGINT NOT NULL DEFAULT 0,
            display_amount_usd_cents INTEGER NOT NULL DEFAULT 0,
            pay_amount_cny_fen INTEGER NOT NULL DEFAULT 0,
            exchange_rate NUMERIC(18, 6) NOT NULL DEFAULT 0,
            currency VARCHAR(16) NOT NULL DEFAULT 'CNY',
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            channel VARCHAR(32) NOT NULL DEFAULT 'pc',
            checkout_url TEXT,
            qr_code_url TEXT,
            provider_trade_no VARCHAR(128),
            enforce_balance BOOLEAN NOT NULL DEFAULT TRUE,
            metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            provider_payload_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            expires_at TIMESTAMPTZ NOT NULL,
            paid_at TIMESTAMPTZ,
            closed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payment_orders_order_no ON payment_orders (order_no)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payment_orders_app_id ON payment_orders (app_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payment_orders_platform_user_id "
        "ON payment_orders (platform_user_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payment_orders_status ON payment_orders (status)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payment_orders_app_created "
        "ON payment_orders (app_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payment_orders_status_created "
        "ON payment_orders (status, created_at)"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_orders_provider_trade_no "
        "ON payment_orders (provider, provider_trade_no) "
        "WHERE provider_trade_no IS NOT NULL"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS payment_events (
            id UUID PRIMARY KEY,
            app_id UUID REFERENCES apps(id) ON DELETE CASCADE,
            order_id UUID REFERENCES payment_orders(id) ON DELETE SET NULL,
            order_no VARCHAR(64),
            provider VARCHAR(32) NOT NULL,
            event_type VARCHAR(32) NOT NULL,
            status VARCHAR(32) NOT NULL,
            signature_valid BOOLEAN,
            provider_trade_no VARCHAR(128),
            payload_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            error_code VARCHAR(64),
            error_message TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payment_events_app_id ON payment_events (app_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payment_events_order_id ON payment_events (order_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_payment_events_order_no ON payment_events (order_no)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payment_events_order_created "
        "ON payment_events (order_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payment_events_order_no_created "
        "ON payment_events (order_no, created_at)"
    )

    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS payment_events")
    op.execute("DROP TABLE IF EXISTS payment_orders")
