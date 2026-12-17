"""add browser_session_revocations table

Revision ID: 78e50b68412e
Revises: c41f7a92d5b6
Create Date: 2026-09-27 00:00:00.000000

Adds ``browser_session_revocations``: one row per browser session (``sid``)
ended by logout, kept until the session's absolute expiry so no replica, and
no restart, can accept or renew a cookie from that session again.

The table is brand-new, so it carries the tenant-partition ``workspace_id``
column as the leading primary-key member like every other table, no foreign
keys, and no SQL ``DEFAULT`` values: the application supplies every column.
The epoch-second columns are 64-bit, since ``expires_at`` follows an
operator-configurable session lifetime and can pass the 32-bit limit.

DDL can commit before the revision stamp, so the upgrade creates only what is
missing and the downgrade drops only what is there; either can be retried.

Deployment: purely additive. Nothing reads or writes the table until an
application release that records logouts ships, so this revision can be
applied, and rolled back, on its own. Apply it before that release; the
server also applies it on startup. Roll that release back before
downgrading this revision: it reads the table on every cookie-authenticated
request. As with every migration, a build that predates this revision
refuses to start against a database at it, so downgrade before rolling the
schema release back. The downgrade drops the table: done while the
application has recorded logouts, sessions logged out before it can be
accepted again until they expire, so rotate the session cookie secret or
wait out the maximum session lifetime. Deployments that apply schema
outside alembic must create the same table and index.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "78e50b68412e"
down_revision: str | None = "c41f7a92d5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "browser_session_revocations"
_EXPIRY_INDEX = "ix_browser_session_revocations_expires_at"


def upgrade() -> None:
    """Create the ``browser_session_revocations`` table and its expiry index."""
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("sid", sa.String(64), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("revoked_at", sa.BigInteger(), nullable=False),
            sa.Column("expires_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "sid"),
        )
    # Checked on its own: MySQL commits the table before the index is built.
    if not sa.inspect(op.get_bind()).has_index(_TABLE, _EXPIRY_INDEX):
        op.create_index(
            _EXPIRY_INDEX,
            _TABLE,
            ["workspace_id", "expires_at", "sid"],
            unique=False,
        )


def downgrade() -> None:
    """Drop the ``browser_session_revocations`` table, and its index with it."""
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
