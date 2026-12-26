"""Index each user's hosts by status and last-seen time for the online host list.

Revision ID: hh2a7c4e9f13
Revises: oe1a2b3c4d5f

``GET /v1/hosts?status=online`` pages one user's live hosts newest first. This index
holds the filter (workspace, user, status), the ``updated_at`` range for the liveness
cutoff and cursor, and ``host_id`` as the tie-break, so a page reads O(limit) rows
however many offline hosts the user has stored.

Deployment: additive; older application code ignores it. Deploy this migration before the
application release that pages online hosts: on MySQL that query names this index in a
``FORCE INDEX`` hint. Roll back in the reverse order, application first. On PostgreSQL it
builds ``CONCURRENTLY`` so host writes continue during the build, and a rerun keeps a valid
index and rebuilds one a failed build left invalid. The downgrade drops only the index.

Write cost: ``updated_at`` is in the key, so each host heartbeat (one per connected host
every ``PING_INTERVAL_S``, 30 s) also moves that host's entry in this index, as connect and
disconnect writes do. On PostgreSQL those updates are no longer HOT, so each one also adds
an entry to every other index on ``hosts``.
"""

import sqlalchemy as sa
from alembic import op

revision = "hh2a7c4e9f13"
down_revision = "oe1a2b3c4d5f"
branch_labels = None
depends_on = None

_INDEX = "ix_hosts_user_status_updated"
_TABLE = "hosts"
_COLUMNS = ["workspace_id", "user_id", "status", "updated_at", "host_id"]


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
    op.drop_index(_INDEX, table_name=_TABLE)
