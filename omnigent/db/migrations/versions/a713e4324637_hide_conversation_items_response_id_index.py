"""Hide the response-id conversation item index before it is dropped.

Revision ID: a713e4324637
Revises: 5edec2531dd2

ix_conversation_items_response_position (revision 5edec2531dd2) serves every
query that ix_conversation_items_response_id served, so this revision makes the
older index invisible to the optimizer on MySQL and CockroachDB. The index is
still maintained, so making it visible again is instant if a query regresses. A
later revision drops it after an observation period. PostgreSQL and SQLite have
no invisible indexes; there this revision changes nothing. Fresh CockroachDB
databases are built from the models and stamped, and a separately configured
conversation database uses create_all; both keep the index visible until the drop.

Deploy after the application orders pending-input settlement by (position, id);
an older settlement read still works but sorts its at most 101 rows. Downgrade
makes the index visible again and keeps every conversation item.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a713e4324637"
down_revision: str | None = "5edec2531dd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "conversation_items"
_OLD_INDEX = "ix_conversation_items_response_id"
_NEW_INDEX = "ix_conversation_items_response_position"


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
    inspector = sa.inspect(bind)
    if not inspector.has_index(_TABLE, _OLD_INDEX):
        return
    # Never hide the only index that serves the pending-input reads.
    if not visible and not inspector.has_index(_TABLE, _NEW_INDEX):
        raise RuntimeError(f"{_NEW_INDEX} must exist before {_OLD_INDEX} is hidden")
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


def upgrade() -> None:
    """Hide the response-id index from the optimizer, keeping it maintained."""
    _publish_schema_changes()
    _set_old_visibility(False)


def downgrade() -> None:
    """Make the response-id index visible again."""
    _publish_schema_changes()
    _set_old_visibility(True)
