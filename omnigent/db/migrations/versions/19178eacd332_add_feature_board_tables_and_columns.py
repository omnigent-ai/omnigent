"""Add the feature-branch project board's tables and columns on top of Factory's.

Revision ID: 19178eacd332
Revises: 2f989bb985f7

The project board from the feature branch shares Factory's five ticket tables and
adds columns and tables of its own. This revision adds them to a database at
Factory's schema:

- columns on ``project_tickets`` (legacy ``status``, ``plan`` and summaries, the short
  ``number``), ``project_identities`` (``model``, ``effort``, ``scope``,
  ``project_agent_id``), ``project_shares`` (``role``), ``projects`` (main session,
  legacy orchestrator session, ticket stages, mandate and mandate proposals),
  ``scheduled_tasks`` (project identity, catch-up window) and the conversation
  metadata (attention);
- the board's own tables: ticket counters, reads, links and stage moves, merged
  pull requests, commit line stats, KPI revisions, identity proposals, ownership
  transfers, Slack bindings and relay tables, usage events, and daily costs;
- the ``memories`` owner check, widened from users (``1``) to users and projects
  (``1, 2``) so a project can own memory.

Every new column is nullable or has a server default, so existing rows stay valid
and older servers keep working. Table and column definitions come from the ORM
models, so they match what the running code maps. Each step checks the live schema
first, so a retry after an interruption succeeds.

This branch replaces the feature branch's own migration chain. A database already
migrated by the feature branch can't be upgraded with it; start from a fresh
database or one at Factory's schema.

The downgrade drops the added tables, indexes and columns, which discards their data.
It refuses while any project owns memory; delete those rows (``actor_type = 2``) first.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

from omnigent.db import ConversationBase, OmnigentBase

revision: str = "19178eacd332"
down_revision: str | None = "2f989bb985f7"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_NEW_COLUMNS: dict[str, tuple[str, ...]] = {
    "project_tickets": ("status", "completion_summary", "plan", "review_summary", "number"),
    "project_identities": ("model", "effort", "scope", "project_agent_id"),
    "project_shares": ("role",),
    "projects": (
        "main_session_id",
        "orchestrator_session_id",
        "ticket_stages",
        "mandate",
        "mandate_proposals",
    ),
    "scheduled_tasks": ("project_identity_id", "catch_up_window_seconds"),
    "omnigent_conversation_metadata": ("attention_pending", "attention_at"),
}

_NEW_INDEXES: dict[str, tuple[str, ...]] = {
    "project_tickets": ("ix_project_tickets_status", "ux_project_tickets_number"),
    "scheduled_tasks": ("ix_scheduled_tasks_catch_up",),
}

_NEW_TABLES: tuple[str, ...] = (
    "project_ticket_counters",
    "project_ticket_reads",
    "project_ticket_links",
    "project_ticket_stage_moves",
    "project_ticket_stage_move_builds",
    "project_merged_prs",
    "project_merged_pr_refreshes",
    "project_commit_line_stats",
    "project_kpi_revisions",
    "project_role_kpi_revisions",
    "project_identity_proposals",
    "project_ownership_transfers",
    "project_slack_bindings",
    "project_slack_threads",
    "project_slack_messages",
    "project_slack_outbox",
    "project_slack_audit",
    "usage_events",
    "session_daily_cost",
    "project_daily_cost",
)


_MEMORIES = "memories"
_USER_ONLY_CHECK = "ck_memories_actor_type"
_OWNER_CHECK = "ck_memories_owner_type"
_PROJECT_OWNER = 2


def _model_table(name: str) -> sa.Table:
    for base in (OmnigentBase, ConversationBase):
        table = base.metadata.tables.get(name)
        if table is not None:
            return table
    raise LookupError(f"no ORM table named {name}")


def _column_names(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    indexes = sa.inspect(op.get_bind()).get_indexes(table)
    return {name for index in indexes if (name := index["name"]) is not None}


def _check_names(table: str) -> set[str]:
    checks = sa.inspect(op.get_bind()).get_check_constraints(table)
    return {name for check in checks if (name := check["name"]) is not None}


def upgrade() -> None:
    """Add the board's columns and indexes, then create its tables."""
    bind = op.get_bind()
    for table_name, columns in _NEW_COLUMNS.items():
        existing = _column_names(table_name)
        model = _model_table(table_name)
        for column_name in columns:
            if column_name not in existing:
                op.add_column(table_name, model.c[column_name]._copy())
    for table_name, index_names in _NEW_INDEXES.items():
        existing = _index_names(table_name)
        model_indexes = {str(index.name): index for index in _model_table(table_name).indexes}
        for index_name in index_names:
            if index_name not in existing:
                model_indexes[index_name].create(bind)
    for table_name in _NEW_TABLES:
        _model_table(table_name).create(bind, checkfirst=True)
    checks = _check_names(_MEMORIES)
    if _OWNER_CHECK not in checks:
        with op.batch_alter_table(_MEMORIES) as batch:
            # A distinct name lets CockroachDB replace the check in one transaction.
            if _USER_ONLY_CHECK in checks:
                batch.drop_constraint(_USER_ONLY_CHECK, type_="check")
            batch.create_check_constraint(_OWNER_CHECK, "actor_type IN (1, 2)")


def downgrade() -> None:
    """Drop the board's tables, indexes and columns, and restore the user-only memory check."""
    bind = op.get_bind()
    checks = _check_names(_MEMORIES)
    if _OWNER_CHECK in checks:
        if context.is_offline_mode():
            raise RuntimeError("Downgrade requires a live connection to check memory owners")
        memories = sa.table(_MEMORIES, sa.column("actor_type"))
        owned = sa.select(memories.c.actor_type).where(memories.c.actor_type == _PROJECT_OWNER)
        if bind.execute(owned.limit(1)).first():
            raise RuntimeError("Delete project memory (actor_type = 2) before downgrading")
        with op.batch_alter_table(_MEMORIES) as batch:
            batch.drop_constraint(_OWNER_CHECK, type_="check")
            batch.create_check_constraint(_USER_ONLY_CHECK, "actor_type IN (1)")
    for table_name in reversed(_NEW_TABLES):
        _model_table(table_name).drop(bind, checkfirst=True)
    for table_name, index_names in _NEW_INDEXES.items():
        existing = _index_names(table_name)
        for index_name in index_names:
            if index_name in existing:
                op.drop_index(index_name, table_name=table_name)
    for table_name, columns in _NEW_COLUMNS.items():
        existing = _column_names(table_name)
        with op.batch_alter_table(table_name) as batch:
            for column_name in columns:
                if column_name in existing:
                    batch.drop_column(column_name)
