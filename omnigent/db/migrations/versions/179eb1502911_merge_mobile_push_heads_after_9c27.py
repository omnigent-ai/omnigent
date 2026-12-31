"""merge mobile push heads after 9c27

a91eb3f04160 already joins the mobile push branch with 3fd1939f09ed; upstream's
pending_elicitation_since chain (9c27d4e8b6a1) grew from 3fd1939f09ed, so the
two heads are joined here.

Revision ID: 179eb1502911
Revises: a91eb3f04160, 9c27d4e8b6a1
Create Date: 2026-12-30 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "179eb1502911"
down_revision: str | Sequence[str] | None = ("a91eb3f04160", "9c27d4e8b6a1")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
