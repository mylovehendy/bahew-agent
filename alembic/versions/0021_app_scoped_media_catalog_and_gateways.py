"""Support App-scoped private media models, gateway bindings, and hybrid RLS policies.

Revision ID: 0021_app_scoped_media_gw
Revises: 0020_rls_grants_and_defaults
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from saas_agent.infra.database import build_rls_setup_sql

revision = "0021_app_scoped_media_gw"
down_revision = "0020_rls_grants_and_defaults"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Drop any foreign keys referencing media_models(model_key) before replacing unique constraint
    op.execute(
        """
        DO $$
        DECLARE
            r RECORD;
        BEGIN
            FOR r IN
                SELECT con.conname, rel.relname
                FROM pg_constraint con
                JOIN pg_class rel ON rel.oid = con.conrelid
                JOIN pg_class ref ON ref.oid = con.confrelid
                JOIN pg_namespace ns ON ns.oid = rel.relnamespace
                WHERE ns.nspname = 'public'
                  AND con.contype = 'f'
                  AND ref.relname = 'media_models'
                  AND rel.relname IN ('media_pricing_rules', 'media_gateway_bindings')
            LOOP
                EXECUTE format('ALTER TABLE public.%I DROP CONSTRAINT IF EXISTS %I', r.relname, r.conname);
            END LOOP;
        END
        $$
        """
    )

    op.execute("ALTER TABLE public.media_models DROP CONSTRAINT IF EXISTS uq_media_models_model_key")
    op.execute(
        "ALTER TABLE public.media_gateway_bindings "
        "DROP CONSTRAINT IF EXISTS uq_media_gateway_binding_model_provider_upstream"
    )

    # Add nullable app_id columns idempotently
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'media_models' AND column_name = 'app_id'
            ) THEN
                ALTER TABLE public.media_models
                    ADD COLUMN app_id UUID NULL REFERENCES public.apps(id) ON DELETE CASCADE;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'media_gateway_bindings' AND column_name = 'app_id'
            ) THEN
                ALTER TABLE public.media_gateway_bindings
                    ADD COLUMN app_id UUID NULL REFERENCES public.apps(id) ON DELETE CASCADE;
            END IF;
        END
        $$
        """
    )

    op.execute("CREATE INDEX IF NOT EXISTS ix_media_models_app_id ON public.media_models (app_id)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_media_gateway_bindings_app_id "
        "ON public.media_gateway_bindings (app_id)"
    )

    # Partial unique indexes separating global platform rows from App-private rows
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_models_global "
        "ON public.media_models (model_key) WHERE app_id IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_models_app "
        "ON public.media_models (app_id, model_key) WHERE app_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_global "
        "ON public.media_gateway_bindings (model_key, gateway_provider, upstream_model_name) "
        "WHERE app_id IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_app "
        "ON public.media_gateway_bindings (app_id, model_key, gateway_provider, upstream_model_name) "
        "WHERE app_id IS NOT NULL"
    )

    # Re-sync all RLS policies (including hybrid SELECT/WRITE policies) and saas_app_rls grants
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    for tbl in ("media_models", "media_pricing_rules", "media_gateway_bindings"):
        for pol in (
            "hybrid_select_policy",
            "hybrid_insert_policy",
            "hybrid_update_policy",
            "hybrid_delete_policy",
        ):
            op.execute(f"DROP POLICY IF EXISTS {pol} ON public.{tbl}")
        op.execute(f"ALTER TABLE public.{tbl} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{tbl} DISABLE ROW LEVEL SECURITY")

    op.execute("DELETE FROM public.media_gateway_bindings WHERE app_id IS NOT NULL")
    op.execute("DELETE FROM public.media_models WHERE app_id IS NOT NULL")

    op.execute("DROP INDEX IF EXISTS public.uq_media_gateway_bindings_app")
    op.execute("DROP INDEX IF EXISTS public.uq_media_gateway_bindings_global")
    op.execute("DROP INDEX IF EXISTS public.uq_media_models_app")
    op.execute("DROP INDEX IF EXISTS public.uq_media_models_global")
    op.execute("DROP INDEX IF EXISTS public.ix_media_gateway_bindings_app_id")
    op.execute("DROP INDEX IF EXISTS public.ix_media_models_app_id")

    op.drop_column("media_gateway_bindings", "app_id")
    op.drop_column("media_models", "app_id")

    op.create_unique_constraint("uq_media_models_model_key", "media_models", ["model_key"])
    op.create_unique_constraint(
        "uq_media_gateway_binding_model_provider_upstream",
        "media_gateway_bindings",
        ["model_key", "gateway_provider", "upstream_model_name"],
    )
    op.create_foreign_key(
        "media_pricing_rules_model_key_fkey",
        "media_pricing_rules",
        "media_models",
        ["model_key"],
        ["model_key"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "media_gateway_bindings_model_key_fkey",
        "media_gateway_bindings",
        "media_models",
        ["model_key"],
        ["model_key"],
        ondelete="CASCADE",
    )
