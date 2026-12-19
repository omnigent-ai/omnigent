"""Add conversation_item_ids: where an appended item's id lives.

Revision ID: d7e3a1c9b204
Revises: c41f7a92d5b6

A deployment that partitions ``conversation_items`` by ``created_at`` (see
``z8a2b3c4d5e6``) cannot index ``id`` without ``created_at``, so the append
probe for stable ids reads every partition. This table maps each appended
stable id to its ``created_at``, so the probe reads one key here and then only
the partitions it names.

Additive, with no backfill. Deploy it with the application change that writes
the table. The probe reads it only after every server writes it and older
items are backfilled (``SqlAlchemyConversationStore._stable_id_index_reads``).
For rollback, downgrade drops the table; earlier releases do not read it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "d7e3a1c9b204"
down_revision: str | None = "c41f7a92d5b6"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "conversation_item_ids"


def upgrade() -> None:
    """Create conversation_item_ids."""
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("conversation_id", Uuid16(), nullable=False),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "conversation_id", "id"),
    )


def downgrade() -> None:
    """Drop conversation_item_ids."""
    op.drop_table(_TABLE)
