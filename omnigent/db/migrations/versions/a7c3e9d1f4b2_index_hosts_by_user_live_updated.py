"""Index hosts by owner, liveness and last update.

Revision ID: a7c3e9d1f4b2
Revises: 6f11a0d98172

``ix_hosts_user_live_updated`` serves ``list_hosts``, which returns a user's
hosts that are not soft-deleted, most recently updated first. Without it the
only usable index is ``uq_hosts_workspace_user_id_name``, so every call reads
the user's deleted hosts too and sorts the rows. The index is ``(workspace_id,
user_id, deleted_at, updated_at, host_id)``: non-unique, ascending (read
backward for the descending order) and holding the whole primary key.

Deployment: apply this migration before or after the matching server build;
no code depends on the index existing. Servers that migrate at startup do so on
their own. Building the index reads the ``hosts`` table, which holds one row per
host. Processes running an older build keep working on the migrated schema, but
an older build does not start on it: startup refuses a schema revision the
build does not know.

Rollback: stop the servers, downgrade with a build that includes this migration
(``OMNIGENT_DB_URL=<uri> alembic -c omnigent/db/alembic.ini downgrade
6f11a0d98172``), then start the older build. Downgrade only drops the index.
"""

from __future__ import annotations

from alembic import op

revision: str = "a7c3e9d1f4b2"
down_revision: str | None = "6f11a0d98172"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "hosts"
_INDEX = "ix_hosts_user_live_updated"


def upgrade() -> None:
    """Create the index that lists a user's live hosts by last update."""
    op.create_index(
        _INDEX,
        _TABLE,
        ["workspace_id", "user_id", "deleted_at", "updated_at", "host_id"],
    )


def downgrade() -> None:
    """Drop the index."""
    op.drop_index(_INDEX, table_name=_TABLE)
