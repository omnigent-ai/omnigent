import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

from omnigent.db.db_models import Uuid16

revision = "d09bd16e7f2c"
down_revision = "9c27d4e8b6a1"
branch_labels = None
depends_on = None

_INDEX = "uq_scheduled_tasks_webhook"
_TASKS = "scheduled_tasks"
_RUNS = "scheduled_task_runs"
_COLUMNS = (
    (_TASKS, "webhook_id", Uuid16(), "uuid", "= 16"),
    (
        _RUNS,
        "event_payload",
        sa.LargeBinary().with_variant(VARBINARY(8191), "mysql"),
        "bytes",
        "<= 8191",
    ),
)


def _exists(table: str, name: str) -> bool:
    return any(column["name"] == name for column in sa.inspect(op.get_bind()).get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    for table, name, data_type, suffix, bound in _COLUMNS:
        if _exists(table, name):
            continue
        if bind.dialect.name in {"sqlite", "cloudflare_d1"}:
            op.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} BLOB "
                f"CONSTRAINT ck_{table}_{name}_{suffix} "
                f"CHECK ({name} IS NULL OR length(CAST({name} AS BLOB)) {bound})"
            )
        else:
            op.add_column(table, sa.Column(name, data_type, nullable=True))
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            invalid = bind.scalar(
                sa.text(
                    "SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _INDEX},
            )
            if invalid:
                op.drop_index(_INDEX, table_name=_TASKS, postgresql_concurrently=True)
            op.create_index(
                _INDEX,
                _TASKS,
                ["workspace_id", "webhook_id"],
                unique=True,
                postgresql_concurrently=True,
                if_not_exists=True,
            )
    elif not sa.inspect(bind).has_index(_TASKS, _INDEX):
        op.create_index(_INDEX, _TASKS, ["workspace_id", "webhook_id"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "cloudflare_d1":
        return
    if bind.dialect.name == "sqlite" and not getattr(
        bind.connection.driver_connection, "in_transaction", False
    ):
        bind.exec_driver_sql("BEGIN")
    if sa.inspect(bind).has_index(_TASKS, _INDEX):
        op.drop_index(_INDEX, table_name=_TASKS)
    for table, name, _, suffix, _ in reversed(_COLUMNS):
        if _exists(table, name):
            with op.batch_alter_table(table) as batch:
                if bind.dialect.name == "sqlite":
                    batch.drop_constraint(f"ck_{table}_{name}_{suffix}", type_="check")
                batch.drop_column(name)
