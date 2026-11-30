"""Add the project role a scheduled task runs as.

Revision ID: c4f825f5c11a
Revises: c9e5a3b7d2f4

``project_identity_id`` names the project role (``project_identities.id``) whose
persona each run takes, in a fresh side chat of the role's current session. It
relates to that table with no database foreign key. Existing tasks that continue
a role's current session in the same project are bound to that role. Their
``session_mode`` and ``session_id`` are left as they are, so an older binary keeps
continuing the role's session. Downgrade drops the column and the binding.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "c4f825f5c11a"
down_revision: str | None = "c9e5a3b7d2f4"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# SCHEDULED_TASK_SESSION_MODE's stable code for "continue".
_CONTINUE = 2


def upgrade() -> None:
    """Add the nullable role and bind tasks that continue a role's session."""
    with op.batch_alter_table("scheduled_tasks") as batch:
        batch.add_column(sa.Column("project_identity_id", Uuid16(), nullable=True))
    op.execute(
        sa.text(
            """
            UPDATE scheduled_tasks
            SET project_identity_id = (
                SELECT project_identities.id FROM project_identities
                WHERE project_identities.workspace_id = scheduled_tasks.workspace_id
                  AND project_identities.project_id = scheduled_tasks.project_id
                  AND project_identities.active_session_id = scheduled_tasks.session_id
            )
            WHERE session_mode = :continue_mode
              AND project_id IS NOT NULL
              AND session_id IS NOT NULL
            """
        ).bindparams(continue_mode=_CONTINUE)
    )


def downgrade() -> None:
    """Drop the role."""
    with op.batch_alter_table("scheduled_tasks") as batch:
        batch.drop_column("project_identity_id")
