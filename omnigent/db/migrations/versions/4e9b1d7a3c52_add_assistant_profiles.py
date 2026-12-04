"""Add the assistant_profiles table: one Otto session per person.

Revision ID: 4e9b1d7a3c52
Revises: 19178eacd332

The table binds each person (``owner_user_id``) to their current Otto session
(``session_id``, NULL while the first one is being created) and keeps Otto's
enabled flag, the position the person has seen up to, their settings, and timestamps. Its primary
key is ``(workspace_id, owner_user_id)``, so a concurrent first open cannot create a
second row. Purely additive: nothing else reads it until Otto is turned on. The
upgrade checks the live schema first, so a retry after an interruption succeeds.
The downgrade drops the table and its rows.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar

from omnigent.db.db_models import Uuid16

revision: str = "4e9b1d7a3c52"
down_revision: str | None = "19178eacd332"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "assistant_profiles"


def _table_exists() -> bool:
    return _TABLE in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    """Create ``assistant_profiles`` unless an interrupted run already did."""
    if _table_exists():
        return
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        # Exact comparison on MySQL, as project_tickets.owner_id does.
        sa.Column(
            "owner_user_id",
            sa.String(128).with_variant(
                MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
            ),
            nullable=False,
        ),
        # The current Otto session; NULL while the first one is being provisioned.
        sa.Column("session_id", Uuid16(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_seen_position", sa.Integer(), nullable=False, server_default="0"),
        # Otto's per-person settings, compressed JSON (CompressedText), read whole.
        sa.Column("settings", sa.LargeBinary(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_user_id", name="pk_assistant_profiles"),
    )


def downgrade() -> None:
    """Drop ``assistant_profiles`` and the Otto bindings it holds."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
