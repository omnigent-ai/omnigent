"""Add offers that hand a project to another of its members, and their history.

Revision ID: 2559190c1924
Revises: bbf8dcdfaedb

Adds the ``project_ownership_transfers`` table: one row per offer, open or
resolved, keyed by project. No existing rows change.

Rollback: older binaries ignore the table. Open offers then can't be accepted,
and completed handovers stay done, because they changed ``projects.user_id``
directly. Downgrade drops the table, discarding open offers and the handover
history. Each step checks first, so a run interrupted after MySQL committed the
table can run again and add the index.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16
from omnigent.db.envelope import EnvelopedJSON

revision: str = "2559190c1924"
down_revision: str | None = "bbf8dcdfaedb"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_ownership_transfers"
_INDEX = "ix_project_ownership_transfers_recipient"


def upgrade() -> None:
    """Create the table, then its recipient index, skipping whichever already exists."""
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("id", Uuid16(), nullable=False),
            sa.Column("from_user_id", sa.String(128), nullable=False),
            sa.Column("to_user_id", sa.String(128), nullable=False),
            sa.Column("old_owner_role", sa.String(16), nullable=False),
            sa.Column(
                "keep_old_owner_approver",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("expires_at", sa.BigInteger(), nullable=False),
            sa.Column("resolved_at", sa.BigInteger(), nullable=True),
            sa.Column("resolved_by", sa.String(128), nullable=True),
            sa.Column("summary", EnvelopedJSON(8191), nullable=True),
            sa.PrimaryKeyConstraint("workspace_id", "project_id", "id"),
        )
        inspector = sa.inspect(op.get_bind())
    if _INDEX not in {index["name"] for index in inspector.get_indexes(_TABLE)}:
        op.create_index(_INDEX, _TABLE, ["workspace_id", "to_user_id", "status"])


def downgrade() -> None:
    """Drop the table, with every open offer and the handover history."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
