"""Add shared session document references, without defaults or a backfill.

Revision ID: c6a8e2f401bd
Revises: oe1a2b3c4d5f

Deploy before writers. Existing private preferences remain untouched.
Downgrade discards shared references; Google documents are unaffected.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "c6a8e2f401bd"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_MAX_STORED_BYTES = 16_000


_TABLE = "omnigent_conversation_metadata"
_COLUMN = "session_documents"


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns(_TABLE)
    return any(column["name"] == _COLUMN for column in columns)


def upgrade() -> None:
    # A retry after the DDL ran but the revision was not recorded must not fail.
    if _has_column():
        return
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN,
            sa.LargeBinary().with_variant(VARBINARY(_MAX_STORED_BYTES), "mysql"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    if not _has_column():
        return
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column(_COLUMN)
