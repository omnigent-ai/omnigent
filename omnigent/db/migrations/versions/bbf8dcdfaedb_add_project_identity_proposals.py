"""Add proposed role personas and Lead charters that wait for the project owner.

Revision ID: bbf8dcdfaedb
Revises: bf6f2b45633b

Adds the ``project_identity_proposals`` table: one row per pending proposal,
listed per project oldest first. No data changes.

Rollback: older binaries ignore the table, so personas and the Lead charter are
untouched and pending proposals simply don't show. Downgrade drops the table,
discarding proposals nobody accepted. Each step checks first, so a run
interrupted after MySQL committed the table can run again and add the index.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.db_models import Uuid16

revision: str = "bbf8dcdfaedb"
down_revision: str | None = "bf6f2b45633b"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_identity_proposals"
_INDEX = "ix_project_identity_proposals_created"


def upgrade() -> None:
    """Create the table, then its listing index, skipping whichever already exists."""
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("id", Uuid16(), nullable=False),
            sa.Column("identity_id", sa.String(64), nullable=False),
            sa.Column("instructions", BoundedBinary(16383), nullable=False),
            sa.Column("reason", BoundedBinary(8191), nullable=False),
            sa.Column("base_hash", sa.String(64), nullable=False),
            sa.Column("created_by_user_id", sa.String(256), nullable=True),
            sa.Column("created_by_session_id", Uuid16(), nullable=True),
            sa.Column("ticket_id", Uuid16(), nullable=True),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "project_id", "id"),
        )
        inspector = sa.inspect(op.get_bind())
    if _INDEX not in {index["name"] for index in inspector.get_indexes(_TABLE)}:
        op.create_index(_INDEX, _TABLE, ["workspace_id", "project_id", "created_at", "id"])


def downgrade() -> None:
    """Drop the table and every pending proposal in it."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
