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

Deploy this migration everywhere before deploying priority-using server code.
No application readers or writers are introduced here. Roll back that code
independently, then downgrade with a revision-aware build before starting an
older binary that rejects unknown revisions. Compatibility rollback retains
the column, default, check, index and values. Physical cleanup needs a separate
migration after establishing that values are dispensable, renaming the column
and observing it, and validating queries before staged index removal.
"""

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


def _publish_schema_changes() -> None:
    """Commit each CockroachDB schema step before starting the next one."""
    bind = op.get_bind()
    if bind.dialect.name == "cockroachdb":
        bind.commit()
        bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def _validate_index(columns: list[str | None], unique: bool, *, partial: bool = False) -> None:
    actual = (columns, unique, partial)
    expected = (_INDEX_COLUMNS, False, False)
    if actual != expected:
        raise RuntimeError(f"{_INDEX} has definition {actual!r}; expected {expected!r}")


def _postgres_index() -> dict[str, Any] | None:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid, n.nspname, i.indisunique, "
                "i.indpred IS NOT NULL AS partial, "
                "array_agg(a.attname ORDER BY k.ordinality) AS columns "
                "FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum, ordinality) "
                "ON k.ordinality <= i.indnkeyatts "
                "LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                "GROUP BY i.indisvalid, n.nspname, i.indisunique, i.indpred IS NOT NULL"
            ),
            {"table": _TABLE, "name": _INDEX},
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def upgrade() -> None:
    _publish_schema_changes()
    if "priority" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}:
        if op.get_bind().dialect.name in _SQLITE_FAMILY:
            # Inline checks preserve the table and match sqlite_value_checks.
            op.execute(
                f"ALTER TABLE {_TABLE} ADD COLUMN priority SMALLINT NOT NULL DEFAULT 0 "
                f"CONSTRAINT ck_{_TABLE}_priority_integer "
                "CHECK (priority IS NULL OR typeof(priority) = 'integer')"
            )
        else:
            op.add_column(
                _TABLE,
                sa.Column("priority", sa.SmallInteger(), nullable=False, server_default="0"),
            )
        _publish_schema_changes()
    if op.get_bind().dialect.name == "postgresql":
        # Inspect inside the block so the read cannot start an unowned transaction.
        with op.get_context().autocommit_block():
            index = _postgres_index()
            if index is not None and index["indisvalid"]:
                _validate_index(
                    list(index["columns"]), index["indisunique"], partial=index["partial"]
                )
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
        index = next(
            (i for i in sa.inspect(op.get_bind()).get_indexes(_TABLE) if i["name"] == _INDEX),
            None,
        )
        if index is None:
            op.create_index(_INDEX, _TABLE, _INDEX_COLUMNS)
            _publish_schema_changes()
        else:
            _validate_index(
                index["column_names"],
                bool(index["unique"]),
                partial=any(
                    name.endswith("_where") and value is not None
                    for name, value in (index.get("dialect_options") or {}).items()
                ),
            )


def downgrade() -> None:
    # Compatibility rollback retains additive schema and data until staged cleanup.
    pass
