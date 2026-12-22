"""Add per-responder ticket ask records.

Revision ID: a6c29f4d8e31
Revises: c41f7a92d5b6

One record belongs to one workspace, ticket ask event and responder. The unique
key makes delivery retries idempotent while allowing a later ask its own record.
The viewer index serves workspace/responder/state equality and newest-first
updated_at/id keyset pages. The unique key's workspace/project/ticket prefix
also supports future ticket cleanup in bounded ask_event_id/responder_id pages.

Deploy before the gated readers and writers; no application code uses this table
yet, and there is no backfill. Roll back table-using code before downgrading with
a build that knows this revision. Downgrade drops the table and all its records.
A rerun skips the table and index when they already exist.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARCHAR

from omnigent.db.db_models import Uuid16

revision: str = "a6c29f4d8e31"
down_revision: str | None = "c41f7a92d5b6"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_ticket_ask_records"
_VIEWER_INDEX = "ix_project_ticket_ask_records_responder_state_updated"


def _sqlite_checks() -> list[sa.CheckConstraint]:
    """Bound values on SQLite and D1, which do not enforce declared types or lengths."""
    if op.get_bind().dialect.name not in {"sqlite", "cloudflare_d1"}:
        return []
    bounds = [
        ("responder_id", "length(CAST(responder_id AS BLOB)) <= 1024", "bytes"),
        *(
            (column, f"length(CAST({column} AS BLOB)) = 16", "uuid")
            for column in ("id", "project_id", "ticket_id", "ask_event_id")
        ),
        *(
            (column, f"typeof({column}) = 'integer'", "integer")
            for column in ("workspace_id", "state", "created_at", "updated_at", "done_at")
        ),
    ]
    return [
        sa.CheckConstraint(
            f"{column} IS NULL OR {condition}", name=f"ck_{_TABLE}_{column}_{suffix}"
        )
        for column, condition, suffix in bounds
    ]


def upgrade() -> None:
    """Create ask records and the viewer's newest-first page index."""
    offline = op.get_context().as_sql
    if offline or not sa.inspect(op.get_bind()).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("id", Uuid16(), nullable=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("ticket_id", Uuid16(), nullable=False),
            # Match ticket owner/requester width, with exact comparison on MySQL.
            sa.Column(
                "responder_id",
                sa.String(256).with_variant(
                    VARCHAR(256, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
                ),
                nullable=False,
            ),
            sa.Column("ask_event_id", Uuid16(), nullable=False),
            # Open = 1, done = 2. Every value is supplied by the application.
            sa.Column("state", sa.SmallInteger(), nullable=False),
            # Unix epoch seconds; done_at is NULL until the record is done.
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.Column("done_at", sa.BigInteger(), nullable=True),
            sa.PrimaryKeyConstraint("workspace_id", "id"),
            sa.CheckConstraint("state IN (1, 2)", name="ck_project_ticket_ask_records_state"),
            *_sqlite_checks(),
            sa.UniqueConstraint(
                "workspace_id",
                "project_id",
                "ticket_id",
                "ask_event_id",
                "responder_id",
                name="uq_project_ticket_ask_records_ask_responder",
            ),
        )
    if offline or not sa.inspect(op.get_bind()).has_index(_TABLE, _VIEWER_INDEX):
        op.create_index(
            _VIEWER_INDEX,
            _TABLE,
            ["workspace_id", "responder_id", "state", "updated_at", "id"],
            unique=False,
        )


def downgrade() -> None:
    """Drop only the ask-record index and table, including their constraints and data."""
    offline = op.get_context().as_sql
    if not offline and not sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    if offline or sa.inspect(op.get_bind()).has_index(_TABLE, _VIEWER_INDEX):
        op.drop_index(_VIEWER_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
