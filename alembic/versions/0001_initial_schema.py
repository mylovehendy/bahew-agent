"""Initial schema for 7 core entities and Phase 2 tables.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op
from saas_agent.domain.models import BusinessBase

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    BusinessBase.metadata.drop_all(bind=bind)
