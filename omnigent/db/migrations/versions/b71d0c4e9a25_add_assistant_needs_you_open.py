"""Add the assistant_needs_you_open table: the Needs-you items each person's list holds.

Revision ID: b71d0c4e9a25
Revises: df03eeed12b3

Otto's metrics compare each complete Needs-you read with the items the person's list held
before, so they can tell when an item clears and how long it waited. A row holds the hashed
item id, its kind and two times; no titles or text. Its primary key is
``(workspace_id, owner_user_id, item_key)``. Purely additive: only the metrics read it. The
upgrade checks the live schema first, so a retry after an interruption succeeds. The
downgrade drops the table and its rows.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar

revision: str = "b71d0c4e9a25"
down_revision: str | None = "df03eeed12b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "assistant_needs_you_open"


def _table_exists() -> bool:
    return _TABLE in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    """Create ``assistant_needs_you_open`` unless an interrupted run already did."""
    if _table_exists():
        return
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        # Exact comparison on MySQL, as assistant_profiles.owner_user_id does.
        sa.Column(
            "owner_user_id",
            sa.String(128).with_variant(
                MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
            ),
            nullable=False,
        ),
        sa.Column("item_key", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("waiting_since", sa.BigInteger(), nullable=False),
        sa.Column("listed_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint(
            "workspace_id", "owner_user_id", "item_key", name="pk_assistant_needs_you_open"
        ),
    )


def downgrade() -> None:
    """Drop ``assistant_needs_you_open`` and the open items it holds."""
    if _table_exists():
        op.drop_table(_TABLE)
