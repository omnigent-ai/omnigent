"""Add context_breakdown to conversation metadata.

Revision ID: zb1c2d3e4f5a
Revises: 2f989bb985f7
Create Date: 2026-11-21 00:00:00.000000

Adds a nullable ``context_breakdown`` column to
``omnigent_conversation_metadata``. It will hold a small compressed JSON
document: the runner's context breakdown for the session's last turn, and for a
later request rejected as too long for the context window. Each stored value is
at most 4,096 bytes; MySQL declares ``VARBINARY(4096)``, and the ORM type
rejects a larger value on every engine.

Additive and nullable, with no default and no backfill. No code in this release
reads or writes the column, so deploy this revision before the application
change that does. Rolling that application change back leaves the column
unused and harmless. To roll this revision back, first deploy a build that does
not use the column, then downgrade the database (dropping any stored reports,
which the next turn recreates), and only then deploy an older server build:
older builds refuse databases stamped with an unknown revision.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "zb1c2d3e4f5a"
down_revision: str | None = "2f989bb985f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "omnigent_conversation_metadata"
# Same bound as ``CONTEXT_BREAKDOWN_MAX_STORED_BYTES``, frozen for this revision.
_MAX_STORED_BYTES = 4_096


def upgrade() -> None:
    """Add ``context_breakdown``; skipped when the column already exists."""
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "context_breakdown" not in existing:
        op.add_column(
            _TABLE,
            sa.Column(
                "context_breakdown",
                sa.LargeBinary().with_variant(VARBINARY(_MAX_STORED_BYTES), "mysql"),
                nullable=True,
            ),
        )


def downgrade() -> None:
    """Remove ``context_breakdown``; skipped when the column is already gone."""
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "context_breakdown" in existing:
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_column("context_breakdown")
