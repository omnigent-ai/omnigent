"""Add pull_request_summary to conversation metadata.

Revision ID: 6b0151858a64
Revises: c41f7a92d5b6

Adds a nullable, compressed ``pull_request_summary`` column to
``omnigent_conversation_metadata``: a few hundred bytes holding a session's
first linked pull request and whether its list is synced, so session lists can
show it without reading the whole ``pull_requests`` document.

The value is opaque binary, so the column is a ``VARBINARY(2048)`` on MySQL and
a BLOB elsewhere, and the application checks the same cap on every write.
SQLite and Cloudflare D1 enforce no length, so there the column also gets a
CHECK on its size.

This database-only revision adds the column; nothing reads or writes it yet.
Additive with no default or backfill: ``NULL`` means readers use the document,
so existing rows need no backfill. Apply it before starting a build that
includes this revision, because the model lists the column in every metadata
insert (as ``NULL``).

Deploy order: this revision, then a build whose pull request writes clear the
summary, rolled out to every server, and only then a build that stores
summaries. Servers already running when it is applied keep working, but their
writes leave the column alone, so nothing may store summaries until they are
replaced. A binary that predates this revision refuses to start against it:
roll such a binary back by running downgrade with a build that knows this
revision first. Downgrade drops the column and its summaries, which are derived
from ``pull_requests``.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "6b0151858a64"
down_revision: str | None = "c41f7a92d5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Dialects that store a value of any size in any column.
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_TABLE = "omnigent_conversation_metadata"
_COLUMN = "pull_request_summary"
# Matches PULL_REQUEST_SUMMARY_MAX_STORED_BYTES, frozen at this revision.
_MAX_STORED_BYTES = 2_048
_COLUMN_TYPE = sa.LargeBinary().with_variant(VARBINARY(_MAX_STORED_BYTES), "mysql")
# Matches the model's sqlite_value_checks name.
_SIZE_CHECK = "ck_conversation_metadata_pull_request_summary_bytes"


def _has_column() -> bool:
    return any(
        column["name"] == _COLUMN for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    )


def _publish_schema_changes() -> None:
    """Commit each CockroachDB schema step before starting the next one."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def upgrade() -> None:
    """Add ``pull_request_summary`` to ``omnigent_conversation_metadata``.

    Skips the DDL when the column already exists, so a resumed upgrade does not fail.
    """
    _publish_schema_changes()
    if _has_column():
        return
    if op.get_bind().dialect.name in _SQLITE_FAMILY:
        # Appended in place with its CHECK, since SQLite and D1 enforce no length.
        op.execute(
            f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} BLOB CONSTRAINT {_SIZE_CHECK} "
            f"CHECK ({_COLUMN} IS NULL OR length(CAST({_COLUMN} AS BLOB)) <= {_MAX_STORED_BYTES})"
        )
    else:
        op.add_column(_TABLE, sa.Column(_COLUMN, _COLUMN_TYPE, nullable=True))
    _publish_schema_changes()


def downgrade() -> None:
    """Remove ``pull_request_summary`` from ``omnigent_conversation_metadata``."""
    if not _has_column():
        return
    bind = op.get_bind()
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
