"""Let the ``memories`` actor type name agent and project owners.

Revision ID: ab5e24533c15
Revises: c41f7a92d5b6

Widens ``ck_memories_actor_type`` from user alone to the user, agent and project
codes. Factory memory writes agent and project rows only when its scope is enabled,
so this revision can deploy before that code. Earlier releases only read and write
user rows, so they never see the new codes.

Downgrade keeps the wider check: an earlier release never writes a new code, and
narrowing the check would fail on any agent or project row that already exists.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "ab5e24533c15"
down_revision: str | None = "c41f7a92d5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "memories"
_CHECK = "ck_memories_actor_type"


def upgrade() -> None:
    """Allow the agent and project actor type codes alongside user."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_constraint(_CHECK, type_="check")
        batch_op.create_check_constraint(_CHECK, "actor_type IN (1, 2, 3)")


def downgrade() -> None:
    """Keep the wider check; see the module docstring."""
