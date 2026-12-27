"""Add the start of a session's pending-prompt period.

Revision ID: 9c27d4e8b6a1
Revises: 3fd1939f09ed

Ship before the application writer. Existing rows remain NULL until observed;
older writers can ignore the column. Roll back application readers and writers
before downgrading the schema, which discards the observed period starts.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c27d4e8b6a1"
down_revision: str | None = "3fd1939f09ed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("omnigent_conversation_metadata") as batch_op:
        batch_op.add_column(sa.Column("pending_elicitation_since", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("omnigent_conversation_metadata") as batch_op:
        batch_op.drop_column("pending_elicitation_since")
