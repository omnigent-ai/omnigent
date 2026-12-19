"""add session_read_states table

Revision ID: 5c1956797b51
Revises: 2f989bb985f7
Create Date: 2026-12-07 00:00:00.000000

Adds ``session_read_states``, one row per user and session they have read or
marked unread. Read state held only in a server's memory is missing on another
replica and lost on restart; this table lets every replica and device share it.
The application deletes the rows with their session or user.

Additive and unused by earlier releases, so this schema can ship before the
application code that writes it. Rollout and rollback order:

- The upgrade runs at startup. A server started against the upgraded database
  needs a build that knows this revision; older builds refuse to start.
- To roll back to a build without this revision, first downgrade to
  ``2f989bb985f7`` with a build that knows it. The downgrade drops the table and
  every read state stored in it.

There are no foreign-key constraints (schema Rule R032).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar

from omnigent.db.db_models import Uuid16

revision: str = "5c1956797b51"
down_revision: str | None = "2f989bb985f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "session_read_states"
_INDEX = "ix_session_read_states_session_id"
# Dialects that store a value of any type in any column, and ignore VARCHAR lengths.
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_SQLITE_CHECKS = {
    # 128 characters at up to four bytes each.
    "ck_session_read_states_user_id_bytes": (
        "user_id IS NULL OR length(CAST(user_id AS BLOB)) <= 512"
    ),
    "ck_session_read_states_session_id_uuid": (
        "session_id IS NULL OR length(CAST(session_id AS BLOB)) = 16"
    ),
    "ck_session_read_states_workspace_id_integer": (
        "workspace_id IS NULL OR typeof(workspace_id) = 'integer'"
    ),
    "ck_session_read_states_last_seen_integer": (
        "last_seen IS NULL OR typeof(last_seen) = 'integer'"
    ),
    "ck_session_read_states_revision_integer": (
        "revision IS NULL OR typeof(revision) = 'integer'"
    ),
    "ck_session_read_states_unread_bool": "unread IN (0, 1)",
}


def upgrade() -> None:
    """Create the ``session_read_states`` table and index, skipping any that exist."""
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        _create_table(bind.dialect.name)
    # Finds every user's row for one session, to delete them with it.
    if not sa.inspect(bind).has_index(_TABLE, _INDEX):
        op.create_index(_INDEX, _TABLE, ["workspace_id", "session_id", "user_id"], unique=False)


def _create_table(dialect_name: str) -> None:
    checks = (
        [sa.CheckConstraint(sql, name=name) for name, sql in _SQLITE_CHECKS.items()]
        if dialect_name in _SQLITE_FAMILY
        else []
    )
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        # Compared exactly on MySQL, whose default collation ignores case and accents.
        sa.Column(
            "user_id",
            sa.String(128).with_variant(
                MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
            ),
            nullable=False,
        ),
        # The session's ID as 16 raw bytes (Uuid16), read back as bare hex.
        sa.Column("session_id", Uuid16(), nullable=False),
        # Unix epoch seconds.
        sa.Column("last_seen", sa.BigInteger(), nullable=False),
        sa.Column("unread", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        # Leads with workspace_id; the prefix serves one user's reads and deletes.
        sa.PrimaryKeyConstraint("workspace_id", "user_id", "session_id"),
        *checks,
    )


def downgrade() -> None:
    """Drop the ``session_read_states`` table and its index, if present."""
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
