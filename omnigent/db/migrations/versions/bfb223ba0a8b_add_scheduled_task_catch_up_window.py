"""Add the window in which a scheduled task catches up a missed run.

Revision ID: bfb223ba0a8b
Revises: c4f825f5c11a

``catch_up_window_seconds`` is how long after a firing missed while the task's
host was offline the scheduler still runs it once, when the host is back. NULL,
the default for every existing task, keeps today's behavior: a missed firing
stays missed. The index lets the scheduler find the few tasks that opted in.
Downgrade drops the index and the column; an older binary ignores both.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "bfb223ba0a8b"
down_revision: str | None = "c4f825f5c11a"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Add the nullable window and its index."""
    with op.batch_alter_table("scheduled_tasks") as batch:
        batch.add_column(sa.Column("catch_up_window_seconds", sa.Integer(), nullable=True))
        batch.create_index(
            "ix_scheduled_tasks_catch_up",
            ["catch_up_window_seconds", "workspace_id", "id"],
        )


def downgrade() -> None:
    """Drop the index and the window."""
    with op.batch_alter_table("scheduled_tasks") as batch:
        batch.drop_index("ix_scheduled_tasks_catch_up")
        batch.drop_column("catch_up_window_seconds")
