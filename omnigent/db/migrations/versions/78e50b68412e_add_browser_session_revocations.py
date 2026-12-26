"""add browser_session_revocations table

Revision ID: 78e50b68412e
Revises: c41f7a92d5b6
Create Date: 2026-09-27 00:00:00.000000

Adds ``browser_session_revocations``: one row per browser session (``sid``)
ended by logout, kept until the session's absolute expiry so no replica, and
no restart, can accept or renew a cookie from that session again.

The table is brand-new, so it carries the tenant-partition ``workspace_id``
column as the leading primary-key member like every other table, no foreign
keys, and no SQL ``DEFAULT`` values: the application supplies every column.
The epoch-second columns are 64-bit, since ``expires_at`` follows an
operator-configurable session lifetime and can pass the 32-bit limit.
SQLite and D1 enforce neither declared lengths nor types, so there the table
also carries the CHECKs ``sqlite_value_checks`` gives the model.

DDL can commit before the revision stamp, so the upgrade creates only what is
missing and the downgrade drops only what is there; either can be retried.
A table or index that already exists must have this revision's definition: the
upgrade fails on any other instead of stamping a schema that could not record
logouts.

Deployment: purely additive. Nothing reads or writes the table until an
application release that records logouts ships, so this revision can be
applied, and rolled back, on its own. Apply it before that release; the
server also applies it on startup. Roll that release back before
downgrading this revision: it reads the table on every cookie-authenticated
request. As with every migration, a build that predates this revision
refuses to start against a database at it, so downgrade before rolling the
schema release back. The downgrade drops the table: done while the
application has recorded logouts, sessions logged out before it can be
accepted again until they expire, so rotate the session cookie secret or
wait out the maximum session lifetime. Deployments that apply schema
outside alembic must create the same table and index.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine.interfaces import ReflectedColumn

revision: str = "78e50b68412e"
down_revision: str | None = "c41f7a92d5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "browser_session_revocations"
_EXPIRY_INDEX = "ix_browser_session_revocations_expires_at"
_EXPIRY_INDEX_COLUMNS = ["workspace_id", "expires_at", "sid"]
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_SQLITE_CHECKS = {
    "sid_bytes": "sid IS NULL OR length(CAST(sid AS BLOB)) <= 256",
    "user_id_bytes": "user_id IS NULL OR length(CAST(user_id AS BLOB)) <= 512",
    "workspace_id_integer": "workspace_id IS NULL OR typeof(workspace_id) = 'integer'",
    "revoked_at_integer": "revoked_at IS NULL OR typeof(revoked_at) = 'integer'",
    "expires_at_integer": "expires_at IS NULL OR typeof(expires_at) = 'integer'",
}


def _require(what: str, actual: object, expected: object) -> None:
    if actual != expected:
        raise RuntimeError(
            f"Existing {what} is {actual!r}; expected {expected!r}. "
            "Move it out of the way, then run the upgrade again."
        )


def _validate_table() -> None:
    """Fail unless the existing table is the one this revision creates."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    stored_types: dict[str, str] = {}
    if bind.dialect.name == "cockroachdb":
        # The dialect reflects every integer width as INTEGER, so read the stored type.
        stored_types = {
            row.column_name: row.data_type
            for row in bind.execute(
                sa.text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = :table"
                ),
                {"table": _TABLE},
            )
        }

    def definition(column: ReflectedColumn) -> tuple[object, ...]:
        kind = column["type"]
        if isinstance(kind, sa.VARCHAR):
            type_sql = f"VARCHAR({kind.length})"
        elif isinstance(kind, sa.BIGINT):
            type_sql = "BIGINT"
        else:
            type_sql = stored_types.get(column["name"], str(kind)).upper()
        return (
            type_sql,
            "NULL" if column["nullable"] else "NOT NULL",
            column["default"] or column.get("computed") or column.get("identity"),
        )

    _require(
        _TABLE,
        {column["name"]: definition(column) for column in inspector.get_columns(_TABLE)},
        {
            "workspace_id": ("BIGINT", "NOT NULL", None),
            "sid": ("VARCHAR(64)", "NOT NULL", None),
            "user_id": ("VARCHAR(128)", "NOT NULL", None),
            "revoked_at": ("BIGINT", "NOT NULL", None),
            "expires_at": ("BIGINT", "NOT NULL", None),
        },
    )
    _require(
        f"{_TABLE} primary key",
        inspector.get_pk_constraint(_TABLE)["constrained_columns"],
        ["workspace_id", "sid"],
    )
    if bind.dialect.name in _SQLITE_FAMILY:
        _require(
            f"{_TABLE} checks",
            {check["name"]: check["sqltext"] for check in inspector.get_check_constraints(_TABLE)},
            {f"ck_{_TABLE}_{suffix}": sql for suffix, sql in _SQLITE_CHECKS.items()},
        )


def upgrade() -> None:
    """Create the ``browser_session_revocations`` table and its expiry index."""
    bind = op.get_bind()
    if sa.inspect(bind).has_table(_TABLE):
        _validate_table()
    else:
        checks = _SQLITE_CHECKS if bind.dialect.name in _SQLITE_FAMILY else {}
        op.create_table(
            _TABLE,
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("sid", sa.String(64), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("revoked_at", sa.BigInteger(), nullable=False),
            sa.Column("expires_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "sid"),
            *(
                sa.CheckConstraint(sql, name=f"ck_{_TABLE}_{suffix}")
                for suffix, sql in checks.items()
            ),
        )
    # Checked on its own: MySQL commits the table before the index is built.
    for index in sa.inspect(bind).get_indexes(_TABLE):
        if index["name"] == _EXPIRY_INDEX:
            _require(
                _EXPIRY_INDEX,
                (index["column_names"], bool(index["unique"])),
                (_EXPIRY_INDEX_COLUMNS, False),
            )
            return
    op.create_index(_EXPIRY_INDEX, _TABLE, _EXPIRY_INDEX_COLUMNS, unique=False)


def downgrade() -> None:
    """Drop the ``browser_session_revocations`` table, and its index with it."""
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
