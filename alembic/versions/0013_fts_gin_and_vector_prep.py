"""Add PostgreSQL GIN full-text search indexes for memories and knowledge_chunks (and optional pgvector extension).

Revision ID: 0013_fts_gin_and_vector_prep
Revises: 0012_sandbox_lifecycle_and_rls
Create Date: 2026-12-01
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0013_fts_gin_and_vector_prep"
down_revision = "0012_sandbox_lifecycle_and_rls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    has_vector = bind.execute(
        text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
    ).scalar()
    if has_vector:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_content_fts "
        "ON memories USING GIN (to_tsvector('simple', content))"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_content_fts "
        "ON knowledge_chunks USING GIN (to_tsvector('simple', content))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_knowledge_chunks_content_fts")
    op.execute("DROP INDEX IF EXISTS idx_memories_content_fts")
