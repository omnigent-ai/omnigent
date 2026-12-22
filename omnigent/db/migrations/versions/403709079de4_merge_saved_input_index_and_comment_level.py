"""Merge the saved-input index and session comment-level schema branches.

Revision ID: 403709079de4
Revises: 4ba762d9ce13, d8dd558fda70

Both parent revisions start from c41f7a92d5b6 and remain unchanged, so a
database may have applied either one, both or neither. Upgrade and downgrade
only reconcile Alembic's version rows; the merge itself changes no application
schema or data.
"""

from __future__ import annotations

revision: str = "403709079de4"
down_revision: tuple[str, ...] = ("4ba762d9ce13", "d8dd558fda70")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent version markers without undoing either schema."""
