"""merge mobile push heads after 4ba7

86ce67d5f7f9 already joins the mobile push branch with c41f7a92d5b6; upstream's
conversation-items pending index revision (4ba762d9ce13) grew from c41f7a92d5b6,
so the two heads are joined here.

Revision ID: 78f3bd86b684
Revises: 86ce67d5f7f9, 4ba762d9ce13
Create Date: 2026-12-23 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "78f3bd86b684"
down_revision: str | Sequence[str] | None = ("86ce67d5f7f9", "4ba762d9ce13")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
