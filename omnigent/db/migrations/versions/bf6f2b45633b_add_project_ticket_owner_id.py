"""Record who owns each project ticket, when a person handed it to someone else.

Revision ID: bf6f2b45633b
Revises: bfb223ba0a8b

``owner_id`` is the person a ticket was handed to. NULL, the value for every existing
ticket, means its requester still owns it, so nothing is backfilled. An older binary
ignores the column. Both steps check the column first, so a run interrupted after
MySQL committed the DDL can simply run again.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "bf6f2b45633b"
down_revision: str | None = "bfb223ba0a8b"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_tickets"
_COLUMN = "owner_id"


def _has_column() -> bool:
    return _COLUMN in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the nullable owner."""
    if not _has_column():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(256), nullable=True))


def downgrade() -> None:
    """Drop the owner; tickets go back to their requesters."""
    if _has_column():
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
