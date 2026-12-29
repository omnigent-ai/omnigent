"""Index scheduled tasks by host so a host's pinned automations can be found directly.

Deployment: schema-only and additive; older application code ignores it. Deploy it
before any code that queries by host. On PostgreSQL it builds ``CONCURRENTLY`` so
task writes continue during the build, and a rerun keeps a valid index and rebuilds
one a failed build left invalid.
"""

import sqlalchemy as sa
from alembic import op

revision = "28eafbe861ff"
down_revision = "3fd1939f09ed"
branch_labels = None
depends_on = None

_INDEX = "ix_scheduled_tasks_host_id"
_TABLE = "scheduled_tasks"
_COLUMNS = ["workspace_id", "host_id", "id"]


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        # DDL can commit before the revision stamp, so a rerun keeps the index.
        if not sa.inspect(op.get_bind()).has_index(_TABLE, _INDEX):
            op.create_index(_INDEX, _TABLE, _COLUMNS)
        return
    # CONCURRENTLY can't run in a transaction; autocommit lets writers proceed.
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an INVALID index that IF NOT EXISTS would keep.
        invalid = (
            op.get_bind()
            .execute(
                sa.text(
                    "SELECT i.indexrelid::regclass::text FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                    "AND NOT i.indisvalid"
                ),
                {"table": _TABLE, "name": _INDEX},
            )
            .scalar()
        )
        if invalid:
            op.execute(f"DROP INDEX CONCURRENTLY {invalid}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON {_TABLE} ({', '.join(_COLUMNS)})"
        )


def downgrade() -> None:
    # The drop can commit before the revision stamp, so a rerun finds no index.
    if sa.inspect(op.get_bind()).has_index(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
