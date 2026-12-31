"""Add the start of a session's pending-prompt period.

Revision ID: 9c27d4e8b6a1
Revises: ca0c0455121a

Ship before the application writer. Existing rows remain NULL until observed.
Older writers can ignore the column, but an older binary may refuse startup
when its revision check does not recognize this schema.
Roll back application readers and writers before downgrading the schema, which
discards the observed period starts except on Cloudflare D1.
D1 retains the column and its CHECK because a table rebuild is not atomic;
older code never names the unused column.
Each direction inspects the column so committed, unstamped DDL can be retried.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c27d4e8b6a1"
down_revision: str | None = "ca0c0455121a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "omnigent_conversation_metadata"
_COLUMN = "pending_elicitation_since"
_INTEGER_CHECK = "ck_conversation_metadata_pending_elicitation_since_integer"
_D1 = "cloudflare_d1"
_SQLITE_FAMILY = frozenset({"sqlite", _D1})


def _has_column() -> bool:
    return any(
        column["name"] == _COLUMN for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    )


def upgrade() -> None:
    if _has_column():
        return
    if op.get_bind().dialect.name in _SQLITE_FAMILY:
        op.execute(
            f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} INTEGER "
            f"CONSTRAINT {_INTEGER_CHECK} "
            f"CHECK ({_COLUMN} IS NULL OR typeof({_COLUMN}) = 'integer')"
        )
    else:
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.Integer(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == _D1 or not _has_column():
        return
    if bind.dialect.name == "sqlite" and not getattr(
        bind.connection.driver_connection, "in_transaction", False
    ):
        # Keep the batch table rebuild and the version stamp in one transaction.
        bind.exec_driver_sql("BEGIN")
    with op.batch_alter_table(_TABLE) as batch_op:
        if bind.dialect.name in _SQLITE_FAMILY:
            batch_op.drop_constraint(_INTEGER_CHECK, type_="check")
        batch_op.drop_column(_COLUMN)
