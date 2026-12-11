"""Index saved inputs by status and submission order.

Revision ID: 4ba762d9ce13
Revises: oe1a2b3c4d5f

Support waiting-input reads, oldest-first failed-input retries, and the newest
failed-input preview with (workspace_id, conversation_id, response_id, status,
position, id, created_at). The trailing columns include the full primary key for
deterministic pagination. Keep the response-id index for ID-ordered traversals.

This is a non-partial index on SQLite, PostgreSQL, and MySQL. PostgreSQL builds
it online and safely retries an interrupted concurrent build. Other engines use
a plain build that can block writes. Every item insert maintains one more index
entry; status updates maintain it as well. The build scans the existing table,
so schedule the schema deployment separately from the callers that will rely on
the index. Adding the index alone changes no application behavior.

Existing split conversation databases need this index deployed separately;
metadata creation includes it only when creating a new table.

Deploy before switching saved-input readers. Disable those readers before
downgrading; rollback removes only the index and preserves every item. Before
starting an older build that does not recognize this revision, downgrade with
this build first. Existence checks allow retries after committed, unstamped DDL.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "4ba762d9ce13"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_items"
_INDEX = "ix_conversation_items_pending_status_position"
_COLUMNS = [
    "workspace_id",
    "conversation_id",
    "response_id",
    "status",
    "position",
    "id",
    "created_at",
]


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
    """Add the index, recovering interrupted PostgreSQL concurrent builds."""
    _publish_schema_changes()
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            index = _postgres_index()
            if index is not None and not index[0]:
                op.drop_index(
                    _INDEX, table_name=_TABLE, schema=index[1], postgresql_concurrently=True
                )
            if index is None or not index[0]:
                op.create_index(_INDEX, _TABLE, _COLUMNS, postgresql_concurrently=True)
    elif not sa.inspect(bind).has_index(_TABLE, _INDEX):
        op.create_index(_INDEX, _TABLE, _COLUMNS)
        _publish_schema_changes()


def downgrade() -> None:
    """Remove only the index, preserving every conversation item."""
    _publish_schema_changes()
    if op.get_bind().dialect.name == "postgresql":
        index = _postgres_index()
        if index is not None:
            op.drop_index(_INDEX, table_name=_TABLE, schema=index[1])
    elif sa.inspect(op.get_bind()).has_index(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
        _publish_schema_changes()
