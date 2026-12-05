"""join main's exact-ticket-owner-id migration after usage features

Revision ID: faff4ce8470c
Revises: 10181aec0f14, 2f989bb985f7
Create Date: 2026-12-04 11:00:23.399250
"""

from __future__ import annotations

from collections.abc import Sequence


# revision identifiers, used by Alembic.
revision: str = "faff4ce8470c"
down_revision: tuple[str, ...] = ("10181aec0f14", "2f989bb985f7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
