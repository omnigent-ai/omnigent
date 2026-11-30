"""Remember each Slack thread's managed transport worker.

Revision ID: c9e5a3b7d2f4
Revises: c5e2a8f4d1b7
"""

import sqlalchemy as sa
from alembic import op

revision = "c9e5a3b7d2f4"
down_revision = "c5e2a8f4d1b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    binding_columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("project_slack_bindings")
    }
    if "thread_sync_cursor" not in binding_columns:
        op.add_column(
            "project_slack_bindings", sa.Column("thread_sync_cursor", sa.String(32), nullable=True)
        )
    columns = {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("project_slack_threads")
    }
    if "worker_session_id" not in columns:
        op.add_column(
            "project_slack_threads", sa.Column("worker_session_id", sa.String(64), nullable=True)
        )


def downgrade() -> None:
    # DROP COLUMN needs batch_alter_table on older SQLite.
    with op.batch_alter_table("project_slack_bindings") as batch_op:
        batch_op.drop_column("thread_sync_cursor")
    with op.batch_alter_table("project_slack_threads") as batch_op:
        batch_op.drop_column("worker_session_id")
