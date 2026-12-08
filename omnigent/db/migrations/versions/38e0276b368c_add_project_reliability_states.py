"""Keep the project reliability check's state in the database, so a restart resumes it.

Revision ID: 38e0276b368c
Revises: 556955b32afa

Adds the ``project_reliability_states`` table: one row per project, holding as JSON
the alerts the check already sent and the ladders it has in progress. Servers used to
keep this only in a local file, which a server with an ephemeral disk loses on every
restart.

Rollback: an older binary refuses to start on this revision, so downgrade first.
Downgrade drops the table. The server keeps writing the local file as well, so an
older binary resumes from that file where its disk kept it. An older server that was
already running when this ran keeps working, since it never reads the table.

Each step checks first, so a run interrupted after MySQL committed the table can run
again.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from omnigent.db.compression import CompressedText
from omnigent.db.db_models import Uuid16

revision: str = "38e0276b368c"
down_revision: str | None = "556955b32afa"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_reliability_states"


def upgrade() -> None:
    """Create the table."""
    if _TABLE not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            _TABLE,
            # Not auto-incrementing, so MySQL stores workspace 0 as given.
            sa.Column("workspace_id", sa.BigInteger(), nullable=False, autoincrement=False),
            sa.Column("project_id", Uuid16(), nullable=False),
            sa.Column("state", CompressedText(), nullable=False),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "project_id"),
        )


def downgrade() -> None:
    """Drop the table and the state it holds."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
