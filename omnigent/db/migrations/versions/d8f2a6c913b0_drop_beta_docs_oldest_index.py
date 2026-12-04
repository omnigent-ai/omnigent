"""Drop the unused oldest-first beta document index.

Revision ID: d8f2a6c913b0
Revises: 2f989bb985f7

Document caps use counter rows, and no query or index hint on main uses this
index. Factory request paths read beta tables only when the factory flag is on;
it is off by default. Retention cleanup keeps its expiry index.

Apply this schema change separately from service and UI releases. Older servers
reject a database stamped with a revision they do not know. To roll back, prevent
newer servers from reapplying this migration, use a build that knows this revision
to downgrade to 2f989bb985f7, then deploy the older build. Downgrade restores the
index, and both directions preserve every document.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "d8f2a6c913b0"
down_revision: str | None = "2f989bb985f7"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "beta_factory_docs"
_INDEX = "ix_beta_factory_docs_oldest"
_COLUMNS = ["workspace_id", "project_id", "kind", "updated_at", "doc_key"]


def _publish_schema_changes() -> None:
    """Publish CockroachDB DDL before another schema step needs it."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _postgres_index() -> tuple[bool, str] | None:
    return (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, n.nspname FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
            ),
            {"table": _TABLE, "name": _INDEX},
        )
        .tuples()
        .one_or_none()
    )


def upgrade() -> None:
    """Drop the unused index, including an interrupted concurrent build."""
    _publish_schema_changes()
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # Callers may own the transaction, so do not enter an autocommit block.
        index = _postgres_index()
        if index is not None:
            op.drop_index(_INDEX, table_name=_TABLE, schema=index[1], if_exists=True)
    elif sa.inspect(bind).has_index(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
        _publish_schema_changes()


def downgrade() -> None:
    """Restore the original index from its frozen definition."""
    _publish_schema_changes()
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # Rebuild within the caller's transaction, including an invalid leftover.
        index = _postgres_index()
        if index is not None and not index[0]:
            op.drop_index(_INDEX, table_name=_TABLE, schema=index[1])
        if index is None or not index[0]:
            op.create_index(_INDEX, _TABLE, _COLUMNS)
    elif not sa.inspect(bind).has_index(_TABLE, _INDEX):
        op.create_index(_INDEX, _TABLE, _COLUMNS)
        _publish_schema_changes()
