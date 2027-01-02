"""Add a nullable ticket ask timestamp and index without changing ticket data.

Revision ID: a6e8c20d5f91
Revises: 9c27d4e8b6a1

Apply this revision before deploying application code that writes ask_open_at.
A backfill runs only after every server writes the column. No application readers
or writers are introduced here. The model defers reads and omits unset values
from inserts. Every DDL step checks the schema so an interrupted or unstamped
attempt can be retried.

Roll back ask-using application code before downgrading. Run downgrade with a
revision-aware build before starting an older binary that rejects unknown revisions.
Compatibility rollback retains the column, check, index and values. Physical
cleanup requires a separate migration: establish that values are dispensable,
rename the column and observe before removal; stage index visibility where supported
and validate query compatibility before dropping the index.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "a6e8c20d5f91"
down_revision: str | None = "9c27d4e8b6a1"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_tickets"
_INDEX = "ix_project_tickets_ask_open"
_INDEX_COLUMNS = ["workspace_id", "project_id", "ask_open_at", "id"]
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})


def _publish_schema_changes() -> None:
    """Commit each CockroachDB schema step before starting the next one."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _postgres_index() -> tuple[bool, str] | None:
    return (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, n.nspname FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
            ),
            {"table": _TABLE, "name": _INDEX},
        )
        .tuples()
        .one_or_none()
    )


def upgrade() -> None:
    _publish_schema_changes()
    if "ask_open_at" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}:
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            # Inline checks preserve the table and match sqlite_value_checks.
            op.execute(
                f"ALTER TABLE {_TABLE} ADD COLUMN ask_open_at BIGINT "
                f"CONSTRAINT ck_{_TABLE}_ask_open_at_integer "
                "CHECK (ask_open_at IS NULL OR typeof(ask_open_at) = 'integer')"
            )
        else:
            op.add_column(
                _TABLE,
                sa.Column("ask_open_at", sa.BigInteger(), nullable=True),
            )
        _publish_schema_changes()
    if op.get_bind().dialect.name == "postgresql":
        # Inspect inside the block so the read cannot start an unowned transaction.
        with op.get_context().autocommit_block():
            index = _postgres_index()
            if index is not None and not index[0]:
                op.drop_index(
                    _INDEX, table_name=_TABLE, schema=index[1], postgresql_concurrently=True
                )
            if index is None or not index[0]:
                op.create_index(_INDEX, _TABLE, _INDEX_COLUMNS, postgresql_concurrently=True)
    elif not sa.inspect(op.get_bind()).has_index(_TABLE, _INDEX):
        op.create_index(_INDEX, _TABLE, _INDEX_COLUMNS)
        _publish_schema_changes()


def downgrade() -> None:
    # Compatibility rollback retains additive schema and data until staged cleanup.
    pass
