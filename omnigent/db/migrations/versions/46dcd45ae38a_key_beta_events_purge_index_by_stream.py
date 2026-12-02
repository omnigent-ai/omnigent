"""Stage a stream-led beta events purge index.

Revision ID: 46dcd45ae38a
Revises: 3fd40a1aedd8

Add ix_beta_factory_events_purge_by_stream for bounded per-stream purges. Keep
ix_beta_factory_events_purge with its original day-led columns. Schema and
application releases can deploy independently; the purge is correct with either
index. PostgreSQL builds and drops the new index concurrently.

Before the old index is dropped, check the purge's latency and EXPLAIN plans in
development and staging, then for several days in a representative production
deployment.
MySQL makes the old index INVISIBLE; restore it with ALTER TABLE
beta_factory_events ALTER INDEX ix_beta_factory_events_purge VISIBLE.
CockroachDB makes it NOT VISIBLE; restore it with ALTER INDEX
beta_factory_events@ix_beta_factory_events_purge VISIBLE. PostgreSQL and SQLite
keep the old index available throughout observation and rollback. Downgrade
restores visibility where supported, then drops only the new index on every
engine. Neither direction changes data or the purge query.

Each DDL step checks the current schema before running, including visibility and
PostgreSQL index validity, so an unstamped or interrupted attempt can be retried.
On CockroachDB, each step is committed on its own because earlier table/index
changes may still be pending in the caller's transaction.

A later revision drops the old index once the first stream writer has merged,
an EXPLAIN test shows that the purge uses the new index, and the observation
period has completed.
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
_OLD_INDEX = "ix_beta_factory_events_purge"
_NEW_INDEX = "ix_beta_factory_events_purge_by_stream"
_COLUMNS = ["stream", "day", "workspace_id", "project_id", "id"]


def _publish_schema_changes() -> None:
    """Publish CockroachDB DDL before another schema step needs it."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        # The migration caller owns the transaction, so commit and reopen it.
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _set_old_visibility(visible: bool) -> None:
    """Change visibility only when the old index exists and needs changing."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("mysql", "cockroachdb"):
        return
    if not sa.inspect(bind).has_index(_TABLE, _OLD_INDEX):
        return
    if dialect == "mysql":
        current = bind.execute(
            sa.text(
                "SELECT IS_VISIBLE FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table "
                "AND INDEX_NAME = :name LIMIT 1"
            ),
            {"table": _TABLE, "name": _OLD_INDEX},
        ).scalar_one()
        if (current == "YES") == visible:
            return
        state = "VISIBLE" if visible else "INVISIBLE"
        op.execute(f"ALTER TABLE {_TABLE} ALTER INDEX {_OLD_INDEX} {state}")
    else:
        current = bind.execute(
            sa.text(
                f"SELECT visible FROM [SHOW INDEXES FROM {_TABLE}] "
                "WHERE index_name = :name LIMIT 1"
            ),
            {"name": _OLD_INDEX},
        ).scalar_one()
        if bool(current) == visible:
            return
        state = "VISIBLE" if visible else "NOT VISIBLE"
        op.execute(f"ALTER INDEX {_TABLE}@{_OLD_INDEX} {state}")
    _publish_schema_changes()


def _postgres_index_valid() -> bool | None:
    return (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
            ),
            {"table": _TABLE, "name": _NEW_INDEX},
        )
        .scalar()
    )


def upgrade() -> None:
    """Add the replacement before hiding the original index."""
    _publish_schema_changes()
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        if _postgres_index_valid() is not True:
            with op.get_context().autocommit_block():
                if _postgres_index_valid() is False:
                    op.drop_index(_NEW_INDEX, table_name=_TABLE, postgresql_concurrently=True)
                op.create_index(_NEW_INDEX, _TABLE, _COLUMNS, postgresql_concurrently=True)
    elif not sa.inspect(bind).has_index(_TABLE, _NEW_INDEX):
        op.create_index(_NEW_INDEX, _TABLE, _COLUMNS)
        _publish_schema_changes()
    _set_old_visibility(False)


def downgrade() -> None:
    """Restore the original index's visibility before removing the replacement."""
    _publish_schema_changes()
    _set_old_visibility(True)
    if sa.inspect(op.get_bind()).has_index(_TABLE, _NEW_INDEX):
        if op.get_bind().dialect.name == "postgresql":
            with op.get_context().autocommit_block():
                op.drop_index(_NEW_INDEX, table_name=_TABLE, postgresql_concurrently=True)
        else:
            op.drop_index(_NEW_INDEX, table_name=_TABLE)
            _publish_schema_changes()
