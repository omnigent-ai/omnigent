"""Shared clocks, payload-overflow text and direct row inspection support beta contracts."""

from __future__ import annotations

import random
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlProject, SqlScheduledTaskShare, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import kinds
from omnigent.factory.beta.memory import MAX_TEXT_BYTES
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


def stored_payload_overflow_text() -> str:
    """Return seeded ASCII under the memory text cap that still overflows the stored payload.

    Control characters grow under JSON escaping and random text barely compresses, so
    text below the text cap still exceeds the stored-payload cap.
    """
    randomizer = random.Random(80)
    text = "".join(chr(randomizer.randrange(128)) for _ in range(MAX_TEXT_BYTES - 32))
    assert len(text.encode("utf-8")) < MAX_TEXT_BYTES
    return text


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def record_project_team(db_uri: str, project: str, owner_team: str | None) -> None:
    """Record *project*'s owning team on its row, as the deployment that verifies teams does."""
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == current_workspace_id(), SqlProject.id == project)
            .values(owner_team=owner_team)
        )


def _docs(db_uri: str, project: str, kind: int, workspace: int = 0) -> dict[bytes, Any]:
    """A project's stored documents of one kind code, by key: ``(payload, expires_day)``."""
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).connect() as connection:
        rows = connection.execute(
            sa.select(docs.doc_key, docs.payload, docs.expires_day).where(
                docs.workspace_id == workspace, docs.project_id == project, docs.kind == kind
            )
        )
        return {row.doc_key: (row.payload, row.expires_day) for row in rows}


COUNTS = {"sha": "a" * 40, "added": 3, "removed": 1, "raw_added": 5, "raw_removed": 2, "files": 2}


@contextmanager
def opt_in_runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    """Create an opted-in beta project for tests that explicitly request a runtime."""
    SqlAlchemyProjectStore(db_uri).create(project, "Beta metrics", None)
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    try:
        factory.settings.update(project, actor_user_id=None, changes={"enabled": True})
        factory._stores["beta"] = store
        yield factory
    finally:
        factory.close()


@contextmanager
def recorded_build_budget(engines: list[Any]) -> Iterator[dict[str, int]]:
    """Bound requested rows from LIMITs and exact-key batches, including auxiliary SQL.

    This observes request budgets, not physical rows scanned by the database.
    """
    budget = {"reads": 0, "writes": 0, "deletes": 0}

    def key_bound(statement: Any, table: Any, context: Any) -> int:
        primary_key = list(table.primary_key)
        assert primary_key, "A budgeted read needs an indexed bound"
        bounds = {}
        for criterion in statement._where_criteria:
            # Only conjunctions narrow a primary-key lookup. An OR cannot
            # contribute one branch's bound to the whole query.
            pending = [criterion]
            while pending:
                term = pending.pop()
                if isinstance(term, sa.sql.elements.BooleanClauseList):
                    if term.operator is sa.sql.operators.and_:
                        pending.extend(term.clauses)
                    continue
                if not isinstance(term, sa.sql.elements.BinaryExpression):
                    continue
                column, value = term.left, term.right
                matched = next((key for key in primary_key if column.shares_lineage(key)), None)
                if matched is None or not isinstance(value, sa.sql.elements.BindParameter):
                    continue
                if term.operator is sa.sql.operators.eq:
                    bounds[matched] = 1
                elif term.operator is sa.sql.operators.in_op and value.expanding:
                    name = context.compiled.bind_names[value]
                    expanded = getattr(context, "_expanded_parameters", {}).get(name)
                    if expanded is not None:
                        bounds[matched] = len(expanded)
                    else:
                        assert name in context.compiled_parameters[0], "Missing IN parameter"
                        batch = context.compiled_parameters[0][name]
                        assert isinstance(batch, (list, tuple)), "Unknown IN parameter shape"
                        bounds[matched] = len(batch)
        assert all(key in bounds for key in primary_key), (
            "A budgeted read needs a LIMIT or complete primary-key constraints",
            statement,
        )
        bound = 1
        for key in primary_key:
            bound *= bounds[key]
        return bound

    def read_bound(statement: Any, context: Any) -> int:
        limit_clause = getattr(statement, "_limit_clause", None)
        if isinstance(limit_clause, sa.sql.elements.BindParameter):
            # Cached statements keep the first LIMIT value; count this execution's bind.
            name = context.compiled.bind_names[limit_clause]
            limit = context.compiled_parameters[0][name]
            assert type(limit) is int and limit >= 0, "Unknown LIMIT parameter shape"
            return limit
        tables = statement.get_final_froms()
        if not tables:
            return 1
        assert len(tables) == 1, "A budgeted join needs an explicit LIMIT"
        return key_bound(statement, tables[0], context)

    def record(_conn: Any, _cursor: Any, sql: str, _params: Any, context: Any, many: bool) -> None:
        command = sql.lstrip().split(" ", 1)[0].upper()
        if command == "SELECT":
            assert context.compiled is not None, "Raw SQL has no verified row bound"
            budget["reads"] += read_bound(context.compiled.statement, context)
        elif any(table in sql for table in ("beta_factory_docs", "beta_factory_queue")):
            assert context.compiled is not None, "Raw SQL has no verified mutation bound"
            statement = context.compiled.statement
            count = len(context.compiled_parameters) if many else 1
            if command == "INSERT":
                assert isinstance(statement, sa.sql.dml.Insert) and statement.select is None, (
                    "A budgeted insert needs explicit values"
                )
                if statement._multi_values:
                    count = sum(len(values) for values in statement._multi_values)
            elif command in {"UPDATE", "DELETE"}:
                count *= key_bound(statement, statement.table, context)
            else:
                raise AssertionError("Unknown budgeted mutation shape")
            if command == "DELETE":
                budget["deletes"] += count
            elif command in {"INSERT", "UPDATE"}:
                budget["writes"] += count

    unique = list(dict.fromkeys(engines))
    for engine in unique:
        sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield budget
    finally:
        for engine in unique:
            sa.event.remove(engine, "before_cursor_execute", record)


def _damage(db_uri: str, scope: str, kind: str, payload: dict[str, Any] | None = None) -> None:
    """Replace the payloads of *scope*'s *kind* documents with *payload*, or with bytes
    no reader can open."""
    docs = SqlBetaFactoryDoc
    damaged = payload or sa.literal(b"\x01\x00not a compression frame", sa.LargeBinary)
    with get_or_create_engine(db_uri).begin() as connection:
        changed = connection.execute(
            sa.update(docs)
            .where(docs.project_id == scope, docs.kind == kinds.DOC_KINDS[kind].code)
            .values(payload=damaged)
        )
        assert changed.rowcount


def seed_legacy_manager_grant(permissions: Any, task_id: str, user_id: str, level: int) -> None:
    """Seed persisted legacy grants: the current grant API refuses to share managers."""
    with permissions._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlScheduledTaskShare).values(
                workspace_id=current_workspace_id(),
                scheduled_task_id=task_id,
                user_id=user_id,
                level=level,
            )
        )
