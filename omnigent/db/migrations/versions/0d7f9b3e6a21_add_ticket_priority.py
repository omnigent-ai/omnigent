"""Add a bounded ticket priority and its stage-scoped sort index.

Revision ID: 0d7f9b3e6a21
Revises: 4ba762d9ce13

Priority is a SMALLINT: 0 means unspecified, 1 Urgent, 2 High, 3 Medium and
4 Low. The server default gives existing rows 0 and lets older servers insert
tickets without the column during rollout. SQLite-family integer checks bound
storage to an integer; the application will validate the enum range separately.

The ascending (workspace_id, project_id, stage_id, priority, created_at, id) index
supports stage-scoped priority sorting: visit levels 1, 2, 3, 4, 0 in that order,
reading each range backward for newest-first (created_at, id) pagination. A page
of N rows needs at most five range scans, each limited to the remaining page size.
PostgreSQL builds concurrently and recovers invalid interrupted builds. Other
engines use the existing ticket indexes' plain builds, which may block writes.
A valid same-name index with a different definition stops the upgrade until an
operator drops it; an invalid interrupted PostgreSQL build is rebuilt automatically.
An existing priority column must match the type, nullability, zero default and
SQLite-family integer CHECK before the migration proceeds.

Deploy this migration everywhere before deploying priority-using server code.
No application readers or writers are introduced here. Roll back that code
independently, then downgrade with a revision-aware build before starting an
older binary that rejects unknown revisions. Compatibility rollback retains
the column, default, check, index and values. Physical cleanup needs a separate
migration after establishing that values are dispensable, renaming the column
and observing it, and validating queries before staged index removal.
"""

import re
from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0d7f9b3e6a21"
down_revision: str | None = "4ba762d9ce13"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "project_tickets"
_INDEX = "ix_project_tickets_stage_priority"
_INDEX_COLUMNS = ["workspace_id", "project_id", "stage_id", "priority", "created_at", "id"]
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_INTEGER_CHECK = "ck_project_tickets_priority_integer"
_INTEGER_CHECK_SQL = "priority IS NULL OR typeof(priority) = 'integer'"


