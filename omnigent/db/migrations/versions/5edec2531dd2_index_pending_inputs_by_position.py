"""Index conversation items by response id, then position.

Revision ID: 5edec2531dd2
Revises: oe1a2b3c4d5f

Add (workspace_id, conversation_id, response_id, position, id, created_at) so
the pending input page, which filters on the pending response id and orders by
(position, id), reads its rows in index order instead of sorting them. The index
ends with the full primary key. PostgreSQL builds concurrently; interrupted
builds and unstamped DDL are retryable.

Running servers ignore the index, and no application change depends on it.
Older releases reject this newer database revision, so to restart one, stop
newer servers and downgrade with this build first. The downgrade removes only
this index and keeps every conversation item.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5edec2531dd2"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_items"
_NEW_INDEX = "ix_conversation_items_response_position"
_COLUMNS = ["workspace_id", "conversation_id", "response_id", "position", "id", "created_at"]


def _publish_schema_changes() -> None:
    """Publish CockroachDB DDL before another schema step needs it."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        # The migration caller owns the transaction, so commit and reopen it.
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
            {"table": _TABLE, "name": _NEW_INDEX},
        )
        .tuples()
        .one_or_none()
    )


def upgrade() -> None:
    """Add the pending-order index, recovering interrupted concurrent builds."""
    _publish_schema_changes()
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # Inspect inside the block so the read cannot start an unowned transaction.
        with op.get_context().autocommit_block():
            index = _postgres_index()
            if index is not None and not index[0]:
                op.drop_index(
                    _NEW_INDEX, table_name=_TABLE, schema=index[1], postgresql_concurrently=True
                )
            if index is None or not index[0]:
                op.create_index(_NEW_INDEX, _TABLE, _COLUMNS, postgresql_concurrently=True)
    elif not sa.inspect(bind).has_index(_TABLE, _NEW_INDEX):
        op.create_index(_NEW_INDEX, _TABLE, _COLUMNS)
        _publish_schema_changes()


def downgrade() -> None:
    """Remove only the pending-order index, retaining every item."""
    _publish_schema_changes()
    # A downgrade may run in a caller-owned transaction that Alembic cannot commit.
    if op.get_bind().dialect.name == "postgresql":
        index = _postgres_index()
        if index is not None:
            op.drop_index(_NEW_INDEX, table_name=_TABLE, schema=index[1])
    elif sa.inspect(op.get_bind()).has_index(_TABLE, _NEW_INDEX):
        op.drop_index(_NEW_INDEX, table_name=_TABLE)
        _publish_schema_changes()
