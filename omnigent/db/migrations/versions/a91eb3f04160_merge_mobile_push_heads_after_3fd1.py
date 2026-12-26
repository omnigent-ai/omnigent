"""merge mobile push heads after 3fd1

78f3bd86b684 already joins the mobile push branch with 4ba762d9ce13; upstream's
comment-only session permission revision (3fd1939f09ed) grew from 4ba762d9ce13,
so the two heads are joined here.

Revision ID: a91eb3f04160
Revises: 78f3bd86b684, 3fd1939f09ed
Create Date: 2026-12-25 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "a91eb3f04160"
down_revision: str | Sequence[str] | None = ("78f3bd86b684", "3fd1939f09ed")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
