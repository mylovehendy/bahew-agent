"""Add optional pgvector native columns when PostgreSQL `vector` extension is available.

Revision ID: 0014_pgvector_columns_indexes
Revises: 0013_fts_gin_and_vector_prep
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0014_pgvector_columns_indexes"
down_revision = "0013_fts_gin_and_vector_prep"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    has_vector = bind.execute(
        text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    ).scalar()
    if not has_vector:
        return

    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("ALTER TABLE memories ADD COLUMN IF NOT EXISTS embedding_vec vector")
    op.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS embedding_vec vector")
    op.execute(
        """
        UPDATE memories
        SET embedding_vec = embedding::text::vector
        WHERE embedding_vec IS NULL
          AND jsonb_typeof(embedding) = 'array'
          AND jsonb_array_length(embedding) > 0
        """
    )
    op.execute(
        """
        UPDATE knowledge_chunks
        SET embedding_vec = embedding::text::vector
        WHERE embedding_vec IS NULL
          AND jsonb_typeof(embedding) = 'array'
          AND jsonb_array_length(embedding) > 0
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE knowledge_chunks DROP COLUMN IF EXISTS embedding_vec")
    op.execute("ALTER TABLE memories DROP COLUMN IF EXISTS embedding_vec")
