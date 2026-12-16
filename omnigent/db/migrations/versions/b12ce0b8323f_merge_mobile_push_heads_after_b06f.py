"""merge mobile push heads after b06f

8500743f84be already joins the mobile push branch with oe1a2b3c4d5f; upstream's
owner-team revisions (0bd57760efae, b06f7f99c355) grew from oe1a2b3c4d5f,
so the two heads are joined here.

Revision ID: b12ce0b8323f
Revises: 8500743f84be, b06f7f99c355
Create Date: 2026-12-16 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "b12ce0b8323f"
down_revision: str | Sequence[str] | None = ("8500743f84be", "b06f7f99c355")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
