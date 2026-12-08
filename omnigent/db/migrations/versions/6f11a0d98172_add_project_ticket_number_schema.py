"""Add the schema for stable, per-project Factory ticket numbers.

Revision ID: 6f11a0d98172
Revises: 2f989bb985f7

This database-only revision adds a nullable ticket number, its project-scoped
unique index, and the durable per-project counter. Application code does not
read or write them yet. Deploy this revision before the allocation service.

Every DDL step validates an existing object before reusing it, so an interrupted
or unstamped attempt can resume without accepting a different schema. Downgrade
is safe only before the allocation service has assigned numbers: it removes the
new objects and would otherwise discard identifiers and allocation history.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine.interfaces import ReflectedColumn, ReflectedIndex

from omnigent.db.db_models import Uuid16

revision: str = "6f11a0d98172"
down_revision: str | None = "2f989bb985f7"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TICKETS = "project_tickets"
_NUMBER = "number"
_NUMBER_INDEX = "uq_project_tickets_number"
_NUMBER_INDEX_COLUMNS = ["workspace_id", "project_id", "number"]
_COUNTERS = "project_ticket_counters"
_COUNTER_COLUMNS = ["workspace_id", "project_id", "last_number"]
_COUNTER_PRIMARY_KEY = ["workspace_id", "project_id"]


def _publish_schema_changes() -> None:
    """Commit each CockroachDB schema step before starting the next one."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _type_sql(column: Mapping[str, Any]) -> str:
    return column["type"].compile(dialect=op.get_bind().dialect).upper()


def _expected_bigint_sql() -> str:
    # CockroachDB reflects its INT8 columns as SQLAlchemy Integer.
    return "INTEGER" if op.get_bind().dialect.name == "cockroachdb" else "BIGINT"


def _validate_writable_column(table: str, column: Mapping[str, Any]) -> None:
    if column.get("computed") is not None or column.get("identity") is not None:
        raise RuntimeError(f"{table}.{column['name']} must be an ordinary writable column")


def _validate_number_column(column: Mapping[str, Any]) -> None:
    _validate_writable_column(_TICKETS, column)
    actual = (_type_sql(column), bool(column["nullable"]), column["default"])
    expected = (_expected_bigint_sql(), True, None)
    if actual != expected:
        raise RuntimeError(
            f"{_TICKETS}.{_NUMBER} has definition {actual!r}; expected {expected!r}"
        )


def _number_column() -> ReflectedColumn | None:
    return next(
        (
            column
            for column in sa.inspect(op.get_bind()).get_columns(_TICKETS)
            if column["name"] == _NUMBER
        ),
        None,
    )


def _is_default_index_option(name: str, value: Any, *, dialect_name: str | None) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (dict, list, tuple)) and not value:
        return True
    if dialect_name == "cockroachdb" and name == "postgresql_using" and value == "prefix":
        return True
    if dialect_name == "cockroachdb" and name == "postgresql_ops":
        return value == dict.fromkeys(_NUMBER_INDEX_COLUMNS)
    return name.endswith("_using") and value == "btree"


def _validate_number_index(index: Mapping[str, Any], *, dialect_name: str | None) -> None:
    dialect_options = index.get("dialect_options") or {}
    has_nondefault_options = any(
        not _is_default_index_option(name, value, dialect_name=dialect_name)
        for name, value in dialect_options.items()
    )
    column_sorting = index.get("column_sorting") or {}
    if dialect_name == "cockroachdb":
        default_column_sorting = dict.fromkeys(_NUMBER_INDEX_COLUMNS, ("nulls_first",))
        has_nondefault_options = has_nondefault_options or column_sorting not in (
            {},
            default_column_sorting,
        )
    else:
        has_nondefault_options = has_nondefault_options or bool(column_sorting)
    actual = (
        index["column_names"],
        bool(index["unique"]),
        has_nondefault_options,
        bool(index.get("include_columns")),
    )
    expected = (_NUMBER_INDEX_COLUMNS, True, False, False)
    if actual != expected:
        raise RuntimeError(f"{_NUMBER_INDEX} has definition {actual!r}; expected {expected!r}")


