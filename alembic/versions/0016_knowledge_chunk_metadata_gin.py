"""Add GIN jsonb_path_ops index on knowledge_chunks.metadata_json for metadata pre-filtering.

Revision ID: 0016_kb_chunk_metadata_gin
Revises: 0015_pg_trgm_and_memory_defaults
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "0016_kb_chunk_metadata_gin"
down_revision = "0015_pg_trgm_and_memory_defaults"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_metadata_gin "
        "ON knowledge_chunks USING GIN (metadata_json jsonb_path_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_knowledge_chunks_metadata_gin")
