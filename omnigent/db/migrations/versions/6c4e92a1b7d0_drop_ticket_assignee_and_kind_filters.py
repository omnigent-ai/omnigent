"""Remove the unused assignee and kind ticket filter columns.

Revision ID: 6c4e92a1b7d0
Revises: 2f989bb985f7

Apply this revision only where Factory is off, or after every server has stopped
writing these two columns. Each schema step checks its current state so a retry
after a partial failure or a lost version stamp is safe, including on MySQL.

Rollback is safe only with Factory off: downgrade restores nullable columns and
their indexes, but the removed values come back empty. Owner values, comparison
rules and indexes are unchanged in both directions.
"""

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "6c4e92a1b7d0"
down_revision: str | None = "2f989bb985f7"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_tickets"
_COLUMNS = (("assignee_id", Uuid16()), ("kind", sa.String(64)))
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_SQLITE_BOUNDS = {"assignee_id": ("uuid", "= 16"), "kind": ("bytes", "<= 256")}
_INDEXES = (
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


def _recover_sqlite_table() -> None:
    """Keep the surviving copy after an interrupted table rebuild."""
    inspector = sa.inspect(op.get_bind())
    original = inspector.has_table(_TABLE)
    temporary = inspector.has_table("_alembic_tmp_project_tickets")
    if original and temporary:
        op.drop_table("_alembic_tmp_project_tickets")
    elif temporary:
        op.rename_table("_alembic_tmp_project_tickets", _TABLE)
    elif not original:
        raise RuntimeError(
            "Cannot migrate project_tickets: neither project_tickets nor "
            "_alembic_tmp_project_tickets exists"
        )


def _drop_sqlite_columns() -> None:
    inspector = sa.inspect(op.get_bind())
    column_names = {column["name"] for column in inspector.get_columns(_TABLE)}
    checks = {check["name"] for check in inspector.get_check_constraints(_TABLE)}
    if column_names & {name for name, _ in _COLUMNS}:
        with op.batch_alter_table(_TABLE, recreate="always") as batch:
            for name, _ in _COLUMNS:
                if name in column_names:
                    suffix, _ = _SQLITE_BOUNDS[name]
                    constraint = f"ck_{_TABLE}_{name}_{suffix}"
                    if constraint in checks:
                        batch.drop_constraint(constraint, type_="check")
                    batch.drop_column(name)
    # A failure at the rename can leave the surviving copy without its indexes.
    for name, columns in (
        ("ix_project_tickets_created", ["workspace_id", "project_id", "created_at", "id"]),
        (
            "ix_project_tickets_stage",
            ["workspace_id", "project_id", "stage_id", "created_at", "id"],
        ),
        (
            "ix_project_tickets_owner",
            ["workspace_id", "project_id", "owner_id", "stage_id", "created_at", "id"],
        ),
    ):
        if not sa.inspect(op.get_bind()).has_index(_TABLE, name):
            op.create_index(name, _TABLE, columns)


def upgrade() -> None:
    _publish_schema_changes()
    sqlite = op.get_bind().dialect.name in _SQLITE_FAMILY
    if sqlite:
        _recover_sqlite_table()
    for name, _ in _INDEXES:
        if sa.inspect(op.get_bind()).has_index(_TABLE, name):
            op.drop_index(name, table_name=_TABLE)
            _publish_schema_changes()
    if sqlite:
        _drop_sqlite_columns()
    else:
        for name, _ in _COLUMNS:
            if name in {
                column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
            }:
                op.drop_column(_TABLE, name)
                _publish_schema_changes()


def downgrade() -> None:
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
