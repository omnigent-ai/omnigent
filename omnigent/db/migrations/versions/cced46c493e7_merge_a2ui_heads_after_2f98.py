"""merge a2ui heads after 2f98

a21c0e5f7a02 continues the A2UI tables from 7a1d9c4e82b6; upstream's exact
ticket owner id revision (2f989bb985f7) also grew from 7a1d9c4e82b6, so the
two heads are joined here.

Revision ID: cced46c493e7
Revises: a21c0e5f7a02, 2f989bb985f7
Create Date: 2026-12-04 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "cced46c493e7"
down_revision: str | Sequence[str] | None = ("a21c0e5f7a02", "2f989bb985f7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
