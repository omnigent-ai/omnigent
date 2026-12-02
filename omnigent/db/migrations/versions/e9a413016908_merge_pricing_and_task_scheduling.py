"""Merge launch-pricing and task-scheduling schema branches."""

from collections.abc import Sequence

revision: str = "e9a413016908"
down_revision: tuple[str, ...] = ("130b0e8d0e13", "bd032f7c91e4")
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
