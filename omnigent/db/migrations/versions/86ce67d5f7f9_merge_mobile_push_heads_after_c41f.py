"""merge mobile push heads after c41f

b12ce0b8323f already joins the mobile push branch with b06f7f99c355; upstream's
scheduled-task policies revision (c41f7a92d5b6) grew from b06f7f99c355,
so the two heads are joined here.

Revision ID: 86ce67d5f7f9
Revises: b12ce0b8323f, c41f7a92d5b6
Create Date: 2026-12-18 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "86ce67d5f7f9"
down_revision: str | Sequence[str] | None = ("b12ce0b8323f", "c41f7a92d5b6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
