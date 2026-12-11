"""Add an idle-archive setting to scheduled tasks.

Revision ID: fe0823782d9b
Revises: oe1a2b3c4d5f

``scheduled_tasks.idle_archive_minutes`` is how long a session the task's runs
started may go without activity before the task's next run archives it.
``NULL`` turns the setting off, which is how every task behaves today, so the
column needs no default or backfill and a server from before this migration can
keep inserting tasks.

SQLite does not enforce declared types, so there, and on Cloudflare D1, which
serves SQLite, the column also gets a CHECK that it holds an integer or nothing.
Every engine gets a CHECK that a stored value is positive.

Additive and unused by earlier releases, so this schema can ship before the
application code that reads it. Servers already running keep working; an older
server that starts after the migration refuses the database revision it doesn't
know. For rollback, stop every server that has this migration, downgrade to
``oe1a2b3c4d5f`` with one of their builds, then start the older release. The
downgrade drops the column and every saved setting with it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "fe0823782d9b"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# Dialects that store a value of any type in any column.
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_INTEGER_CHECK = "ck_scheduled_tasks_idle_archive_minutes_integer"
_POSITIVE_CHECK = "ck_scheduled_tasks_idle_archive_minutes_positive"


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("scheduled_tasks")
    return any(column["name"] == "idle_archive_minutes" for column in columns)


def upgrade() -> None:
    """Add the setting, leaving every existing task with it off."""
    # A rerun over a schema that already has the column keeps it.
    if _has_column():
        return
    with op.batch_alter_table("scheduled_tasks") as batch:
        batch.add_column(sa.Column("idle_archive_minutes", sa.Integer(), nullable=True))
        batch.create_check_constraint(_POSITIVE_CHECK, "idle_archive_minutes > 0")
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            batch.create_check_constraint(
                _INTEGER_CHECK, "typeof(idle_archive_minutes) IN ('integer', 'null')"
            )


def downgrade() -> None:
    """Drop the setting."""
    if not _has_column():
        return
    with op.batch_alter_table("scheduled_tasks") as batch:
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            # The rebuilt table would otherwise keep the CHECK on the dropped column.
            batch.drop_constraint(_INTEGER_CHECK, type_="check")
        batch.drop_constraint(_POSITIVE_CHECK, type_="check")
        batch.drop_column("idle_archive_minutes")
