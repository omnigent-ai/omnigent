"""Add indexed recipient state for ticket handoffs.

Revision ID: a61f4c9d2e83
Revises: 7a1d9c4e82b6

The owner-first primary key supports exact recipient lookup and bounded ticket
cleanup. A pending-count index supports finding any pending recipient. Counts
and reply generations avoid scanning encrypted event payloads for membership.
No foreign keys or database defaults are added.

Deploy this additive schema before application code writes handoff receipts.
The preceding application has no handoff-recipient writer, so no backfill is
needed. Roll application code back first. With a revision-aware build, downgrade
before starting an older binary that rejects unknown revisions. Downgrade keeps
the table and its data; physical removal needs a separate staged cleanup.
"""

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16, sqlite_value_checks

revision: str = "a61f4c9d2e83"
down_revision: str | None = "7a1d9c4e82b6"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def _publish_schema_changes() -> None:
    if op.get_bind().dialect.name == "cockroachdb":
        op.get_bind().commit()
        op.get_bind().execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def upgrade() -> None:
    table = "project_ticket_handoffs"
    if not sa.inspect(op.get_bind()).has_table(table):
        op.create_table(
            table,
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("ticket_id", Uuid16(), nullable=False),
            sa.Column("session_id", Uuid16(), nullable=False),
            sa.Column("generation", sa.Integer(), nullable=False),
            sa.Column("pending_count", sa.Integer(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "project_id", "ticket_id", "session_id"),
            *sqlite_value_checks(
                table,
                uuids=("project_id", "ticket_id", "session_id"),
                integers=("workspace_id", "generation", "pending_count"),
            ),
        )
        _publish_schema_changes()
    index = "ix_project_ticket_handoffs_pending"
    if not sa.inspect(op.get_bind()).has_index(table, index):
        op.create_index(
            index,
            table,
            ["workspace_id", "project_id", "ticket_id", "pending_count", "session_id"],
        )
        _publish_schema_changes()


def downgrade() -> None:
    # Preserve recipient state until a separate staged removal establishes it is unused.
    pass
