"""Index linked ticket sessions in chronological order.

Revision ID: e65ac7910b42
Revises: c4e8a136d702

Add the ticket prefix followed by (created_at, session_id), so notifications can
page newest links first without sorting every linked session. PostgreSQL builds
concurrently; interrupted builds and unstamped DDL are retryable.

Deploy before enabling the paginated notification consumer. Existing running
servers ignore the index. To restart an older release, stop newer servers and
downgrade with this build first. Disable the consumer before downgrading; the
rollback removes only the index and preserves every ticket/session link.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e65ac7910b42"
down_revision: str | None = "c4e8a136d702"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "project_ticket_sessions"
_NEW_INDEX = "ix_project_ticket_sessions_created"
_COLUMNS = ["workspace_id", "project_id", "ticket_id", "created_at", "session_id"]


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
    """Add the chronological link index, recovering interrupted concurrent builds."""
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
    """Remove only the chronological link index, retaining all links."""
    _publish_schema_changes()
    # A downgrade may run in a caller-owned transaction that Alembic cannot commit.
    if op.get_bind().dialect.name == "postgresql":
        index = _postgres_index()
        if index is not None:
            op.drop_index(_NEW_INDEX, table_name=_TABLE, schema=index[1])
    elif sa.inspect(op.get_bind()).has_index(_TABLE, _NEW_INDEX):
        op.drop_index(_NEW_INDEX, table_name=_TABLE)
        _publish_schema_changes()
