"""Small helpers shared by the beta store and worker tests."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.compression import decode
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Project
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.session_pull_request_store import (
    FetchedState,
    PullRequestReport,
    SessionPullRequestStore,
)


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


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def record_doc_reads(
    store: SqlAlchemyBetaFactoryStore, monkeypatch: pytest.MonkeyPatch
) -> list[int]:
    """Record how many rows each ``list_docs`` call on *store* fetches from the database.

    The store reads one row past the requested limit to see whether another page
    follows, so a call that returns a next cursor has fetched its limit and one row more.
    Terminal pages also count rows whose envelopes could not be read.
    """
    reads: list[int] = []
    original = store.list_docs

    def record(*args: Any, **kwargs: Any) -> Any:
        page = original(*args, **kwargs)
        reads.append(
            kwargs["limit"] + 1
            if page.next_cursor is not None
            else len(page.items) + page.unreadable
        )
        return page

    monkeypatch.setattr(store, "list_docs", record)
    return reads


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


@contextmanager
def _statements(engines: list[sa.Engine]) -> Iterator[list[str]]:
    """Record the SQL each engine runs inside the ``with`` block."""
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    for engine in engines:
        sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        for engine in engines:
            sa.event.remove(engine, "before_cursor_execute", record)


def _cipher_down(patch: pytest.MonkeyPatch, cipher: Any, what: str) -> None:
    """Make *cipher* unreachable for every ``"decrypt"``, for a ``"counter"``'s decrypt
    only, or for every ``"encrypt"``."""
    decrypt = cipher.decrypt

    def refuse(*_args: Any) -> Any:
        raise RuntimeError("the key service is down")

    def refuse_counters(metadata: dict[str, str], ciphertext: bytes) -> bytes:
        framed = decrypt(metadata, ciphertext)
        try:
            payload = json.loads(decode(framed) or "")
        except ValueError:
            # Text, not a JSON payload.
            return framed
        # The store's counters are the only payloads of this shape.
        if isinstance(payload, dict) and payload.keys() == {"v", "n"}:
            refuse()
        return framed

    if what == "encrypt":
        patch.setattr(cipher, "encrypt", refuse)
    else:
        patch.setattr(cipher, "decrypt", refuse if what == "decrypt" else refuse_counters)


URL = "https://example.com/team/repo/pull/7"
COUNTS = {"sha": "a" * 40, "added": 3, "removed": 1, "raw_added": 5, "raw_removed": 2, "files": 2}


def _project(runtime: FactoryRuntime, project: str) -> Project:
    result = runtime.project(project)
    assert result is not None
    return result


def _session(
    runtime: FactoryRuntime,
    project: str,
    url: str = URL,
    *,
    relationship: str = "created",
    state: str = "MERGED",
    workspace: str | None = None,
    parent_conversation_id: str | None = None,
) -> str:
    conversations = runtime.conversation_store
    assert conversations is not None
    session = conversations.create_conversation(
        conversation_id=uuid.uuid4().hex,
        workspace=workspace,
        parent_conversation_id=parent_conversation_id,
    )
    conversations.set_conversation_project(session.id, project)
    prs = SessionPullRequestStore(conversations.storage_location)
    host = urlsplit(url).hostname
    assert host is not None
    report = PullRequestReport(url, "github", host, "team/repo", 7, relationship, 1, 2)
    prs.apply_report(
        session.id,
        [report],
        fetched=FetchedState(url, 7, state, False),
        requested_at=10,
        complete=True,
    )
    return session.id


def finish_pr_refresh(runtime: Any, project: Any) -> dict[str, Any]:
    """Drive explicit steps for scenarios that assert a finished snapshot."""
    from omnigent.factory.beta.pr_metrics import refresh

    for _ in range(20_000):
        result = refresh(runtime, project)
        if result["complete"]:
            return runtime.beta.get_doc(project.id, "merged_prs_refresh", "refresh").payload
    raise AssertionError("The bounded PR build did not finish")


def snapshot_key(store: Any, project: str, key: str) -> str:
    """Address a PR row in the served generation, or the first building generation."""
    if ":" in key:
        return key
    head = store.get_doc(project, "merged_prs_refresh", "refresh")
    assert head is not None
    generation = head.payload.get("generation") or head.payload["building_generation"]
    return f"{generation}:{key}"


def snapshot_page(store: Any, project: str, **kwargs: Any) -> Any:
    """Inspect one physical page of the served snapshot without mixing generations."""
    prefix = snapshot_key(store, project, "")
    return store.list_docs(project, "merged_prs", prefix=prefix, **kwargs)


async def finish_http_pr_refresh(client: Any, url: str, **kwargs: Any) -> Any:
    """Drive explicit HTTP steps in scenarios that inspect a completed snapshot."""
    for _ in range(20_000):
        response = await client.post(url, **kwargs)
        if response.status_code != 200 or not response.json()["building"]:
            return response
    raise AssertionError("The bounded PR build did not finish")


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
