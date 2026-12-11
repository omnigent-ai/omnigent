"""Add provider-neutral event-trigger configuration and occurrence receipts.

Revision ID: bdd2c8a6005c
Revises: oe1a2b3c4d5f
Create Date: 2026-11-26 00:00:00.000000

The additive columns require no backfill and have no application writer yet.
``trigger_config`` and ``event`` store JSON values as bounded storage envelopes
(``VARBINARY(16383)`` on MySQL, ``BLOB`` with a byte-length check on SQLite)
so deployments can encrypt them without a schema change.
Keep event triggers off while any running server still requires recurrence rules.
Restarting an older binary rejects this unknown schema revision: stop writers,
remove ruleless event tasks, downgrade the schema, then restart the old binary.

SQLite rebuilds scheduled_tasks to relax nullability, requiring temporary disk
space and a write lock during the copy. Schedule upgrades accordingly.
Downgrade requires all event writers to stay stopped while the guard checks
bounded transactions and the schema is restored.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects.mysql import VARBINARY, VARCHAR

from omnigent.db.db_models import Uuid16

revision: str = "bdd2c8a6005c"
down_revision: str | None = "oe1a2b3c4d5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Below the 16,384-byte bound on any one column value.
_JSON_MAX_STORED_BYTES = 16_383
# A BLOB on PostgreSQL and SQLite, whose binary types have no length; a
# VARBINARY of exactly the cap on MySQL.
_ENVELOPE = sa.LargeBinary().with_variant(VARBINARY(_JSON_MAX_STORED_BYTES), "mysql")
# Tasks the downgrade guard reads per query, in primary-key order.
_GUARD_BATCH = 500
# Dialects that ignore VARCHAR lengths and store a value of any size.
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_RECEIPT_KEY_CHECK = "ck_scheduled_task_event_receipts_key_bytes"
_PROVIDER_CHECK = "ck_scheduled_tasks_trigger_provider_bytes"
_TRIGGER_CONFIG_CHECK = "ck_scheduled_tasks_trigger_config_bytes"
_RUN_EVENT_CHECK = "ck_scheduled_task_runs_event_bytes"


def _existing_schema() -> tuple[set[str], set[str], set[str], set[str], set[str], bool, bool]:
    """Return existing columns/indexes/constraints/tables for retry-safe online upgrades."""
    if context.is_offline_mode():
        return set(), set(), set(), set(), set(), False, False
    insp = sa.inspect(op.get_bind())
    task_cols = {c["name"]: c for c in insp.get_columns("scheduled_tasks")}
    task_indexes = {i["name"] for i in insp.get_indexes("scheduled_tasks") if i["name"]}
    task_checks = {c["name"] for c in insp.get_check_constraints("scheduled_tasks") if c["name"]}
    run_cols = {c["name"] for c in insp.get_columns("scheduled_task_runs")}
    run_checks = {
        c["name"] for c in insp.get_check_constraints("scheduled_task_runs") if c["name"]
    }
    rrule_nullable = bool(task_cols.get("rrule", {}).get("nullable", False))
    has_receipts = insp.has_table("scheduled_task_event_receipts")
    return (
        set(task_cols),
        task_indexes,
        task_checks,
        run_cols,
        run_checks,
        rrule_nullable,
        has_receipts,
    )


def upgrade() -> None:
    """Add the trigger and event columns, the receipts table and the status index."""
    (
        task_cols,
        task_indexes,
        task_checks,
        run_cols,
        run_checks,
        rrule_nullable,
        has_receipts,
    ) = _existing_schema()
    on_sqlite = op.get_bind().dialect.name in _SQLITE_FAMILY

    needs_task_alter = (
        "trigger_config" not in task_cols
        or not rrule_nullable
        or "trigger_provider" not in task_cols
        or "pending_event_run_id" not in task_cols
        or (
            on_sqlite
            and (_PROVIDER_CHECK not in task_checks or _TRIGGER_CONFIG_CHECK not in task_checks)
        )
        or "ix_scheduled_tasks_trigger" not in task_indexes
    )
    if needs_task_alter:
        with op.batch_alter_table("scheduled_tasks") as batch_op:
            if "trigger_config" not in task_cols:
                batch_op.add_column(sa.Column("trigger_config", _ENVELOPE, nullable=True))
            if not rrule_nullable:
                batch_op.alter_column("rrule", existing_type=sa.String(512), nullable=True)
            if "trigger_provider" not in task_cols:
                batch_op.add_column(sa.Column("trigger_provider", sa.String(32), nullable=True))
            if "pending_event_run_id" not in task_cols:
                batch_op.add_column(sa.Column("pending_event_run_id", Uuid16(), nullable=True))
            if on_sqlite:
                # SQLite ignores VARCHAR lengths: 32 characters at up to four bytes each.
                if _PROVIDER_CHECK not in task_checks:
                    batch_op.create_check_constraint(
                        _PROVIDER_CHECK,
                        "trigger_provider IS NULL"
                        " OR length(CAST(trigger_provider AS BLOB)) <= 128",
                    )
                if _TRIGGER_CONFIG_CHECK not in task_checks:
                    batch_op.create_check_constraint(
                        _TRIGGER_CONFIG_CHECK,
                        "trigger_config IS NULL OR length(CAST(trigger_config AS BLOB)) <= 16383",
                    )
            if "ix_scheduled_tasks_trigger" not in task_indexes:
                batch_op.create_index(
                    "ix_scheduled_tasks_trigger",
                    ["state", "trigger_provider", "next_run_at", "workspace_id", "id"],
                )

    needs_run_alter = "event" not in run_cols or (on_sqlite and _RUN_EVENT_CHECK not in run_checks)
    if needs_run_alter:
        with op.batch_alter_table("scheduled_task_runs") as batch_op:
            if "event" not in run_cols:
                batch_op.add_column(sa.Column("event", _ENVELOPE, nullable=True))
            if on_sqlite and _RUN_EVENT_CHECK not in run_checks:
                batch_op.create_check_constraint(
                    _RUN_EVENT_CHECK,
                    "event IS NULL OR length(CAST(event AS BLOB)) <= 16383",
                )

    # SQLite ignores VARCHAR lengths: 256 characters at up to four bytes each.
    receipt_checks = (
        [
            sa.CheckConstraint(
                "length(CAST(trigger_key AS BLOB)) <= 1024", name=_RECEIPT_KEY_CHECK
            ),
            sa.CheckConstraint(
                "typeof(workspace_id) = 'integer'",
                name="ck_scheduled_task_event_receipts_workspace_id_integer",
            ),
            sa.CheckConstraint(
                "typeof(created_at) = 'integer'",
                name="ck_scheduled_task_event_receipts_created_at_integer",
            ),
        ]
        if on_sqlite
        else []
    )
    if not has_receipts:
        op.create_table(
            "scheduled_task_event_receipts",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("id", Uuid16(), nullable=False),
            sa.Column("scheduled_task_id", Uuid16(), nullable=False),
            sa.Column(
                "trigger_key",
                sa.String(256).with_variant(
                    VARCHAR(256, charset="utf8mb4", collation="utf8mb4_bin"), "mysql"
                ),
                nullable=False,
            ),
            sa.Column("run_id", Uuid16(), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "id"),
            sa.UniqueConstraint(
                "workspace_id",
                "scheduled_task_id",
                "trigger_key",
                name="uq_scheduled_task_event_receipts_occurrence",
            ),
            *receipt_checks,
        )
    receipt_indexes = (
        set()
        if context.is_offline_mode() or not has_receipts
        else {
            i["name"]
            for i in sa.inspect(op.get_bind()).get_indexes("scheduled_task_event_receipts")
            if i["name"]
        }
    )
    if "ix_scheduled_task_event_receipts_age" not in receipt_indexes:
        op.create_index(
            "ix_scheduled_task_event_receipts_age",
            "scheduled_task_event_receipts",
            ["workspace_id", "scheduled_task_id", "created_at", "id"],
        )


def downgrade() -> None:
    """Drop the event-trigger schema and require ``rrule`` again, if no task lacks one."""
    if context.is_offline_mode():
        raise RuntimeError("Downgrade requires a live connection to check task rules")
    _refuse_while_a_task_has_no_rule()
    # Restore the rule's NOT NULL first, so a ruleless task written after the guard
    # fails the downgrade before any event-trigger storage is dropped.
    with op.batch_alter_table("scheduled_tasks") as batch_op:
        batch_op.alter_column("rrule", existing_type=sa.String(512), nullable=False)
    op.drop_index(
        "ix_scheduled_task_event_receipts_age", table_name="scheduled_task_event_receipts"
    )
    op.drop_table("scheduled_task_event_receipts")
    on_sqlite = op.get_bind().dialect.name in _SQLITE_FAMILY
    with op.batch_alter_table("scheduled_task_runs") as batch_op:
        if on_sqlite:
            batch_op.drop_constraint(_RUN_EVENT_CHECK, type_="check")
        batch_op.drop_column("event")
    with op.batch_alter_table("scheduled_tasks") as batch_op:
        batch_op.drop_index("ix_scheduled_tasks_trigger")
        if on_sqlite:
            # The rebuilt table would otherwise keep CHECKs on the dropped columns.
            batch_op.drop_constraint(_PROVIDER_CHECK, type_="check")
            batch_op.drop_constraint(_TRIGGER_CONFIG_CHECK, type_="check")
        batch_op.drop_column("trigger_provider")
        batch_op.drop_column("pending_event_run_id")
        batch_op.drop_column("trigger_config")


def _refuse_while_a_task_has_no_rule() -> None:
    """Read every task in primary-key batches, before any DDL, and refuse on a NULL rule."""
    tasks = sa.table(
        "scheduled_tasks", sa.column("workspace_id"), sa.column("id"), sa.column("rrule")
    )
    bind = op.get_bind()
    after: tuple[object, object] | None = None
    while True:
        rows = bind.execute(_guard_page(tasks, after, bind.dialect.name)).all()
        if any(row.rrule is None for row in rows):
            raise RuntimeError(
                "Remove all task rows with NULL rrule, including retained deleted tasks, "
                "before downgrading"
            )
        if len(rows) < _GUARD_BATCH:
            return
        after = (rows[-1].workspace_id, rows[-1].id)
        if bind.dialect.name == "cockroachdb":
            bind.commit()
            bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        else:
            with op.get_context().autocommit_block():
                pass


def _guard_page(
    tasks: sa.TableClause, after: tuple[object, object] | None, dialect: str
) -> sa.Select:
    """One primary-key page of tasks after *after*, as a seek to the cursor."""
    columns = (tasks.c.workspace_id, tasks.c.id)
    page = sa.select(*columns, tasks.c.rrule).order_by(*columns).limit(_GUARD_BATCH)
    if after is None:
        return page
    if dialect == "mysql":
        # MySQL treats tuple inequalities as filters over a full index scan.
        return page.where(
            sa.or_(
                tasks.c.workspace_id > after[0],
                sa.and_(tasks.c.workspace_id == after[0], tasks.c.id > after[1]),
            )
        )
    return page.where(sa.tuple_(*columns) > after)
