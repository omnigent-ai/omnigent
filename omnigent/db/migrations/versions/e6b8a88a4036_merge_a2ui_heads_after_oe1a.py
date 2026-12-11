"""merge a2ui heads after oe1a

2cf040a8b4fe already joins the A2UI tables with 6f11a0d98172; upstream's
conversation external-session index revision (oe1a2b3c4d5f) grew from 6f11a0d98172,
so the two heads are joined here.

Revision ID: e6b8a88a4036
Revises: 2cf040a8b4fe, oe1a2b3c4d5f
Create Date: 2026-12-11 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "e6b8a88a4036"
down_revision: str | Sequence[str] | None = ("2cf040a8b4fe", "oe1a2b3c4d5f")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
