"""Accept a third prompt_dispatch code: the runner accepted the prompt.

Revision ID: b7c4d9e2f1a3
Revises: oe1a2b3c4d5f

``scheduled_task_runs.prompt_dispatch`` gains ``accepted`` (3), recorded when
the runner takes the run's prompt while the task's trigger checks are enabled.
It is the affirmative delivery evidence a later check reads: a ``succeeded``
run without it proves nothing either way. The column's CHECK is widened to
``IN (1, 2, 3)``; older code that only writes 1 and 2 is unaffected.
"""

from alembic import op

revision = "b7c4d9e2f1a3"
down_revision = "oe1a2b3c4d5f"
branch_labels = None
depends_on = None

_TABLE = "scheduled_task_runs"
_CONSTRAINT = "ck_scheduled_task_runs_prompt_dispatch"


def upgrade() -> None:
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint(_CONSTRAINT, type_="check")
        batch.create_check_constraint(_CONSTRAINT, "prompt_dispatch IN (1, 2, 3)")


def downgrade() -> None:
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint(_CONSTRAINT, type_="check")
        batch.create_check_constraint(_CONSTRAINT, "prompt_dispatch IN (1, 2)")
