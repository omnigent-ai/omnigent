"""Add a policies column to scheduled tasks.

Revision ID: c41f7a92d5b6
Revises: 6f11a0d98172

Adds a nullable ``policies`` column to ``scheduled_tasks``: the policies every
session a run starts is given, as a compressed JSON list of policy specs.
``NULL`` means none, which is how existing tasks behave. The column is never
filtered or indexed.

The value is opaque binary, so the column is a ``VARBINARY(8191)`` on MySQL and
a BLOB elsewhere, and the application checks the same cap on every write.
SQLite and Cloudflare D1 enforce no length, so there the column also gets a
CHECK on its size. With it, the table's declared row size on MySQL stays under
the 65,535-byte limit.

Additive, with no default and no backfill. Deploy it before the application
change that reads and writes the column; until then nothing uses it. Servers
already running keep working; an older server that starts after the migration
refuses the database revision it doesn't know. For rollback, stop every server
that has this migration, downgrade to ``6f11a0d98172`` with one of their
builds, then start the older release. The downgrade drops the column and every
task's saved policies with it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "c41f7a92d5b6"
down_revision: str | None = "6f11a0d98172"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# Dialects that store a value of any size in any column.
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_MAX_STORED_BYTES = 8_191
_SIZE_CHECK = "ck_scheduled_tasks_policies_bytes"


def upgrade() -> None:
    """Add policies to scheduled_tasks, leaving every existing task without any."""
    with op.batch_alter_table("scheduled_tasks") as batch:
        batch.add_column(
            sa.Column(
                "policies",
                sa.LargeBinary().with_variant(VARBINARY(_MAX_STORED_BYTES), "mysql"),
                nullable=True,
            )
        )
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            batch.create_check_constraint(
                _SIZE_CHECK,
                f"policies IS NULL OR length(CAST(policies AS BLOB)) <= {_MAX_STORED_BYTES}",
            )


def downgrade() -> None:
    """Remove policies from scheduled_tasks."""
    with op.batch_alter_table("scheduled_tasks") as batch:
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            # The rebuilt table would otherwise keep the CHECK on the dropped column.
            batch.drop_constraint(_SIZE_CHECK, type_="check")
        batch.drop_column("policies")
