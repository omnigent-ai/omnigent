"""Add the owning team to scheduled tasks.

Revision ID: 0bd57760efae
Revises: oe1a2b3c4d5f

``owner_team`` names the team that owns a task, while ``user_id`` stays its
creator. ``NULL`` means no team owns it, which every existing task is. Tasks are
read with their row and never filtered by it in SQL, so no index is added.
SQLite and D1 don't enforce ``VARCHAR(128)``, so there the column carries the
same byte-bound CHECK as ``sqlite_value_checks``.

Additive and unused by earlier releases, so this schema can ship before the
application code that reads it. DDL can commit before the revision stamp, so
each direction inspects the column and a rerun skips what's already done.
Downgrade drops the column and every stored team with it.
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
_CHECK = "ck_scheduled_tasks_owner_team_bytes"
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns(_TABLE)
    return any(column["name"] == _COLUMN for column in columns)


def upgrade() -> None:
    """Add the owning team, unset on every existing task."""
    if _has_column():
        return
    if op.get_bind().dialect.name in _SQLITE_FAMILY:
        # Inline, so SQLite adds the column and its check without rebuilding the table.
        op.execute(
            f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} VARCHAR(128) CONSTRAINT {_CHECK} "
            f"CHECK ({_COLUMN} IS NULL OR length(CAST({_COLUMN} AS BLOB)) <= 512)"
        )
    else:
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(128), nullable=True))


def downgrade() -> None:
    """Drop the owning team."""
    if not _has_column():
        return
    bind = op.get_bind()
    if bind.dialect.name == "sqlite" and not getattr(
        bind.connection.driver_connection, "in_transaction", False
    ):
        # Keep the batch table rebuild and version stamp in the same transaction.
        bind.exec_driver_sql("BEGIN")
    with op.batch_alter_table(_TABLE) as batch:
        if bind.dialect.name in _SQLITE_FAMILY:
            batch.drop_constraint(_CHECK, type_="check")
        batch.drop_column(_COLUMN)
