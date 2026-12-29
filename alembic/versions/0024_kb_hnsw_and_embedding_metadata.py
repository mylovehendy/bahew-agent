"""Add Knowledge Base embedding metadata, chunk lookup index, and partial HNSW pgvector indexes.

Revision ID: 0024_kb_hnsw_and_embedding_meta
Revises: 0023_platform_gateway_settings
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from saas_agent.infra.database import build_rls_setup_sql

revision = "0024_kb_hnsw_and_embedding_meta"
down_revision = "0023_platform_gateway_settings"
branch_labels = None
depends_on = None

_HNSW_VECTOR_DIMS = (64, 768, 1024, 1536)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS embedding_provider VARCHAR(64)"
    )
    op.execute(
        "ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS embedding_model VARCHAR(200)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_doc_idx "
        "ON knowledge_chunks (app_id, document_id, chunk_index)"
    )

    bind = op.get_bind()
    has_vector = bind.execute(
        sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
    ).scalar()
    if has_vector:
        has_hnsw = bind.execute(
            sa.text("SELECT 1 FROM pg_am WHERE amname = 'hnsw'")
        ).scalar()
        if has_hnsw:
            for dim in _HNSW_VECTOR_DIMS:
                op.execute(
                    f"""
                    DO $$
                    BEGIN
                        CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_hnsw_{dim}
                        ON knowledge_chunks
                        USING hnsw (((embedding_vec::vector({dim}))) vector_cosine_ops)
                        WHERE embedding_vec IS NOT NULL AND vector_dims(embedding_vec) = {dim};
                    EXCEPTION WHEN OTHERS THEN
                        NULL;
                    END
                    $$
                    """
                )
            has_halfvec = bind.execute(
                sa.text("SELECT 1 FROM pg_type WHERE typname = 'halfvec'")
            ).scalar()
            if has_halfvec:
                op.execute(
                    """
                    DO $$
                    BEGIN
                        CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_hnsw_3072_half
                        ON knowledge_chunks
                        USING hnsw (((embedding_vec::halfvec(3072))) halfvec_cosine_ops)
                        WHERE embedding_vec IS NOT NULL AND vector_dims(embedding_vec) = 3072;
                    EXCEPTION WHEN OTHERS THEN
                        NULL;
                    END
                    $$
                    """
                )

    for stmt in build_rls_setup_sql():
        op.execute(sa.text(stmt))


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_knowledge_chunks_hnsw_3072_half")
    for dim in _HNSW_VECTOR_DIMS:
        op.execute(f"DROP INDEX IF EXISTS idx_knowledge_chunks_hnsw_{dim}")
    op.execute("DROP INDEX IF EXISTS idx_knowledge_chunks_doc_idx")
    op.execute("ALTER TABLE knowledge_bases DROP COLUMN IF EXISTS embedding_model")
    op.execute("ALTER TABLE knowledge_bases DROP COLUMN IF EXISTS embedding_provider")
