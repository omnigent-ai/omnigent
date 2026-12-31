"""Merge the Factory tables and scheduled-task notifications schema branches.

Revision ID: 3fd40a1aedd8
Revises: 086cb9e32408, 8e1a06fad781

Both parent revisions remain unchanged. Upgrade and downgrade only reconcile
Alembic's version rows; the merge itself changes no application schema or data.
"""

from __future__ import annotations

revision: str = "3fd40a1aedd8"
down_revision: tuple[str, ...] = ("086cb9e32408", "8e1a06fad781")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent version markers without undoing either schema."""
