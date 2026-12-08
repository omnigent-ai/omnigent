"""Let a project role set the context size at which its session compacts.

Revision ID: e669ed1d6da3
Revises: 38e0276b368c

Adds nullable integer ``project_identities.compact_tokens``: the token count at
which the role's session compacts its context. NULL means the role sets none,
which every existing role starts with. No data changes.

Rollback: older binaries ignore the column, so roles keep their other settings.
Downgrade drops the column and the values it holds. The upgrade checks first, so
it can run again after an interrupted run.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e669ed1d6da3"
down_revision: str | None = "38e0276b368c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("project_identities")}
    if "compact_tokens" not in columns:
        op.add_column(
            "project_identities", sa.Column("compact_tokens", sa.Integer(), nullable=True)
        )


def downgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("project_identities")}
    if "compact_tokens" in columns:
        with op.batch_alter_table("project_identities") as batch:
            batch.drop_column("compact_tokens")
