"""merge mobile push heads after 6f11

25082a793c5d already joins the mobile push branch with 2f989bb985f7; upstream's
project ticket number schema revision (6f11a0d98172) grew from 2f989bb985f7, so
the two heads are joined here.

Revision ID: aa4d30d1f26f
Revises: 25082a793c5d, 6f11a0d98172
Create Date: 2026-12-09 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "aa4d30d1f26f"
down_revision: str | Sequence[str] | None = ("25082a793c5d", "6f11a0d98172")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
