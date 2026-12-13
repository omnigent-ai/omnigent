"""add task_options column to scheduled_tasks

Revision ID: a9c3d7f1b5e2
Revises: oe1a2b3c4d5f
Create Date: 2026-12-13 00:00:00.000000

Adds a nullable ``task_options`` (VARCHAR(4096)) column to ``scheduled_tasks``: a
JSON object of per-task options, read and written whole. ``NULL`` means the task
carries no options, which is how existing tasks behave. The column is never
filtered or indexed.

The column carries a CHECK bounding it to 16,383 stored bytes on every dialect —
the declared width counts characters, and SQLite enforces none. Column and CHECK
are added and dropped as independently guarded steps, so a retry after a partial
apply (MySQL and CockroachDB commit DDL per statement) repairs what is missing
instead of skipping it, and a replay after a rewound ``alembic_version`` (older
tests do this on a shared database) is a no-op. Batch mode rebuilds the table on
SQLite, which has no other way to add a constraint, and passes through as direct
DDL elsewhere.

Additive, with no backfill. Deploy it before the application change that
reads and writes the column; until then nothing uses it. Roll the application
back first and keep the column: a binary that maps it names it in every
insert, so dropping it while such a binary runs breaks task creation.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9c3d7f1b5e2"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "scheduled_tasks"
_COLUMN = "task_options"
_WIDTH = 4096
_BYTES = 16_383
_CHECK = "ck_scheduled_tasks_task_options_bytes"
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})


def _has_column() -> bool:
    return _COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def _has_check() -> bool:
    return any(
        c["name"] == _CHECK for c in sa.inspect(op.get_bind()).get_check_constraints(_TABLE)
    )


def _byte_check(dialect: str) -> str:
    """The stored-byte bound as the running dialect counts bytes."""
    if dialect in _SQLITE_FAMILY:
        return f"length(CAST({_COLUMN} AS BLOB)) <= {_BYTES}"
    if dialect == "mysql":
        return f"LENGTH({_COLUMN}) <= {_BYTES}"
    return f"octet_length({_COLUMN}) <= {_BYTES}"


def upgrade() -> None:
    """Add the column and its byte CHECK, repairing a partial apply."""
    add_column = not _has_column()
    add_check = not _has_check()
    if not (add_column or add_check):
        return
    with op.batch_alter_table(_TABLE) as batch:
        if add_column:
            batch.add_column(sa.Column(_COLUMN, sa.String(_WIDTH), nullable=True))
        if add_check:
            batch.create_check_constraint(
                _CHECK, f"{_COLUMN} IS NULL OR {_byte_check(op.get_bind().dialect.name)}"
            )


def downgrade() -> None:
    """Remove the column and its byte CHECK, tolerating a partial drop."""
    drop_check = _has_check()
    drop_column = _has_column()
    if not (drop_check or drop_column):
        return
    with op.batch_alter_table(_TABLE) as batch:
        if drop_check:
            batch.drop_constraint(_CHECK, type_="check")
        if drop_column:
            batch.drop_column(_COLUMN)
