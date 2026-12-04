"""merge mobile push heads after 2f98

e1a163443a5e already joins the mobile push branch with 7a1d9c4e82b6; upstream's
exact ticket owner id revision (2f989bb985f7) grew from 7a1d9c4e82b6, so the
two heads are joined here.

Revision ID: 25082a793c5d
Revises: e1a163443a5e, 2f989bb985f7
Create Date: 2026-12-04 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "25082a793c5d"
down_revision: str | Sequence[str] | None = ("e1a163443a5e", "2f989bb985f7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
