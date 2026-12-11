"""Index conversation metadata by external session id for session import dedup.

Deployment: additive; older application code ignores it. On PostgreSQL it
builds ``CONCURRENTLY`` so session writes continue during the build, and a
rerun keeps a valid index and rebuilds one a failed build left invalid.
"""

import sqlalchemy as sa
from alembic import op

revision = "oe1a2b3c4d5f"
down_revision = "6f11a0d98172"
branch_labels = None
depends_on = None

_INDEX = "ix_conversation_metadata_external_session_id"
_TABLE = "omnigent_conversation_metadata"
_COLUMNS = ["workspace_id", "external_session_id", "id"]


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
