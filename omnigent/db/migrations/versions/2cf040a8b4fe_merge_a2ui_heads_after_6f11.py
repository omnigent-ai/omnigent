"""merge a2ui heads after 6f11

cced46c493e7 already joins the A2UI tables with 2f989bb985f7; upstream's project
ticket number schema revision (6f11a0d98172) grew from 2f989bb985f7, so the two
heads are joined here.

Revision ID: 2cf040a8b4fe
Revises: cced46c493e7, 6f11a0d98172
Create Date: 2026-12-09 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "2cf040a8b4fe"
down_revision: str | Sequence[str] | None = ("cced46c493e7", "6f11a0d98172")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
