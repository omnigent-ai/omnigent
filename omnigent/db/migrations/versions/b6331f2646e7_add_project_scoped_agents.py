"""Scope agents to a project.

Revision ID: b6331f2646e7
Revises: 84d572255c16
Create Date: 2026-11-30 00:00:00.000000

Adds a nullable ``agents.project_id``: the project a project-scoped agent belongs
to. It is NULL for every existing agent (server agents, uploads, installs and
personal agents), which keep their current meaning. Like the other columns that
relate to another table, it has no database foreign key.

Adds ``ix_agents_owner_project_created`` on ``(workspace_id, kind, created_by,
project_id, created_at, id)``, so one owner's personal agents (``project_id IS
NULL``) and one project's agents each list newest first with bounded keyset
pagination. ``ix_agents_kind_owner_created`` stays, since servers from before this
revision still read it. On PostgreSQL the index builds ``CONCURRENTLY``, so writes
to ``agents`` continue during the build.

The column is nullable with no default, so the upgrade backfills nothing. The model
maps the column as deferred, and ordinary agent queries never name it; only Factory
code reads or writes it. So while Factory is off, a server with this build keeps
working on a database that doesn't have the column yet, and a deployment that
applies its schema separately can apply this revision later. Servers apply pending
migrations when they first open the database. Servers already running from before
it keep working, since they don't read the column. An older server started after it
refuses the revision it doesn't know.

Rollback: stop the servers that have this revision, downgrade to
``84d572255c16`` with one of their builds, then start the older release. The
downgrade drops the index and the column; a project's agents stay as ordinary
agents of their owner.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16
from omnigent.db.dialects import is_cloudflare_d1, is_sqlite_family

revision: str = "b6331f2646e7"
down_revision: str | None = "84d572255c16"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "agents"
_INDEX = "ix_agents_owner_project_created"
_COLUMNS = ["workspace_id", "kind", "created_by", "project_id", "created_at", "id"]


def _create_index() -> None:
    """Create the owner/project index, concurrently on PostgreSQL, unless it exists."""
    if op.get_bind().dialect.name != "postgresql":
        if not sa.inspect(op.get_bind()).has_index(_TABLE, _INDEX):
            op.create_index(_INDEX, _TABLE, _COLUMNS)
        return
    # CONCURRENTLY can't run in a transaction; autocommit lets writers proceed.
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an INVALID index that IF NOT EXISTS would keep.
        # Match it only on the table this connection resolves, never a same-named index elsewhere.
        invalid = (
            op.get_bind()
            .execute(
                sa.text(
                    "SELECT i.indexrelid::regclass::text FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                    "AND NOT i.indisvalid"
                ),
                {"table": _TABLE, "name": _INDEX},
            )
            .scalar()
        )
        if invalid:
            # regclass text is quoted and schema-qualified as needed.
            op.execute(f"DROP INDEX CONCURRENTLY {invalid}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON {_TABLE} ({', '.join(_COLUMNS)})"
        )


def upgrade() -> None:
    """Add the nullable ``agents.project_id`` and its owner/project index.

    Safe to re-run after a failed attempt: a concurrent index build commits the
    column before it can fail, so each step skips what a previous attempt made.
    """
    if "project_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}:
        op.add_column(_TABLE, sa.Column("project_id", Uuid16(), nullable=True))
    _create_index()


def downgrade() -> None:
    """Drop the owner/project index and ``agents.project_id``."""
    bind = op.get_bind()
    if (
        is_sqlite_family(bind)
        and not is_cloudflare_d1(bind)
        and not getattr(bind.connection.driver_connection, "in_transaction", False)
    ):
        # Keep batch replacement and the version stamp in one physical transaction.
        bind.exec_driver_sql("BEGIN")
    if bind.dialect.name == "postgresql":
        index = bind.execute(
            sa.text(
                "SELECT i.indexrelid::regclass::text FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
            ),
            {"table": _TABLE, "name": _INDEX},
        ).scalar()
        if index:
            op.execute(f"DROP INDEX {index}")
    elif sa.inspect(bind).has_index(_TABLE, _INDEX):
        op.drop_index(_INDEX, table_name=_TABLE)
    if "project_id" in {column["name"] for column in sa.inspect(bind).get_columns(_TABLE)}:
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column("project_id")
