"""merge mobile push heads after 8e1a

4f1dfa40b1ab already joins the mobile push branch; upstream's 8e1a06fad781
grew from 47d3e8fc3e25 alongside it, so the two heads are joined here.

Revision ID: f0048e6acd11
Revises: 4f1dfa40b1ab, 8e1a06fad781
Create Date: 2026-12-01 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "f0048e6acd11"
down_revision: str | Sequence[str] | None = ("4f1dfa40b1ab", "8e1a06fad781")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
