"""Add media generation catalog, pricing rules, gateway bindings, user credit wallets, and async LRO media tasks.

Revision ID: 0017_media_gen_and_credits
Revises: 0016_kb_chunk_metadata_gin
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from saas_agent.infra.database import build_rls_setup_sql

revision = "0017_media_gen_and_credits"
down_revision = "0016_kb_chunk_metadata_gin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_models",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("model_key", sa.String(128), nullable=False),
        sa.Column("modality", sa.String(16), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("capabilities", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("model_key", name="uq_media_models_model_key"),
        if_not_exists=True,
    )
    op.create_index("ix_media_models_modality", "media_models", ["modality"], if_not_exists=True)

    op.create_table(
        "media_pricing_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("model_key", sa.String(128), sa.ForeignKey("media_models.model_key", ondelete="CASCADE"), nullable=False),
        sa.Column("app_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("apps.id", ondelete="CASCADE"), nullable=True),
        sa.Column("billing_mode", sa.String(32), nullable=False),
        sa.Column("resolution", sa.String(32), nullable=False, server_default="*"),
        sa.Column("quality", sa.String(32), nullable=False, server_default="*"),
        sa.Column("credits_per_unit", sa.BigInteger(), nullable=False),
        sa.Column("extra_rules", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        if_not_exists=True,
    )
    op.create_index("ix_media_pricing_rules_model_key", "media_pricing_rules", ["model_key"], if_not_exists=True)
    op.create_index("ix_media_pricing_rules_app_id", "media_pricing_rules", ["app_id"], if_not_exists=True)
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_pricing_global "
        "ON media_pricing_rules (model_key, billing_mode, resolution, quality) "
        "WHERE app_id IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_pricing_app "
        "ON media_pricing_rules (app_id, model_key, billing_mode, resolution, quality) "
        "WHERE app_id IS NOT NULL"
    )

    op.create_table(
        "media_gateway_bindings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("model_key", sa.String(128), sa.ForeignKey("media_models.model_key", ondelete="CASCADE"), nullable=False),
        sa.Column("gateway_provider", sa.String(64), nullable=False),
        sa.Column("api_base", sa.String(512), nullable=True),
        sa.Column("upstream_model_name", sa.String(128), nullable=False),
        sa.Column("credential_provider", sa.String(64), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("weight", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("upstream_cost_spec", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "model_key",
            "gateway_provider",
            "upstream_model_name",
            name="uq_media_gateway_binding_model_provider_upstream",
        ),
        if_not_exists=True,
    )
    op.create_index("ix_media_gateway_bindings_model_key", "media_gateway_bindings", ["model_key"], if_not_exists=True)

    op.create_table(
        "user_credit_wallets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("app_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("apps.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("balance_credits", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("enforce_balance", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("app_id", "user_id", name="uq_user_credit_wallets_app_user"),
        if_not_exists=True,
    )
    op.create_index("ix_user_credit_wallets_app_id", "user_credit_wallets", ["app_id"], if_not_exists=True)
    op.create_index("ix_user_credit_wallets_user_id", "user_credit_wallets", ["user_id"], if_not_exists=True)

    op.create_table(
        "user_credit_ledger",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("app_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("apps.id", ondelete="CASCADE"), nullable=False),
        sa.Column("wallet_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("user_credit_wallets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entry_type", sa.String(32), nullable=False),
        sa.Column("amount_credits", sa.BigInteger(), nullable=False),
        sa.Column("balance_after_credits", sa.BigInteger(), nullable=False),
        sa.Column("reference_type", sa.String(32), nullable=True),
        sa.Column("reference_id", sa.String(128), nullable=True),
        sa.Column("idempotency_key", sa.String(255), nullable=True),
        sa.Column("model_key", sa.String(128), nullable=True),
        sa.Column("gateway_provider", sa.String(64), nullable=True),
        sa.Column("specs_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        if_not_exists=True,
    )
    op.create_index("ix_user_credit_ledger_app_id", "user_credit_ledger", ["app_id"], if_not_exists=True)
    op.create_index("ix_user_credit_ledger_wallet_id", "user_credit_ledger", ["wallet_id"], if_not_exists=True)
    op.create_index("ix_user_credit_ledger_user_id", "user_credit_ledger", ["user_id"], if_not_exists=True)
    op.create_index("idx_user_credit_ledger_app_user_created", "user_credit_ledger", ["app_id", "user_id", "created_at"], if_not_exists=True)
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_credit_ledger_idem "
        "ON user_credit_ledger (app_id, user_id, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL"
    )

    op.create_table(
        "media_generation_tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("app_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("apps.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("agents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("adk_invocation_id", sa.String(128), nullable=True),
        sa.Column("tool_call_id", sa.String(128), nullable=True),
        sa.Column("modality", sa.String(16), nullable=False),
        sa.Column("model_key", sa.String(128), nullable=False),
        sa.Column("gateway_provider", sa.String(64), nullable=False),
        sa.Column("upstream_model_name", sa.String(128), nullable=False),
        sa.Column("upstream_task_id", sa.String(255), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="submitted"),
        sa.Column("progress", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("request_specs", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("pricing_snapshot", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("reserved_credits", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("reserved_app_micros", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("charged_credits", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("credit_scope", sa.String(16), nullable=False, server_default="user"),
        sa.Column("used_byok", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("upstream_cost_usd", sa.Float(), nullable=True),
        sa.Column("artifact_filename", sa.String(255), nullable=True),
        sa.Column("artifact_version", sa.Integer(), nullable=True),
        sa.Column("upstream_result_url", sa.Text(), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        if_not_exists=True,
    )
    op.create_index("ix_media_generation_tasks_app_id", "media_generation_tasks", ["app_id"], if_not_exists=True)
    op.create_index("ix_media_generation_tasks_user_id", "media_generation_tasks", ["user_id"], if_not_exists=True)
    op.create_index("ix_media_generation_tasks_conversation_id", "media_generation_tasks", ["conversation_id"], if_not_exists=True)
    op.create_index("ix_media_generation_tasks_run_id", "media_generation_tasks", ["run_id"], if_not_exists=True)
    op.create_index("ix_media_generation_tasks_upstream_task_id", "media_generation_tasks", ["upstream_task_id"], if_not_exists=True)
    op.create_index("ix_media_generation_tasks_status", "media_generation_tasks", ["status"], if_not_exists=True)
    op.create_index("idx_media_tasks_status_created", "media_generation_tasks", ["status", "created_at"], if_not_exists=True)
    op.create_index("idx_media_tasks_app_user_created", "media_generation_tasks", ["app_id", "user_id", "created_at"], if_not_exists=True)

    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    op.drop_table("media_generation_tasks")
    op.drop_table("user_credit_ledger")
    op.drop_table("user_credit_wallets")
    op.drop_table("media_gateway_bindings")
    op.drop_table("media_pricing_rules")
    op.drop_table("media_models")
