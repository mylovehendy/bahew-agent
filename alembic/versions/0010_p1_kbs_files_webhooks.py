"""Add files, knowledge_bases, knowledge_documents, knowledge_chunks, webhooks, and webhook_deliveries for P1.

Revision ID: 0010_p1_kbs_files_webhooks
Revises: 0009_p0c_entities_and_tools
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op
from saas_agent.domain.models import BusinessBase
from saas_agent.infra.database import build_rls_setup_sql

revision = "0010_p1_kbs_files_webhooks"
down_revision = "0009_p0c_entities_and_tools"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.create_all(bind=bind)
    for stmt in build_rls_setup_sql():
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS webhook_deliveries")
    op.execute("DROP TABLE IF EXISTS webhooks")
    op.execute("DROP TABLE IF EXISTS knowledge_chunks")
    op.execute("DROP TABLE IF EXISTS knowledge_documents")
    op.execute("DROP TABLE IF EXISTS knowledge_bases")
    op.execute("DROP TABLE IF EXISTS files")
