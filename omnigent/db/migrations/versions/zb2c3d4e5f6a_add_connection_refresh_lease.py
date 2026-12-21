"""Add refresh lease columns to connections.

Revision ID: zb2c3d4e5f6a
Revises: c41f7a92d5b6

Adds per-connection refresh coordination for providers whose refresh
tokens rotate: ``refresh_generation`` (bigint, default 0, bumped on every
lease acquisition and reconnect), ``refresh_lease_owner`` (varchar(64),
nullable) and ``refresh_lease_expires_at`` (bigint epoch seconds,
nullable). At most one server replica holds a connection's lease; a
refresher writes back only while its (generation, owner) pair still
matches, so a stale refresher cannot overwrite a newer credential.

Additive with defaults and no backfill; existing rows read as unleased at
generation 0. Each direction inspects the columns, so a schema change
that committed without its version stamp can be retried. Deploy this
migration before (or with) the application change that reads and writes
the columns; code using them sits behind the default-off
``harness_logins`` feature flag. Older servers ignore the columns but
refuse a database revision they do not know, so for rollback stop every
server that has this migration, downgrade to ``c41f7a92d5b6`` with one
of their builds, then start the older release. The downgrade drops the
columns and any in-flight lease state with them, except on Cloudflare
D1, where it is a compatibility rollback that keeps them: dropping a
column rebuilds the table, which D1 runs without a transaction, so an
interrupted rebuild could leave the table missing.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "zb2c3d4e5f6a"
down_revision: str | None = "c41f7a92d5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "connections"
_COLUMNS = (
    sa.Column("refresh_generation", sa.BigInteger(), nullable=False, server_default="0"),
    sa.Column("refresh_lease_owner", sa.String(64), nullable=True),
    sa.Column("refresh_lease_expires_at", sa.BigInteger(), nullable=True),
)


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the refresh lease columns, leaving existing rows unleased."""
    existing = _existing_columns()
    for column in _COLUMNS:
        if column.name not in existing:
            op.add_column(_TABLE, column)


def downgrade() -> None:
    """Remove the refresh lease columns, except on D1, which keeps them."""
    bind = op.get_bind()
    if bind.dialect.name == "cloudflare_d1":
        return
    existing = _existing_columns()
    missing = [column.name for column in _COLUMNS if column.name not in existing]
    if len(missing) == len(_COLUMNS):
        return
    if bind.dialect.name == "sqlite" and not getattr(
        bind.connection.driver_connection, "in_transaction", False
    ):
        # Keep the batch table rebuild and the version stamp in one transaction.
        bind.exec_driver_sql("BEGIN")
    with op.batch_alter_table(_TABLE) as batch:
        for column in _COLUMNS:
            if column.name in existing:
                batch.drop_column(column.name)
