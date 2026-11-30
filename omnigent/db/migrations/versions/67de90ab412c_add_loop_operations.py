"""Add indexed recovery records for loop lifecycle operations.

Revision ID: 67de90ab412c
Revises: 47d3e8fc3e25
"""

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision = "67de90ab412c"
down_revision = "47d3e8fc3e25"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "loop_operations",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("request_id", Uuid16(), nullable=False),
        sa.Column("session_id", Uuid16(), nullable=False),
        sa.Column("user_id", sa.String(256), nullable=True),
        sa.Column("kind", sa.SmallInteger(), nullable=False),
        sa.Column("phase", sa.SmallInteger(), nullable=False),
        sa.Column("target_id", Uuid16(), nullable=False),
        sa.Column("previous_timer_id", Uuid16(), nullable=True),
        sa.Column("source_runner_id", sa.String(128), nullable=True),
        sa.Column("marker", sa.String(512), nullable=True),
        sa.Column("deadline", sa.BigInteger(), nullable=False),
        sa.Column("next_attempt_at", sa.BigInteger(), nullable=False),
        sa.Column("lease_token", Uuid16(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "uq_loop_operations_request",
        "loop_operations",
        ["workspace_id", "request_id"],
        unique=True,
    )
    op.create_index(
        "ix_loop_operations_due",
        "loop_operations",
        ["phase", "next_attempt_at", "workspace_id", "id"],
    )


def downgrade() -> None:
    op.drop_table("loop_operations")
