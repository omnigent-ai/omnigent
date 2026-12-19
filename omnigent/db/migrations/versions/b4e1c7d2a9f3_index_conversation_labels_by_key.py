"""Index conversation labels by key so the pinned-sessions list stays fast.

Revision ID: b4e1c7d2a9f3
Revises: 2f989bb985f7

The primary key leads with ``conversation_id``, so a lookup by key alone (the
sidebar's ``pinned=true`` list) read every label in the workspace. PostgreSQL
builds concurrently; interrupted builds and unstamped DDL are retryable.

Additive: no code names the index, so running servers of any version ignore it
and schema and application deploy in either order. The rollback removes only
the index and preserves every label.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4e1c7d2a9f3"
down_revision: str | None = "2f989bb985f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_labels"
_NEW_INDEX = "ix_conversation_labels_key"
_COLUMNS = ["workspace_id", "key", "conversation_id"]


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
    """Add the label-key index, recovering interrupted concurrent builds."""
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
    """Remove only the label-key index, retaining all labels."""
    _publish_schema_changes()
    # A downgrade may run in a caller-owned transaction that Alembic cannot commit.
    if op.get_bind().dialect.name == "postgresql":
        index = _postgres_index()
        if index is not None:
            op.drop_index(_NEW_INDEX, table_name=_TABLE, schema=index[1])
    elif sa.inspect(op.get_bind()).has_index(_TABLE, _NEW_INDEX):
        op.drop_index(_NEW_INDEX, table_name=_TABLE)
        _publish_schema_changes()