def _validate_postgres_number_index(index: Mapping[str, Any]) -> None:
    _validate_number_index(
        {"column_names": list(index["columns"]), "unique": index["indisunique"]},
        dialect_name="postgresql",
    )
    actual = (
        index["access_method"],
        bool(index["covers_all_rows"]),
        bool(index["uses_plain_columns"]),
        bool(index["has_only_key_columns"]),
        bool(index["indnullsnotdistinct"]),
    )
    expected = ("btree", True, True, True, False)
    if actual != expected:
        raise RuntimeError(
            f"{_NUMBER_INDEX} has PostgreSQL semantics {actual!r}; expected {expected!r}"
        )


def _postgres_nulls_not_distinct_expression(
    server_version: tuple[int, ...] | None,
) -> str:
    return "i.indnullsnotdistinct" if (server_version or ()) >= (15,) else "false"


def _postgres_number_index() -> dict[str, Any] | None:
    server_version = op.get_bind().dialect.server_version_info
    nulls_not_distinct = _postgres_nulls_not_distinct_expression(server_version)
    nulls_not_distinct_group = ", i.indnullsnotdistinct" if (server_version or ()) >= (15,) else ""
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, n.nspname, i.indisunique, "
                f"{nulls_not_distinct} AS indnullsnotdistinct, "
                "am.amname AS access_method, "
                "i.indpred IS NULL AS covers_all_rows, "
                "i.indexprs IS NULL AS uses_plain_columns, "
                "i.indnkeyatts = i.indnatts AS has_only_key_columns, "
                "array_agg(a.attname ORDER BY k.ordinality) AS columns "
                "FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_am am ON am.oid = c.relam "
                "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum, ordinality) "
                "ON k.ordinality <= i.indnkeyatts "
                "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                "GROUP BY i.indisvalid, n.nspname, i.indisunique"
                f"{nulls_not_distinct_group}, am.amname, i.indpred IS NULL, "
                "i.indexprs IS NULL, "
                "i.indnkeyatts, i.indnatts"
            ),
            {"table": _TICKETS, "name": _NUMBER_INDEX},
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def _number_index() -> ReflectedIndex | None:
    return next(
        (
            index
            for index in sa.inspect(op.get_bind()).get_indexes(_TICKETS)
            if index["name"] == _NUMBER_INDEX
        ),
        None,
    )


def _validate_counter_table() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = inspector.get_columns(_COUNTERS)
    ticket_columns = {column["name"]: column for column in inspector.get_columns(_TICKETS)}
    actual_columns = [column["name"] for column in columns]
    if actual_columns != _COUNTER_COLUMNS:
        raise RuntimeError(
            f"{_COUNTERS} has columns {actual_columns!r}; expected {_COUNTER_COLUMNS!r}"
        )
    expected_types = {
        "workspace_id": _type_sql(ticket_columns["workspace_id"]),
        "project_id": _type_sql(ticket_columns["project_id"]),
        "last_number": _expected_bigint_sql(),
    }
    expected_nullable = dict.fromkeys(_COUNTER_COLUMNS, False)
    for column in columns:
        _validate_writable_column(_COUNTERS, column)
        actual = (_type_sql(column), bool(column["nullable"]), column["default"])
        expected = (expected_types[column["name"]], expected_nullable[column["name"]], None)
        if actual != expected:
            raise RuntimeError(
                f"{_COUNTERS}.{column['name']} has definition {actual!r}; expected {expected!r}"
            )
    primary_key = inspector.get_pk_constraint(_COUNTERS)["constrained_columns"]
    if primary_key != _COUNTER_PRIMARY_KEY:
        raise RuntimeError(
            f"{_COUNTERS} has primary key {primary_key!r}; expected {_COUNTER_PRIMARY_KEY!r}"
        )
    if inspector.get_indexes(_COUNTERS):
        raise RuntimeError(f"{_COUNTERS} must not have secondary indexes")
    if inspector.get_unique_constraints(_COUNTERS):
        raise RuntimeError(f"{_COUNTERS} must not have unique constraints beyond its primary key")
    if inspector.get_foreign_keys(_COUNTERS):
        raise RuntimeError(f"{_COUNTERS} must not have foreign keys")
    if inspector.get_check_constraints(_COUNTERS):
        raise RuntimeError(f"{_COUNTERS} must not have check constraints")


