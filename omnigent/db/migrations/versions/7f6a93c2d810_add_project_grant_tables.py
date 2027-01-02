"""Add shared current-grant and grant-event tables.

Revision ID: 7f6a93c2d810
Revises: 9c27d4e8b6a1

Deploy this schema before any grant writer. No application uses these tables yet;
future project-plane writers must atomically update the current record and append
an event whose sequence equals the new revision.
Payloads include their version and all framing within the 16,383-byte storage cap.
Future stores must retain and check original IDs after SHA-256 digest lookups.
Existing tables and the unique index are validated before reuse so an interrupted
or unstamped upgrade can resume without accepting conflicting definitions.

Stop all grant writers before downgrading. Downgrade refuses populated tables;
roll back the application while retaining schema and data once grants exist.
Physical removal then needs a separately reviewed retention/cleanup migration.
An older binary may reject this revision, so application rollback needs a build
that recognizes the retained schema.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BINARY, VARBINARY

from omnigent.db.db_models import Uuid16

revision: str = "7f6a93c2d810"
down_revision: str | None = "9c27d4e8b6a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DIGEST = sa.LargeBinary(32).with_variant(BINARY(32), "mysql")
_PAYLOAD = sa.LargeBinary().with_variant(VARBINARY(16_383), "mysql")
_SEQUENCE_INDEX = "uq_project_grant_events_sequence"
_SEQUENCE_COLUMNS = ["workspace_id", "project_id", "grant_id_digest", "sequence"]


def _publish_schema_changes() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _check_sql(expression: str) -> str:
    # Only the native digest checks need dialect-specific spelling changes.
    candidate = re.sub(r"\s", "", expression).lower().replace("octet_length", "length")
    candidate = re.sub(r"\b32:{2,3}(?:int[248]|integer|bigint)\b", "32", candidate)
    for column in ("grant_id_digest", "operation_id_digest", "pending_operation_id_digest"):
        candidate = candidate.replace(f'"{column}"', column).replace(f"`{column}`", column)
        comparison = f"length({column})=32"
        if re.fullmatch(rf"\(*{re.escape(comparison)}\)*", candidate):
            return comparison
        if column == "pending_operation_id_digest" and re.fullmatch(
            rf"\(*{column}isnull\)*or\(*{re.escape(comparison)}\)*", candidate
        ):
            return f"{column}isnullor{comparison}"
    return expression.strip()


def _create_table(name: str, *elements: sa.Column[Any] | sa.Constraint) -> None:
    bind = op.get_bind()
    if op.get_context().as_sql or not sa.inspect(bind).has_table(name):
        op.create_table(name, *elements)
        _publish_schema_changes()
        return
    expected = sa.Table(name, sa.MetaData(), *elements)
    inspector = sa.inspect(bind)
    columns = inspector.get_columns(name)
    if [column["name"] for column in columns] != list(expected.columns.keys()):
        raise RuntimeError(f"{name} has conflicting columns")
    native_types = {}
    if bind.dialect.name == "cockroachdb":
        # CRDB reflection collapses INT2 and INT8 to Integer; verify their stored widths.
        native_types = dict(
            bind.execute(
                sa.text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = :table"
                ),
                {"table": name},
            )
            .tuples()
            .all()
        )
    for column in columns:
        target = expected.c[column["name"]]
        actual_type = column["type"].compile(dialect=bind.dialect).upper()
        expected_type = target.type.compile(dialect=bind.dialect).upper()
        if bind.dialect.name == "cockroachdb":
            actual_type = native_types[column["name"]].lower().replace("bytes", "bytea")
            expected_type = (
                "smallint"
                if isinstance(target.type, sa.SmallInteger)
                else "bigint"
                if isinstance(target.type, sa.BigInteger)
                else "bytea"
            )
        if (
            actual_type != expected_type
            or column["nullable"] != target.nullable
            or column["default"] is not None
            or column.get("computed") is not None
            or column.get("identity") is not None
        ):
            raise RuntimeError(f"{name}.{column['name']} has a conflicting definition")
    if inspector.get_pk_constraint(name)["constrained_columns"] != [
        column.name for column in expected.primary_key.columns
    ]:
        raise RuntimeError(f"{name} has a conflicting primary key")
    checks = {
        check["name"]: _check_sql(check["sqltext"])
        for check in inspector.get_check_constraints(name)
    }
    expected_checks = {
        check.name: _check_sql(str(check.sqltext))
        for check in expected.constraints
        if isinstance(check, sa.CheckConstraint)
    }
    if bind.dialect.name in {"sqlite", "cloudflare_d1"}:
        # SQLite reflection omits expression indexes; include all uniqueness restrictions.
        unique_indexes = {
            index["name"]
            for index in bind.exec_driver_sql(f"PRAGMA index_list({name})").mappings()
            if index["unique"] and index["origin"] != "pk"
        }
    else:
        unique_indexes = {
            index["name"] for index in inspector.get_indexes(name) if index["unique"]
        }
    allowed_unique_indexes = {_SEQUENCE_INDEX} if name == "project_grant_events" else set()
    if unique_indexes - allowed_unique_indexes:
        raise RuntimeError(f"{name} has unexpected unique indexes")
    # MySQL reflects our unique index as a constraint too.
    unique_constraints = [
        (constraint["name"], constraint["column_names"])
        for constraint in inspector.get_unique_constraints(name)
    ]
    expected_unique_constraints = (
        [(_SEQUENCE_INDEX, _SEQUENCE_COLUMNS)] if name == "project_grant_events" else []
    )
    if (
        checks != expected_checks
        or inspector.get_foreign_keys(name)
        or unique_constraints not in ([], expected_unique_constraints)
    ):
        raise RuntimeError(f"{name} has conflicting constraints")


def _default_index_option(name: str, value: Any) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (dict, list, tuple)) and not value:
        return True
    if op.get_bind().dialect.name == "cockroachdb":
        if name == "postgresql_using" and value == "prefix":
            return True
        if name == "postgresql_ops" and value == dict.fromkeys(_SEQUENCE_COLUMNS):
            return True
    return name.endswith("_using") and value == "btree"


def _create_sequence_index() -> None:
    bind = op.get_bind()
    index = (
        None
        if op.get_context().as_sql
        else next(
            (
                index
                for index in sa.inspect(bind).get_indexes("project_grant_events")
                if index["name"] == _SEQUENCE_INDEX
            ),
            None,
        )
    )
    if index is None:
        op.create_index(_SEQUENCE_INDEX, "project_grant_events", _SEQUENCE_COLUMNS, unique=True)
        _publish_schema_changes()
        return
    sorting = index.get("column_sorting") or {}
    default_sorting = (
        dict.fromkeys(_SEQUENCE_COLUMNS, ("nulls_first",))
        if bind.dialect.name == "cockroachdb"
        else {}
    )
    if (
        index["column_names"] != _SEQUENCE_COLUMNS
        or not index["unique"]
        or index.get("include_columns")
        or sorting not in ({}, default_sorting)
        or any(
            not _default_index_option(name, value)
            for name, value in (index.get("dialect_options") or {}).items()
        )
    ):
        raise RuntimeError(f"{_SEQUENCE_INDEX} has a conflicting definition")
    if bind.dialect.name == "postgresql":
        validity = bind.execute(
            sa.text(
                "SELECT i.indisvalid, i.indisready FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :index"
            ),
            {"table": "project_grant_events", "index": _SEQUENCE_INDEX},
        ).one_or_none()
        if validity != (True, True):
            raise RuntimeError(f"{_SEQUENCE_INDEX} is not valid and ready")


def _sqlite_checks(
    table: str, integers: tuple[str, ...], digests: tuple[str, ...]
) -> list[sa.CheckConstraint]:
    """Bound SQLite/D1 values where declared column types do not enforce bounds."""
    if op.get_bind().dialect.name not in {"sqlite", "cloudflare_d1"}:
        return []
    return [
        *(
            sa.CheckConstraint(
                f"{column} IS NULL OR typeof({column}) = 'blob'",
                name=f"ck_{table}_{column}_blob",
            )
            for column in digests
        ),
        sa.CheckConstraint(
            "payload IS NULL OR length(CAST(payload AS BLOB)) <= 16383",
            name=f"ck_{table}_payload_bytes",
        ),
        sa.CheckConstraint(
            "project_id IS NULL OR length(CAST(project_id AS BLOB)) = 16",
            name=f"ck_{table}_project_id_uuid",
        ),
        *(
            sa.CheckConstraint(
                f"{column} IS NULL OR typeof({column}) = 'integer'",
                name=f"ck_{table}_{column}_integer",
            )
            for column in integers
        ),
    ]


def upgrade() -> None:
    _publish_schema_changes()
    _create_table(
        "project_grants",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("grant_id_digest", _DIGEST, nullable=False),
        sa.Column("grant_kind", sa.SmallInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.SmallInteger(), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        # NULL means no operation is pending.
        sa.Column("pending_operation_id_digest", _DIGEST, nullable=True),
        sa.Column("payload", _PAYLOAD, nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "project_id", "grant_id_digest"),
        sa.CheckConstraint(
            "length(grant_id_digest) = 32", name="ck_project_grants_grant_id_digest"
        ),
        sa.CheckConstraint(
            "pending_operation_id_digest IS NULL OR length(pending_operation_id_digest) = 32",
            name="ck_project_grants_pending_operation_id_digest",
        ),
        *_sqlite_checks(
            "project_grants",
            ("workspace_id", "grant_kind", "revision", "status", "generation"),
            ("grant_id_digest", "pending_operation_id_digest"),
        ),
    )
    _create_table(
        "project_grant_events",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=False),
        sa.Column("grant_id_digest", _DIGEST, nullable=False),
        sa.Column("operation_id_digest", _DIGEST, nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("payload", _PAYLOAD, nullable=False),
        sa.PrimaryKeyConstraint(
            "workspace_id", "project_id", "grant_id_digest", "operation_id_digest"
        ),
        sa.CheckConstraint(
            "length(grant_id_digest) = 32", name="ck_project_grant_events_grant_id_digest"
        ),
        sa.CheckConstraint(
            "length(operation_id_digest) = 32", name="ck_project_grant_events_operation_id_digest"
        ),
        *_sqlite_checks(
            "project_grant_events",
            ("workspace_id", "sequence"),
            ("grant_id_digest", "operation_id_digest"),
        ),
    )
    _create_sequence_index()


def downgrade() -> None:
    """Undo only before use; never discard grant state or its operation history."""
    if op.get_context().as_sql:
        raise RuntimeError("Downgrade requires a live connection to check grant tables")
    bind = op.get_bind()
    for table_name in ("project_grant_events", "project_grants"):
        row = bind.execute(
            sa.select(sa.literal(1)).select_from(sa.table(table_name)).limit(1)
        ).first()
        if row is not None:
            raise RuntimeError(
                "Grant tables must be empty before downgrade; "
                "retain the schema for application rollback"
            )
    op.drop_index("uq_project_grant_events_sequence", table_name="project_grant_events")
    op.drop_table("project_grant_events")
    op.drop_table("project_grants")
