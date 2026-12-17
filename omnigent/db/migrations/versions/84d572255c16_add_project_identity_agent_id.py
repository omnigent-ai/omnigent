"""Add a nullable agent reference to project identities.

Revision ID: 84d572255c16
Revises: 130b0e8d0e13

Additive, with no default, backfill, index or foreign key. Deploy the schema
before enabling readers of the new column. Downgrade discards agent references.
Each direction inspects the column so committed, unstamped DDL can be retried.

Already-running older servers remain compatible because they do not select this
column; restarting an older build against this unknown revision is refused.
To roll back, stop servers using the new mapping, downgrade to 130b0e8d0e13
with this migration-aware build, then start the older release. Do not serve
identity requests with the new mapping after removing its column.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

from omnigent.db.dialects import is_cloudflare_d1, is_sqlite_family

revision: str = "84d572255c16"
down_revision: str | None = "130b0e8d0e13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "project_identities"
_COLUMN = "agent_id"


def _has_column() -> bool:
    return any(
        column["name"] == _COLUMN for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    )


def upgrade() -> None:
    """Append the nullable agent reference without rewriting existing rows."""
    if _has_column():
        return
    if is_sqlite_family(op.get_bind()):
        op.execute(
            f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} BLOB "
            "CONSTRAINT ck_project_identities_agent_id_uuid "
            "CHECK (agent_id IS NULL OR length(CAST(agent_id AS BLOB)) = 16)"
        )
    else:
        op.add_column(
            _TABLE,
            sa.Column(
                _COLUMN, sa.LargeBinary().with_variant(mysql.BINARY(16), "mysql"), nullable=True
            ),
        )


def downgrade() -> None:
    """Remove only the agent reference, preserving the identity rows."""
    if _has_column():
        bind = op.get_bind()
        if (
            is_sqlite_family(bind)
            and not is_cloudflare_d1(bind)
            and not getattr(bind.connection.driver_connection, "in_transaction", False)
        ):
            # Keep the batch table creation and version stamp in the same transaction.
            bind.exec_driver_sql("BEGIN")
        with op.batch_alter_table(_TABLE) as batch_op:
            if is_sqlite_family(op.get_bind()):
                batch_op.drop_constraint("ck_project_identities_agent_id_uuid", type_="check")
            batch_op.drop_column(_COLUMN)
