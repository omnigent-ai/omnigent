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


def _validate_number_column(column: Mapping[str, Any]) -> None:
    actual = (_type_sql(column), bool(column["nullable"]), column["default"])
    expected = ("BIGINT", True, None)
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


def _validate_number_index(index: Mapping[str, Any]) -> None:
    actual = (index["column_names"], bool(index["unique"]))
    expected = (_NUMBER_INDEX_COLUMNS, True)
    if actual != expected:
        raise RuntimeError(f"{_NUMBER_INDEX} has definition {actual!r}; expected {expected!r}")


def _validate_postgres_number_index(index: Mapping[str, Any]) -> None:
    _validate_number_index(
        {"column_names": list(index["columns"]), "unique": index["indisunique"]}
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


def _postgres_number_index() -> dict[str, Any] | None:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, n.nspname, i.indisunique, "
                "i.indnullsnotdistinct, am.amname AS access_method, "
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
                "GROUP BY i.indisvalid, n.nspname, i.indisunique, "
                "i.indnullsnotdistinct, am.amname, i.indpred IS NULL, i.indexprs IS NULL, "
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
        "last_number": "BIGINT",
    }
    expected_nullable = dict.fromkeys(_COUNTER_COLUMNS, False)
    for column in columns:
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
    _validate_number_index(index)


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
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            index = _postgres_number_index()
            if index is not None:
                _validate_postgres_number_index(index)
                op.drop_index(
                    _NUMBER_INDEX,
                    table_name=_TICKETS,
                    schema=index["nspname"],
                    postgresql_concurrently=True,
                )
        return

    index = _number_index()
    if index is not None:
        _validate_number_index(index)
        op.drop_index(_NUMBER_INDEX, table_name=_TICKETS)
        _publish_schema_changes()


def _drop_number_column() -> None:
    column = _number_column()
    if column is not None:
        _validate_number_column(column)
        op.drop_column(_TICKETS, _NUMBER)
        _publish_schema_changes()


def downgrade() -> None:
    _drop_counter_table()
    _drop_number_index()
    _drop_number_column()
