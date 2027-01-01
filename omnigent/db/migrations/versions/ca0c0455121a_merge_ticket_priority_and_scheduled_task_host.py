"""Merge the ticket priority and scheduled-task host index schema branches.

Revision ID: ca0c0455121a
Revises: 0d7f9b3e6a21, 28eafbe861ff

Both parent revisions remain unchanged. Upgrade and downgrade only reconcile
Alembic's version rows; the merge itself changes no application schema or data.
"""

from __future__ import annotations

revision: str = "ca0c0455121a"
down_revision: tuple[str, ...] = ("0d7f9b3e6a21", "28eafbe861ff")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent version markers without undoing either schema."""
