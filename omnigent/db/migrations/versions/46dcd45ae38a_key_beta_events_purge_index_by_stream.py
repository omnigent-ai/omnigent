"""Key the beta events purge index by stream.

Revision ID: 46dcd45ae38a
Revises: 3fd40a1aedd8

Each event stream has its own retention, so the purge job deletes old days one
stream at a time. ``ix_beta_factory_events_purge`` led with ``day``, so a batch
for one stream also walked every other stream's rows of the same days, which
for a short-retention stream means scanning the longer-retention streams' older
days. This revision re-keys the index to ``(stream, day, workspace_id,
project_id, id)`` under the same name, so each stream's batch reads only that
stream's old days. The columns, the primary key and the data are unchanged.

Retry safety: MySQL commits each DDL statement on its own, and so does SQLite
through Python's driver. CockroachDB can't drop an index it is still adding or
reuse a dropped index's name in one transaction, so there each step commits:
earlier schema changes, the drop, then the create. On these engines a
failure after the drop leaves no index while ``alembic_version`` still names the
previous revision. Each step checks the index's current columns first, so a
re-run skips a drop or a create that already happened and finishes the re-key
from any point. PostgreSQL rolls the whole revision back on failure.

Deployment order: a stream-filtered purge is correct with either index and only
faster with this one, so the schema and the purge code can deploy in either
order. A plain (non-concurrent) index build is used on every database because
the table holds only small beta data, and no released code writes it yet.

Rollback: downgrading to ``3fd40a1aedd8`` restores the ``day``-led index under
the same name, with the same retry safety. No data changes in either direction.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "46dcd45ae38a"
down_revision: str | None = "3fd40a1aedd8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "beta_factory_events"
_INDEX = "ix_beta_factory_events_purge"
_DAY_LED_COLUMNS = ["day", "workspace_id", "project_id", "stream", "id"]
_STREAM_LED_COLUMNS = ["stream", "day", "workspace_id", "project_id", "id"]


def _index_columns() -> list[str | None] | None:
    """The purge index's columns as the database has them now, or ``None`` if absent."""
    for index in sa.inspect(op.get_bind()).get_indexes(_TABLE):
        if index["name"] == _INDEX:
            return list(index["column_names"])
    return None


def _publish_schema_changes() -> None:
    """Commit pending schema changes on CockroachDB before the next step needs them."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        # The CockroachDB migration caller owns the transaction, so commit and reopen it.
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _rekey(columns: list[str]) -> None:
    """Make the purge index cover *columns*, from any point of an earlier attempt."""
    # A run that also creates the table, or later drops it, needs each step published.
    _publish_schema_changes()
    existing = _index_columns()
    if existing is not None and existing != columns:
        op.drop_index(_INDEX, table_name=_TABLE)
        _publish_schema_changes()
    if _index_columns() is None:
        op.create_index(_INDEX, _TABLE, columns, unique=False)
        _publish_schema_changes()


def upgrade() -> None:
    """Lead the purge index with the stream."""
    _rekey(_STREAM_LED_COLUMNS)


def downgrade() -> None:
    """Restore the day-led purge index."""
    _rekey(_DAY_LED_COLUMNS)
