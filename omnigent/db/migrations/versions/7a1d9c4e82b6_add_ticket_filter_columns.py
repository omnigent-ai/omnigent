"""Add nullable ticket filter columns and indexes without changing ticket data.

Revision ID: 7a1d9c4e82b6
Revises: e65ac7910b42

Server-side lanes and filters will use these columns in a later release. The
model defers them and omits unset values from inserts so existing ticket code
also works before this revision is applied. Every DDL step checks the schema
so an interrupted or unstamped attempt can be retried.

Roll back filter-using application code before downgrading. SQLite and D1
downgrades remove the new indexes but retain the nullable columns, checks and
values, which older stores ignore. Physical removal would require a table
rebuild; defer that destructive cleanup to a separately staged migration.
"""

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "7a1d9c4e82b6"
down_revision: str | None = "e65ac7910b42"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_tickets"
_COLUMNS = (("owner_id", sa.String(256)), ("assignee_id", Uuid16()), ("kind", sa.String(64)))
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_SQLITE_BOUNDS = {
    "owner_id": ("bytes", "<= 1024"),
    "assignee_id": ("uuid", "= 16"),
    "kind": ("bytes", "<= 256"),
}
_INDEXES = (
    ("ix_project_tickets_owner", "owner_id"),
    ("ix_project_tickets_assignee", "assignee_id"),
    ("ix_project_tickets_kind", "kind"),
)


def _publish_schema_changes() -> None:
    """Commit each CockroachDB schema step before starting the next one."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _postgres_index(name: str) -> tuple[bool, str] | None:
    return (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, n.nspname FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
            ),
            {"table": _TABLE, "name": name},
        )
        .tuples()
        .one_or_none()
    )


def upgrade() -> None:
    _publish_schema_changes()
    for name, column_type in _COLUMNS:
        if name not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}:
            if op.get_bind().dialect.name in _SQLITE_FAMILY:
                suffix, bound = _SQLITE_BOUNDS[name]
                sql_type = "BLOB" if name == "assignee_id" else str(column_type)
                # Inline checks preserve the table and match sqlite_value_checks.
                op.execute(
                    f"ALTER TABLE {_TABLE} ADD COLUMN {name} {sql_type} "
                    f"CONSTRAINT ck_{_TABLE}_{name}_{suffix} "
                    f"CHECK ({name} IS NULL OR length(CAST({name} AS BLOB)) {bound})"
                )
            else:
                op.add_column(_TABLE, sa.Column(name, column_type, nullable=True))
            _publish_schema_changes()
    for name, value in _INDEXES:
        columns = ["workspace_id", "project_id", value, "stage_id", "created_at", "id"]
        if op.get_bind().dialect.name == "postgresql":
            # Inspect inside the block so the read cannot start an unowned transaction.
            with op.get_context().autocommit_block():
                index = _postgres_index(name)
                if index is not None and not index[0]:
                    op.drop_index(
                        name, table_name=_TABLE, schema=index[1], postgresql_concurrently=True
                    )
                if index is None or not index[0]:
                    op.create_index(name, _TABLE, columns, postgresql_concurrently=True)
        elif not sa.inspect(op.get_bind()).has_index(_TABLE, name):
            op.create_index(name, _TABLE, columns)
            _publish_schema_changes()


def downgrade() -> None:
    _publish_schema_changes()
    bind = op.get_bind()
    # The caller may own the PostgreSQL transaction; ordinary drops stay inside it.
    for name, _ in reversed(_INDEXES):
        if bind.dialect.name == "postgresql":
            index = _postgres_index(name)
            if index is not None:
                op.drop_index(name, table_name=_TABLE, schema=index[1])
        elif sa.inspect(bind).has_index(_TABLE, name):
            op.drop_index(name, table_name=_TABLE)
            _publish_schema_changes()
    if bind.dialect.name in _SQLITE_FAMILY:
        # Older stores ignore these nullable columns. Keep the table and data
        # intact instead of performing an unbounded, interruption-prone copy.
        return
    existing = {column["name"] for column in sa.inspect(bind).get_columns(_TABLE)}
    for name, _ in reversed(_COLUMNS):
        if name in existing:
            with op.batch_alter_table(_TABLE, recreate="never") as batch_op:
                batch_op.drop_column(name)
            _publish_schema_changes()
