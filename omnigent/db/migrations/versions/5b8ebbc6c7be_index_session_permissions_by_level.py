"""Index a session's grants by level.

Revision ID: 5b8ebbc6c7be
Revises: 403709079de4

Support the session owner lookup with (workspace_id, conversation_id, level,
user_id): it seeks one level of one session's grants in user_id order instead of
reading the whole grant set. The trailing user_id completes the primary key.
Keep ix_session_permissions_conversation_id: grant listings and the bounded
owner preview page a session's grants by user_id across every level, which this
index cannot serve.

This is a non-partial index on SQLite, PostgreSQL, MySQL, and CockroachDB.
PostgreSQL builds it online and safely retries an interrupted concurrent build.
Other engines use a plain build that can block writes. Every grant insert and
delete maintains one more index entry; a level change moves the entry. The
build scans the existing table, so schedule the schema deployment separately
from the callers that will rely on the index. Adding the index alone changes no
application behavior.

Deploy before switching the owner lookup. Disable that lookup before
downgrading; rollback removes only the index and preserves every grant. Before
starting an older build that does not recognize this revision, downgrade with
this build first. Existence checks allow retries after committed, unstamped DDL.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5b8ebbc6c7be"
down_revision: str | None = "403709079de4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "session_permissions"
_INDEX = "ix_session_permissions_conversation_level"
_COLUMNS = ["workspace_id", "conversation_id", "level", "user_id"]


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
    """Remove only the index, preserving every grant."""
    _publish_schema_changes()
    if op.get_bind().dialect.name == "postgresql":
        index = _postgres_index()
        if index is not None:
            op.drop_index(_INDEX, table_name=_TABLE, schema=index[1])
    elif sa.inspect(op.get_bind()).has_index(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
        _publish_schema_changes()
