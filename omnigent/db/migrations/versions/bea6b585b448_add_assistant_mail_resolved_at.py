"""add assistant_mail.resolved_at for reminders

Revision ID: bea6b585b448
Revises: 6817ae0b1ea2
Create Date: 2026-12-04 00:00:00.000000

A reminder in a person's assistant mailbox stays in their Needs-you list from its
``deliver_at`` until they mark it done; one they cancel never shows. This adds the
nullable ``resolved_at`` column that records either, and an index over an owner's
rows by kind, open or not, and due time, which serves the Needs-you read and the
list of upcoming reminders.

Additive and nullable, so the schema can ship before the code that writes it. To
roll back, downgrade to ``6817ae0b1ea2`` first; that drops the column and index and
forgets which reminders were done.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "bea6b585b448"
down_revision: str | None = "6817ae0b1ea2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "assistant_mail"
_INDEX = "ix_assistant_mail_open_kind"


def upgrade() -> None:
    """Add ``resolved_at`` and the open-rows-by-kind index, skipping what exists."""
    inspector = sa.inspect(op.get_bind())
    if "resolved_at" not in {column["name"] for column in inspector.get_columns(_TABLE)}:
        # Unix epoch seconds: when a reminder was marked done or cancelled.
        op.add_column(_TABLE, sa.Column("resolved_at", sa.BigInteger(), nullable=True))
    if not sa.inspect(op.get_bind()).has_index(_TABLE, _INDEX):
        op.create_index(
            _INDEX,
            _TABLE,
            ["workspace_id", "owner_user_id", "kind", "resolved_at", "deliver_at"],
            unique=False,
        )


def downgrade() -> None:
    """Drop the index and the column, skipping what is already gone."""
    inspector = sa.inspect(op.get_bind())
    if inspector.has_index(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
    if "resolved_at" in {column["name"] for column in inspector.get_columns(_TABLE)}:
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column("resolved_at")
