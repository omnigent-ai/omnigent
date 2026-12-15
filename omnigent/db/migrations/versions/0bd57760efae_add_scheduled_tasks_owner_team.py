"""Add the owning team to scheduled tasks.

Revision ID: 0bd57760efae
Revises: oe1a2b3c4d5f

``owner_team`` names the team that owns a task, while ``user_id`` stays its
creator. ``NULL`` means no team owns it, which every existing task is. Tasks are
read with their row and never filtered by it in SQL, so no index is added.

Additive and unused by earlier releases, so this schema can ship before the
application code that reads it. DDL can commit before the revision stamp, so a
rerun skips a column that already exists. Downgrade drops the column and every
stored team with it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0bd57760efae"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "scheduled_tasks"
_COLUMN = "owner_team"


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns(_TABLE)
    return any(column["name"] == _COLUMN for column in columns)


def upgrade() -> None:
    """Add the owning team, unset on every existing task."""
    if _has_column():
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.add_column(sa.Column(_COLUMN, sa.String(128), nullable=True))


def downgrade() -> None:
    """Drop the owning team."""
    if not _has_column():
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_column(_COLUMN)
