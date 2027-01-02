"""Add optional execution outcome and delivery stage to scheduled runs.

Revision ID: e7b51a0c3d92
Revises: 9c27d4e8b6a1

Ship before the application writer. NULL means not recorded, never success.
There is no range CHECK, so a new code needs no migration.
Older writers can ignore the columns, but an older binary may refuse startup
when its revision check does not recognize this schema.
Roll back application readers and writers before downgrading the schema, which
discards these observations except on Cloudflare D1. D1 retains the columns
because a table rebuild is not atomic. Each direction inspects the columns so
committed, unstamped DDL can be retried.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7b51a0c3d92"
down_revision: str | None = "9c27d4e8b6a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "scheduled_task_runs"
_COLUMNS = ("execution_outcome", "delivery_stage")
_D1 = "cloudflare_d1"
_SQLITE_FAMILY = frozenset({"sqlite", _D1})


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    existing = _columns()
    for column in _COLUMNS:
        if column in existing:
            continue
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            op.execute(
                f"ALTER TABLE {_TABLE} ADD COLUMN {column} SMALLINT "
                f"CONSTRAINT ck_{_TABLE}_{column}_integer "
                f"CHECK ({column} IS NULL OR typeof({column}) = 'integer')"
            )
        else:
            op.add_column(_TABLE, sa.Column(column, sa.SmallInteger(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == _D1:
        return
    existing = _columns().intersection(_COLUMNS)
    if not existing:
        return
    if bind.dialect.name == "sqlite" and not getattr(
        bind.connection.driver_connection, "in_transaction", False
    ):
        # Keep the batch table rebuild and the version stamp in one transaction.
        bind.exec_driver_sql("BEGIN")
    with op.batch_alter_table(_TABLE) as batch_op:
        for column in _COLUMNS:
            if column in existing:
                if bind.dialect.name == "sqlite":
                    batch_op.drop_constraint(f"ck_{_TABLE}_{column}_integer", type_="check")
                batch_op.drop_column(column)
