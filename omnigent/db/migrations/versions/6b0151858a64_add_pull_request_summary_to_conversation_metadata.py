"""Add pull_request_summary to conversation metadata.

Revision ID: 6b0151858a64
Revises: 6f11a0d98172

Adds a nullable, compressed ``pull_request_summary`` column to
``omnigent_conversation_metadata``: a few hundred bytes holding a session's
first linked pull request and whether its list is synced, so session lists can
show it without reading the whole ``pull_requests`` document.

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
down_revision: str | None = "6f11a0d98172"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "omnigent_conversation_metadata"
_COLUMN = "pull_request_summary"
# Matches PULL_REQUEST_SUMMARY_MAX_STORED_BYTES, frozen at this revision.
_MAX_STORED_BYTES = 2_048
_COLUMN_TYPE = sa.LargeBinary().with_variant(VARBINARY(_MAX_STORED_BYTES), "mysql")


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
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if _COLUMN not in existing:
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, _COLUMN_TYPE, nullable=True),
        )
        _publish_schema_changes()


def downgrade() -> None:
    """Remove ``pull_request_summary`` from ``omnigent_conversation_metadata``."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column(_COLUMN)
