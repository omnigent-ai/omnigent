"""Add nullable ticket filter columns and indexes without changing ticket data.

Revision ID: 7a1d9c4e82b6
Revises: 130b0e8d0e13

Server-side lanes and filters will use these columns in a later release. The
model defers them and omits unset values from inserts so existing ticket code
also works before this revision is applied. Every DDL step checks the schema
so an interrupted or unstamped attempt can be retried.
"""

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "7a1d9c4e82b6"
down_revision: str | None = "130b0e8d0e13"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_tickets"
_REBUILD_TABLE = f"_alembic_tmp_{_TABLE}"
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
# The secondary indexes project_tickets has at 130b0e8d0e13. Both are non-unique
# and have no dialect options.
_PREVIOUS_INDEXES = (
    ("ix_project_tickets_created", ["workspace_id", "project_id", "created_at", "id"]),
    ("ix_project_tickets_stage", ["workspace_id", "project_id", "stage_id", "created_at", "id"]),
)


def _publish_schema_changes() -> None:
    """Commit each CockroachDB schema step before starting the next one."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _postgres_index_valid(name: str) -> bool | None:
    return (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
            ),
            {"table": _TABLE, "name": name},
        )
        .scalar()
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
                valid = _postgres_index_valid(name)
                if valid is False:
                    op.drop_index(name, table_name=_TABLE, postgresql_concurrently=True)
                if valid is not True:
                    op.create_index(name, _TABLE, columns, postgresql_concurrently=True)
        elif not sa.inspect(op.get_bind()).has_index(_TABLE, name):
            op.create_index(name, _TABLE, columns)
            _publish_schema_changes()


def downgrade() -> None:
    _publish_schema_changes()
    bind = op.get_bind()
    on_sqlite = bind.dialect.name in _SQLITE_FAMILY
    if on_sqlite:
        original_exists = sa.inspect(bind).has_table(_TABLE)
        temporary_exists = sa.inspect(bind).has_table(_REBUILD_TABLE)
        if not original_exists and not temporary_exists:
            raise RuntimeError(
                f"Cannot recover ticket downgrade: neither {_TABLE} nor {_REBUILD_TABLE} exists"
            )
        if temporary_exists:
            if original_exists:
                # The original still holds every row; discard the unfinished copy.
                op.drop_table(_REBUILD_TABLE)
            else:
                # D1 may have committed the drop before the replacement was renamed.
                op.rename_table(_REBUILD_TABLE, _TABLE)
    # The caller may own the PostgreSQL transaction; ordinary drops stay inside it.
    for name, _ in reversed(_INDEXES):
        if sa.inspect(bind).has_index(_TABLE, name):
            op.drop_index(name, table_name=_TABLE)
            _publish_schema_changes()
    existing = {column["name"] for column in sa.inspect(bind).get_columns(_TABLE)}
    columns = [name for name, _ in reversed(_COLUMNS) if name in existing]
    # SQLite and D1 copy the table once. CockroachDB must commit each column drop.
    groups = [[name] for name in columns] if bind.dialect.name == "cockroachdb" else [columns]
    for group in groups:
        if not group:
            continue
        table = sa.Table(_TABLE, sa.MetaData(), autoload_with=bind) if on_sqlite else None
        with op.batch_alter_table(_TABLE, copy_from=table) as batch_op:
            for name in group:
                if table is not None:
                    suffix, _ = _SQLITE_BOUNDS[name]
                    check = f"ck_{_TABLE}_{name}_{suffix}"
                    if check in {constraint.name for constraint in table.constraints}:
                        batch_op.drop_constraint(check, type_="check")
                batch_op.drop_column(name)
        _publish_schema_changes()
    if on_sqlite:
        # A committed rename may be followed by an interrupted index recreation,
        # even when all filter columns are already gone. Restore only the indexes
        # defined at the parent revision, independently of whether a rebuild ran.
        for name, index_columns in _PREVIOUS_INDEXES:
            if not sa.inspect(bind).has_index(_TABLE, name):
                op.create_index(name, _TABLE, index_columns, unique=False)
