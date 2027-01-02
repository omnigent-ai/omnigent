"""Add a policies column to scheduled tasks.

Revision ID: c41f7a92d5b6
Revises: b06f7f99c355

Adds a nullable ``policies`` column to ``scheduled_tasks``: the policies every
session a run starts is given, as a compressed JSON list of policy specs.
``NULL`` means none, which is how existing tasks behave. The column is never
filtered or indexed.

The value is opaque binary, so the column is a ``VARBINARY(8191)`` on MySQL and
a BLOB elsewhere, and the application checks the same cap on every write.
SQLite and Cloudflare D1 enforce no length, so there the column also gets a
CHECK on its size. With it, the table's declared row size on MySQL stays under
the 65,535-byte limit.

Additive, with no default and no backfill. Each direction inspects the column,
so a schema change that committed without its version stamp can be retried.
Deploy it before the application change that reads and writes the column; until
then nothing uses it. Servers already running keep working; an older server
that starts after the migration refuses the database revision it doesn't know.
For rollback, stop every server that has this migration, downgrade to
``b06f7f99c355`` with one of their builds, then start the older release. The
downgrade drops the column and every task's saved policies with it, except on
Cloudflare D1, where it is a compatibility rollback that keeps both: dropping
the column rebuilds the table, which D1 runs without a transaction, so an
interrupted rebuild could leave the table missing or without its indexes.
Earlier releases don't read the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "c41f7a92d5b6"
down_revision: str | None = "b06f7f99c355"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# Dialects that store a value of any size in any column.
_D1 = "cloudflare_d1"
_SQLITE_FAMILY = frozenset({"sqlite", _D1})
_TABLE = "scheduled_tasks"
_COLUMN = "policies"
_MAX_STORED_BYTES = 8_191
_SIZE_CHECK = "ck_scheduled_tasks_policies_bytes"


def _has_column() -> bool:
    return any(
        column["name"] == _COLUMN for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    )


def upgrade() -> None:
    """Add policies to scheduled_tasks, leaving every existing task without any."""
    if _has_column():
        return
    if op.get_bind().dialect.name in _SQLITE_FAMILY:
        # Appended in place, with its CHECK, so the table is not rebuilt.
        op.execute(
            f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} BLOB CONSTRAINT {_SIZE_CHECK} "
            f"CHECK ({_COLUMN} IS NULL OR length(CAST({_COLUMN} AS BLOB)) <= {_MAX_STORED_BYTES})"
        )
    else:
        op.add_column(
            _TABLE,
            sa.Column(
                _COLUMN,
                sa.LargeBinary().with_variant(VARBINARY(_MAX_STORED_BYTES), "mysql"),
                nullable=True,
            ),
        )


def downgrade() -> None:
    """Remove policies from scheduled_tasks, except on D1, which keeps the column."""
    bind = op.get_bind()
    if bind.dialect.name == _D1 or not _has_column():
        return
    if bind.dialect.name == "sqlite" and not getattr(
        bind.connection.driver_connection, "in_transaction", False
    ):
        # Keep the batch table rebuild and the version stamp in one transaction.
        bind.exec_driver_sql("BEGIN")
    with op.batch_alter_table(_TABLE) as batch:
        if bind.dialect.name in _SQLITE_FAMILY:
            # The rebuilt table would otherwise keep the CHECK on the dropped column.
            batch.drop_constraint(_SIZE_CHECK, type_="check")
        batch.drop_column(_COLUMN)
