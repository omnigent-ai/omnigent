"""record each session's credential epoch and whether claims to be it need the credential

Revision ID: 5c21404be0f7
Revises: b71d0c4e9a25
Create Date: 2026-12-05 00:00:00.000000

Adds two nullable columns to ``omnigent_conversation_metadata``:

- ``requires_session_credential``: set once the session is bound to a runner that holds
  session credentials, and never cleared. NULL reads as false.
- ``session_credential_epoch``: bumped whenever the session's runner changes, so the old
  binding's credential stops verifying. NULL reads as 0.

Existing rows and earlier builds are unaffected. Each step checks the live schema first, so
a retried run succeeds.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "5c21404be0f7"
down_revision: str | None = "b71d0c4e9a25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "omnigent_conversation_metadata"


def _columns() -> list[sa.Column[Any]]:
    """Fresh column definitions; a column can join only one table."""
    return [
        sa.Column("requires_session_credential", sa.Boolean(), nullable=True),
        sa.Column("session_credential_epoch", sa.Integer(), nullable=True),
    ]


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add each nullable column that isn't there yet."""
    existing = _existing_columns()
    for column in _columns():
        if column.name not in existing:
            op.add_column(_TABLE, column)


def downgrade() -> None:
    """Drop each column that is still there."""
    present = [column.name for column in _columns() if column.name in _existing_columns()]
    if present:
        with op.batch_alter_table(_TABLE) as batch:
            for name in present:
                batch.drop_column(name)
