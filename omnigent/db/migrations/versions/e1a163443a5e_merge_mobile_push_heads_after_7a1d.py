"""merge mobile push heads after 7a1d

fc9018150b8c already joins the mobile push branch at 130b0e8d0e13; upstream's
project-scoped agents, beta index and ticket-filter tables (84d572255c16,
b6331f2646e7, 46dcd45ae38a, c4e8a136d702, e65ac7910b42) grew from
130b0e8d0e13 and continue to 7a1d9c4e82b6, so the two heads are joined here.

Revision ID: e1a163443a5e
Revises: fc9018150b8c, 7a1d9c4e82b6
Create Date: 2026-12-03 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "e1a163443a5e"
down_revision: str | Sequence[str] | None = ("fc9018150b8c", "7a1d9c4e82b6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
