"""merge mobile push heads after 130b

f0048e6acd11 already joins the mobile push branch at 8e1a06fad781; upstream's
factory and ticket-board tables (d708d1f74e10, 086cb9e32408) grew from
47d3e8fc3e25, merged with 8e1a06fad781 in 3fd40a1aedd8, and continue to
130b0e8d0e13, so the two heads are joined here.

Revision ID: fc9018150b8c
Revises: f0048e6acd11, 130b0e8d0e13
Create Date: 2026-12-02 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "fc9018150b8c"
down_revision: str | Sequence[str] | None = ("f0048e6acd11", "130b0e8d0e13")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
