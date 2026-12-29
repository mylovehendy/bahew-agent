"""Add optional document-level owner_user_id and visibility ACL columns to knowledge_documents.

Revision ID: 0025_kb_doc_visibility_acl
Revises: 0024_kb_hnsw_and_embedding_meta
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0025_kb_doc_visibility_acl"
down_revision = "0024_kb_hnsw_and_embedding_meta"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE knowledge_documents ADD COLUMN IF NOT EXISTS owner_user_id UUID"
    )
    op.execute(
        "ALTER TABLE knowledge_documents ADD COLUMN IF NOT EXISTS visibility VARCHAR(32) NOT NULL DEFAULT 'app'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_knowledge_docs_owner "
        "ON knowledge_documents (app_id, owner_user_id)"
    )
    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_knowledge_docs_owner")
    op.execute("ALTER TABLE knowledge_documents DROP COLUMN IF EXISTS visibility")
    op.execute("ALTER TABLE knowledge_documents DROP COLUMN IF EXISTS owner_user_id")
