"""Hold routine ticket turns for a project's roles until its digest interval is up.

Revision ID: 303e10537cb3
Revises: e669ed1d6da3

Adds the ``project_role_wake_holds`` table. With a project's ``role_wake_digest``
setting on, routine turns for a role wait here and go out together as one turn. Nothing
is written while the setting is off.

Rollback: an older binary refuses to start on this revision, so downgrade first.
Downgrade drops the table with any turns still held in it, so turn the setting off and
wait one interval first; with the setting off every turn is delivered at once and the
table drains. An older server that was already running when this ran keeps working,
since it never reads the table.

Each step checks first, so a run interrupted after MySQL committed the table can run
again.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from omnigent.db.compression import CompressedText
from omnigent.db.db_models import Uuid16

revision: str = "303e10537cb3"
down_revision: str | None = "e669ed1d6da3"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_role_wake_holds"


def upgrade() -> None:
    """Create the table."""
    if _TABLE not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            _TABLE,
            # Not auto-incrementing, so MySQL stores workspace 0 as given.
            sa.Column("workspace_id", sa.BigInteger(), nullable=False, autoincrement=False),
            sa.Column("session_id", Uuid16(), nullable=False),
            sa.Column("stable_id", sa.String(length=32), nullable=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("user_id", sa.String(length=128), nullable=True),
            sa.Column("identity_id", Uuid16(), nullable=True),
            sa.Column("text", CompressedText(), nullable=False),
            sa.Column("sequence", sa.BigInteger(), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("deliver_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "session_id", "stable_id"),
        )


def downgrade() -> None:
    """Drop the table and any turns still held in it."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
