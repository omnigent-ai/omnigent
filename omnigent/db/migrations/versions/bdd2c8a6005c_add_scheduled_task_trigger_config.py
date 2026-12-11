"""Add provider-neutral event-trigger configuration to scheduled tasks.

Revision ID: bdd2c8a6005c
Revises: oe1a2b3c4d5f
Create Date: 2026-11-26 00:00:00.000000

* ``scheduled_tasks.trigger_config``: the event trigger a task runs on, e.g.
  ``{"provider": "omnigent", "events": [...]}``, or NULL for a scheduled task.
* ``scheduled_tasks.trigger_provider``: the provider that config names, the
  scalar SQL filters on through ``ix_scheduled_tasks_trigger``
  ``(workspace_id, trigger_provider, state, id)``.

``trigger_config`` is a storage envelope of at most 16,383 bytes
(``VARBINARY(16383)`` on MySQL, a ``BLOB`` with a byte-length check on SQLite).
Every change is additive and nullable, with no backfill: an event-triggered task
still has its ``rrule``, so servers from before this revision keep reading and
running it as a schedule. Deploy it before the code that writes these columns;
the downgrade only drops what this revision added. The upgrade checks what
already exists, so re-running it after a lost version stamp is safe. On
PostgreSQL the index builds ``CONCURRENTLY``, so task writes continue meanwhile,
and a rerun rebuilds an index a failed build left invalid.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "bdd2c8a6005c"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Below the 16,384-byte bound on any one column value.
_JSON_MAX_STORED_BYTES = 16_383
# A BLOB on PostgreSQL and SQLite, whose binary types have no length; a
# VARBINARY of exactly the cap on MySQL.
_ENVELOPE = sa.LargeBinary().with_variant(VARBINARY(_JSON_MAX_STORED_BYTES), "mysql")
# Dialects that ignore declared lengths and store a value of any size.
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_TRIGGER_INDEX = "ix_scheduled_tasks_trigger"
_TRIGGER_INDEX_COLUMNS = ["workspace_id", "trigger_provider", "state", "id"]
_PROVIDER_CHECK = "ck_scheduled_tasks_trigger_provider_bytes"
_TRIGGER_CONFIG_CHECK = "ck_scheduled_tasks_trigger_config_bytes"


def _existing(table: str) -> tuple[set[str], set[str], set[str]]:
    """The table's columns, indexes and check constraints; empty when generating offline SQL."""
    if context.is_offline_mode():
        return set(), set(), set()
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns(table)}
    indexes = {index["name"] for index in inspector.get_indexes(table) if index["name"]}
    checks = {check["name"] for check in inspector.get_check_constraints(table) if check["name"]}
    return columns, indexes, checks


def upgrade() -> None:
    """Add the trigger columns and their index to tasks."""
    on_sqlite = op.get_bind().dialect.name in _SQLITE_FAMILY
    task_columns, task_indexes, task_checks = _existing("scheduled_tasks")
    with op.batch_alter_table("scheduled_tasks") as batch_op:
        if "trigger_config" not in task_columns:
            batch_op.add_column(sa.Column("trigger_config", _ENVELOPE, nullable=True))
        if "trigger_provider" not in task_columns:
            batch_op.add_column(sa.Column("trigger_provider", sa.String(32), nullable=True))
        if on_sqlite and _PROVIDER_CHECK not in task_checks:
            # SQLite ignores VARCHAR lengths: 32 characters at up to four bytes each.
            batch_op.create_check_constraint(
                _PROVIDER_CHECK,
                "trigger_provider IS NULL OR length(CAST(trigger_provider AS BLOB)) <= 128",
            )
        if on_sqlite and _TRIGGER_CONFIG_CHECK not in task_checks:
            batch_op.create_check_constraint(
                _TRIGGER_CONFIG_CHECK,
                "trigger_config IS NULL OR length(CAST(trigger_config AS BLOB)) <= 16383",
            )
    if op.get_bind().dialect.name == "postgresql":
        _create_trigger_index_concurrently()
    elif _TRIGGER_INDEX not in task_indexes:
        op.create_index(_TRIGGER_INDEX, "scheduled_tasks", _TRIGGER_INDEX_COLUMNS)


def _create_trigger_index_concurrently() -> None:
    """Build the index without blocking task writes; a rerun replaces an invalid one."""
    # CONCURRENTLY can't run in a transaction; autocommit lets writers proceed.
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an INVALID index that IF NOT EXISTS would keep.
        # Offline SQL has no catalog to read, so it only emits the build.
        invalid = (
            None
            if context.is_offline_mode()
            else (
                op.get_bind()
                .execute(
                    sa.text(
                        "SELECT i.indexrelid::regclass::text FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid "
                        "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                        "AND NOT i.indisvalid"
                    ),
                    {"table": "scheduled_tasks", "name": _TRIGGER_INDEX},
                )
                .scalar()
            )
        )
        if invalid:
            op.execute(f"DROP INDEX CONCURRENTLY {invalid}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_TRIGGER_INDEX} "
            f"ON scheduled_tasks ({', '.join(_TRIGGER_INDEX_COLUMNS)})"
        )


def downgrade() -> None:
    """Drop what the upgrade added; tasks keep every other value."""
    on_sqlite = op.get_bind().dialect.name in _SQLITE_FAMILY
    op.drop_index(_TRIGGER_INDEX, table_name="scheduled_tasks")
    with op.batch_alter_table("scheduled_tasks") as batch_op:
        if on_sqlite:
            # The rebuilt table would otherwise keep CHECKs on the dropped columns.
            batch_op.drop_constraint(_PROVIDER_CHECK, type_="check")
            batch_op.drop_constraint(_TRIGGER_CONFIG_CHECK, type_="check")
        batch_op.drop_column("trigger_provider")
        batch_op.drop_column("trigger_config")