def _add_number_column() -> None:
    column = _number_column()
    if column is None:
        op.add_column(_TICKETS, sa.Column(_NUMBER, sa.BigInteger(), nullable=True))
        _publish_schema_changes()
        column = _number_column()
    assert column is not None
    _validate_number_column(column)


def _add_number_index() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            index = _postgres_number_index()
            if index is not None:
                _validate_postgres_number_index(index)
                if not index["indisvalid"]:
                    op.drop_index(
                        _NUMBER_INDEX,
                        table_name=_TICKETS,
                        schema=index["nspname"],
                        postgresql_concurrently=True,
                    )
                    index = None
            if index is None:
                op.create_index(
                    _NUMBER_INDEX,
                    _TICKETS,
                    _NUMBER_INDEX_COLUMNS,
                    unique=True,
                    postgresql_concurrently=True,
                )
        return

    index = _number_index()
    if index is None:
        op.create_index(_NUMBER_INDEX, _TICKETS, _NUMBER_INDEX_COLUMNS, unique=True)
        _publish_schema_changes()
        index = _number_index()
    assert index is not None
    _validate_number_index(index, dialect_name=op.get_bind().dialect.name)


def _add_counter_table() -> None:
    if not sa.inspect(op.get_bind()).has_table(_COUNTERS):
        op.create_table(
            _COUNTERS,
            sa.Column("workspace_id", sa.BigInteger(), primary_key=True, nullable=False),
            sa.Column("project_id", Uuid16(), primary_key=True, nullable=False),
            sa.Column("last_number", sa.BigInteger(), nullable=False),
        )
        _publish_schema_changes()
    _validate_counter_table()


def upgrade() -> None:
    _publish_schema_changes()
    _add_number_column()
    _add_number_index()
    _add_counter_table()


def _drop_counter_table() -> None:
    if sa.inspect(op.get_bind()).has_table(_COUNTERS):
        _validate_counter_table()
        op.drop_table(_COUNTERS)
        _publish_schema_changes()


def _drop_number_index() -> None:
    dialect_name = op.get_bind().dialect.name
    if dialect_name == "postgresql":
        index = _postgres_number_index()
        if index is not None:
            _validate_postgres_number_index(index)
            op.drop_index(_NUMBER_INDEX, table_name=_TICKETS, schema=index["nspname"])
        return

    index = _number_index()
    if index is not None:
        _validate_number_index(index, dialect_name=dialect_name)
        op.drop_index(_NUMBER_INDEX, table_name=_TICKETS)
        _publish_schema_changes()


def _drop_number_column() -> None:
    column = _number_column()
    if column is not None:
        _validate_number_column(column)
        with op.batch_alter_table(_TICKETS) as batch_op:
            batch_op.drop_column(_NUMBER)
        _publish_schema_changes()


def _ensure_unallocated() -> None:
    bind = op.get_bind()
    if (
        _number_column() is not None
        and bind.execute(
            sa.text(f"SELECT 1 FROM {_TICKETS} WHERE {_NUMBER} IS NOT NULL LIMIT 1")
        ).first()
    ):
        raise RuntimeError("cannot downgrade after ticket numbers have been allocated")
    if (
        sa.inspect(bind).has_table(_COUNTERS)
        and bind.execute(sa.text(f"SELECT 1 FROM {_COUNTERS} LIMIT 1")).first()
    ):
        raise RuntimeError("cannot downgrade after ticket number counters have been created")


def downgrade() -> None:
    _ensure_unallocated()
    # Remove the index before dropping the table and column it references.
    _drop_number_index()
    _drop_counter_table()
    _drop_number_column()