def _publish_schema_changes() -> None:
    """Commit each CockroachDB schema step before starting the next one."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _priority_column() -> Mapping[str, Any] | None:
    return next(
        (c for c in sa.inspect(op.get_bind()).get_columns(_TABLE) if c["name"] == "priority"),
        None,
    )


def _normalize_priority_default(default: str | None) -> int | str | None:
    if default is None:
        return None
    value = default.strip()
    while value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
    # PostgreSQL and CockroachDB may render an integer type cast on the literal.
    value = re.sub(r"::(?::)?(?:smallint|int2|integer|int4|bigint|int8)$", "", value, flags=re.I)
    value = value.strip()
    while value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
    return 0 if value in {"0", "'0'"} else default


def _validate_writable_column(column: Mapping[str, Any]) -> None:
    actual = {"computed": column.get("computed"), "identity": column.get("identity")}
    expected = {"computed": None, "identity": None}
    if actual != expected:
        raise RuntimeError(f"{_TABLE}.priority has definition {actual!r}; expected {expected!r}")


def _priority_integer_check() -> str | None:
    bind = op.get_bind()
    if bind.dialect.name == "cloudflare_d1":
        # D1 has no CHECK inspector; read the exact named guard from its stored DDL.
        ddl = bind.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
            {"name": _TABLE},
        ).scalar_one()
        match = re.search(
            rf'\bCONSTRAINT\s+"?{_INTEGER_CHECK}"?\s+CHECK\s*\('
            r"(priority\s+IS\s+NULL\s+OR\s+typeof\s*\(\s*priority\s*\)\s*=\s*'integer')\s*\)",
            ddl,
            re.I,
        )
        return match[1] if match is not None else None
    return next(
        (
            check["sqltext"]
            for check in sa.inspect(bind).get_check_constraints(_TABLE)
            if check["name"] == _INTEGER_CHECK
        ),
        None,
    )


def _validate_priority_column(column: Mapping[str, Any]) -> None:
    _validate_writable_column(column)
    bind = op.get_bind()
    type_sql = column["type"].compile(dialect=bind.dialect).upper()
    if bind.dialect.name == "cockroachdb":
        # CockroachDB reflects INT2 and INT8 alike as SQLAlchemy Integer.
        type_sql = (
            bind.execute(
                sa.text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = :table_name AND column_name = :column_name"
                ),
                {"table_name": _TABLE, "column_name": "priority"},
            )
            .scalar_one()
            .upper()
        )
    elif bind.dialect.name == "mysql":
        # Older MySQL versions reflect the display width, which does not change storage.
        type_sql = re.sub(r"^SMALLINT\([0-9]+\)$", "SMALLINT", type_sql)
    elif bind.dialect.name == "cloudflare_d1":
        # D1's inspector collapses SMALLINT and BIGINT to INTEGER.
        type_sql = next(
            row["type"].upper()
            for row in bind.execute(sa.text(f"PRAGMA table_info({_TABLE})")).mappings()
            if row["name"] == "priority"
        )
    actual = {
        "type": type_sql,
        "nullable": bool(column["nullable"]),
        "default": _normalize_priority_default(column["default"]),
    }
    expected = {"type": "SMALLINT", "nullable": False, "default": 0}
    if actual != expected:
        raise RuntimeError(f"{_TABLE}.priority has definition {actual!r}; expected {expected!r}")
    if bind.dialect.name in _SQLITE_FAMILY:
        sqltext = _priority_integer_check()
        actual_check = re.sub(r"\s+", "", sqltext).lower() if sqltext is not None else None
        expected_check = re.sub(r"\s+", "", _INTEGER_CHECK_SQL).lower()
        if actual_check != expected_check or "'integer'" not in (sqltext or ""):
            actual = {"integer_check": sqltext}
            expected = {"integer_check": _INTEGER_CHECK_SQL}
            raise RuntimeError(
                f"{_TABLE}.priority has definition {actual!r}; expected {expected!r}"
            )


def _is_default_index_option(name: str, value: Any, *, dialect_name: str | None) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (dict, list, tuple)) and not value:
        return True
    if dialect_name == "cockroachdb" and name == "postgresql_using" and value == "prefix":
        return True
    if dialect_name == "cockroachdb" and name == "postgresql_ops":
        return value == dict.fromkeys(_INDEX_COLUMNS)
    return name.endswith("_using") and value == "btree"


def _raise_index_definition_error(definition: Mapping[str, Any]) -> None:
    details = ", ".join(f"{name}={value!r}" for name, value in definition.items())
    postgres_fields = (
        "access_method='btree', expressions=False, default_opclasses=True, "
        "default_collations=True, "
        if op.get_bind().dialect.name == "postgresql"
        else ""
    )
    sqlite_fields = "collations='BINARY', " if op.get_bind().dialect.name == "sqlite" else ""
    raise RuntimeError(
        f"{_INDEX} exists with {details}; expected columns {_INDEX_COLUMNS!r}, "
        f"unique=False, partial=False, {postgres_fields}{sqlite_fields}"
        "include_columns=False, default sort direction and dialect options; "
        "drop it and rerun the migration."
    )


def _validate_index(index: Mapping[str, Any], *, dialect_name: str | None) -> None:
    dialect_options = index.get("dialect_options") or {}
    has_nondefault_options = any(
        not _is_default_index_option(name, value, dialect_name=dialect_name)
        for name, value in dialect_options.items()
    )
    column_sorting = index.get("column_sorting") or {}
    if dialect_name == "cockroachdb":
        default_column_sorting = dict.fromkeys(_INDEX_COLUMNS, ("nulls_first",))
        has_nondefault_options = has_nondefault_options or column_sorting not in (
            {},
            default_column_sorting,
        )
    else:
        has_nondefault_options = has_nondefault_options or bool(column_sorting)
    partial = any(
        name.endswith("_where") and value is not None for name, value in dialect_options.items()
    )
    actual = (
        index["column_names"],
        bool(index["unique"]),
        has_nondefault_options,
        bool(index.get("include_columns")),
        bool(index.get("collations")),
    )
    expected = (_INDEX_COLUMNS, False, False, False, False)
    if actual != expected or partial:
        _raise_index_definition_error(
            {
                "columns": index["column_names"],
                "unique": bool(index["unique"]),
                "partial": partial,
                "dialect_options": dialect_options,
                "column_sorting": column_sorting,
                "include_columns": bool(index.get("include_columns")),
                "collations": index.get("collations") or {},
            }
        )


def _validate_postgres_index(index: Mapping[str, Any]) -> None:
    _validate_index(
        {"column_names": list(index["columns"]), "unique": index["indisunique"]},
        dialect_name="postgresql",
    )
    actual = (
        index["access_method"],
        bool(index["covers_all_rows"]),
        bool(index["uses_plain_columns"]),
        bool(index["has_only_key_columns"]),
        all(option == 0 for option in index["indoption"]),
        bool(index["default_opclasses"]),
        bool(index["default_collations"]),
    )
    expected = ("btree", True, True, True, True, True, True)
    if actual != expected:
        _raise_index_definition_error(
            {
                "columns": list(index["columns"]),
                "unique": bool(index["indisunique"]),
                "partial": not index["covers_all_rows"],
                "access_method": index["access_method"],
                "expressions": not index["uses_plain_columns"],
                "include_columns": not index["has_only_key_columns"],
                "indoption": list(index["indoption"]),
                "default_opclasses": bool(index["default_opclasses"]),
                "default_collations": bool(index["default_collations"]),
            }
        )


def _postgres_index() -> dict[str, Any] | None:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, n.nspname, i.indisunique, "
                "am.amname AS access_method, "
                "i.indpred IS NULL AS covers_all_rows, "
                "i.indexprs IS NULL AS uses_plain_columns, "
                "i.indnkeyatts = i.indnatts AS has_only_key_columns, "
                "i.indoption::int2[] AS indoption, "
                "bool_and(opc.opcdefault) AS default_opclasses, "
                "bool_and(ic.collid = a.attcollation) AS default_collations, "
                "array_agg(a.attname ORDER BY k.ordinality) AS columns "
                "FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_am am ON am.oid = c.relam "
                "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum, ordinality) "
                "ON k.ordinality <= i.indnkeyatts "
                "JOIN LATERAL unnest(i.indclass) WITH ORDINALITY oc(opclass, ordinality) "
                "ON oc.ordinality = k.ordinality "
                "JOIN pg_opclass opc ON opc.oid = oc.opclass "
                "JOIN LATERAL unnest(i.indcollation) WITH ORDINALITY ic(collid, ordinality) "
                "ON ic.ordinality = k.ordinality "
                "LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                "GROUP BY i.indisvalid, n.nspname, i.indisunique, am.amname, "
                "i.indpred IS NULL, i.indexprs IS NULL, i.indnkeyatts, i.indnatts, "
                "i.indoption::int2[]"
            ),
            {"table": _TABLE, "name": _INDEX},
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def _index() -> dict[str, Any] | None:
    bind = op.get_bind()
    index = next(
        (dict(i) for i in sa.inspect(bind).get_indexes(_TABLE) if i["name"] == _INDEX),
        None,
    )
    # D1 PRAGMA support is unconfirmed; sort direction and collation reads follow a lost stamp.
    if index is not None and bind.dialect.name == "sqlite":
        keys = list(bind.execute(sa.text(f"PRAGMA index_xinfo('{_INDEX}')")).mappings())
        index["column_sorting"] = {
            row["name"]: ("desc",) for row in keys if row["key"] and row["desc"]
        }
        index["collations"] = {
            row["name"]: row["coll"] for row in keys if row["key"] and row["coll"] != "BINARY"
        }
    elif index is not None and bind.dialect.name == "mysql":
        # MySQL's inspector also omits sort direction.
        table = bind.dialect.identifier_preparer.quote(_TABLE)
        index["column_sorting"] = {
            row["Column_name"]: ("desc",)
            for row in bind.execute(
                sa.text(f"SHOW INDEX FROM {table} WHERE Key_name = :name"), {"name": _INDEX}
            ).mappings()
            if row["Collation"] == "D"
        }
    # MySQL and CockroachDB collation/operator classes are not checked here:
    # MySQL follows column collation; CockroachDB reflection exposes neither.
    return index


def upgrade() -> None:
    _publish_schema_changes()
    if _priority_column() is None:
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            # Inline checks preserve the table and match sqlite_value_checks.
            op.execute(
                f"ALTER TABLE {_TABLE} ADD COLUMN priority SMALLINT NOT NULL DEFAULT 0 "
                f"CONSTRAINT {_INTEGER_CHECK} CHECK ({_INTEGER_CHECK_SQL})"
            )
        else:
            op.add_column(
                _TABLE,
                sa.Column("priority", sa.SmallInteger(), nullable=False, server_default="0"),
            )
        _publish_schema_changes()
    column = _priority_column()
    assert column is not None
    _validate_priority_column(column)
    if op.get_bind().dialect.name == "postgresql":
        # Inspect inside the block so the read cannot start an unowned transaction.
        with op.get_context().autocommit_block():
            index = _postgres_index()
            if index is not None and index["indisvalid"]:
                _validate_postgres_index(index)
            if index is not None and not index["indisvalid"]:
                op.drop_index(
                    _INDEX,
                    table_name=_TABLE,
                    schema=index["nspname"],
                    postgresql_concurrently=True,
                )
            if index is None or not index["indisvalid"]:
                op.create_index(_INDEX, _TABLE, _INDEX_COLUMNS, postgresql_concurrently=True)
    else:
        index = _index()
        if index is None:
            op.create_index(_INDEX, _TABLE, _INDEX_COLUMNS)
            _publish_schema_changes()
        else:
            _validate_index(index, dialect_name=op.get_bind().dialect.name)


def downgrade() -> None:
    # Compatibility rollback retains additive schema and data until staged cleanup.
    pass
