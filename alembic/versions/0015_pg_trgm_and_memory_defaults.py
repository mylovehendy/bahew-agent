"""Enable pg_trgm GIN indexes for CJK/fuzzy search and default agents.memory_enabled to TRUE.

Revision ID: 0015_pg_trgm_and_memory_defaults
Revises: 0014_pgvector_columns_indexes
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0015_pg_trgm_and_memory_defaults"
down_revision = "0014_pgvector_columns_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE agents ALTER COLUMN memory_enabled SET DEFAULT TRUE")

    bind = op.get_bind()
    has_trgm = bind.execute(
        text("SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm'")
    ).scalar()
    if has_trgm:
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        op.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_content_trgm "
            "ON memories USING GIN (content gin_trgm_ops)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_content_trgm "
            "ON knowledge_chunks USING GIN (content gin_trgm_ops)"
        )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_knowledge_chunks_content_trgm")
    op.execute("DROP INDEX IF EXISTS idx_memories_content_trgm")
    op.execute("ALTER TABLE agents ALTER COLUMN memory_enabled SET DEFAULT FALSE")
