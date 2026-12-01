"""Merge the Factory and scheduled-task notification schema branches.

Revision ID: 6a1e90c4d7b2
Revises: 086cb9e32408, 8e1a06fad781

Upgrade and downgrade reconcile only Alembic's version markers. Both parent
revisions and their schema operations remain unchanged.
"""

from __future__ import annotations

revision: str = "6a1e90c4d7b2"
down_revision: tuple[str, ...] = ("086cb9e32408", "8e1a06fad781")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent version markers without undoing either schema."""
