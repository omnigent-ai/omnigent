"""Tests for SqlAlchemyAgentStore."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from typing import Any

import httpx
import pytest
import respx
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError, StatementError

from omnigent.db import utils as db_utils
from omnigent.db.db_models import SqlAgent, current_workspace_id, workspace_scope
from omnigent.db.enum_codecs import encode_agent_kind
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import create_small_pool_engine, get_or_create_engine, shared_read_scope
from omnigent.entities import Agent, PagedList
from omnigent.errors import OmnigentError, StaleCursorError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.agent_store.sqlalchemy_store import (
    _RECOVERY_CURSORS,
    _USER_AGENT_READ_CAP,
    SqlAlchemyAgentStore,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.util.uuid import InvalidUuidError
from tests._helpers.import_host_harness import serving_features
from tests._helpers.statements import recorded_statements


def test_create_and_get(agent_store: SqlAlchemyAgentStore) -> None:
    agent = agent_store.create(
        agent_id="88089a8b5dd4eb29fe17d41b2b028cfa",
        name="gpt-4",
        bundle_location="ag_test_gpt4/fakehash",
    )
    assert len(agent.id) == 32
    assert agent.name == "gpt-4"

    fetched = agent_store.get(agent.id)
    assert fetched is not None
    assert fetched.id == agent.id
    assert fetched.name == "gpt-4"
    assert agent_store.get_many([agent.id, "5ff5b2e31fe10beb80134394037b17b0", agent.id]) == {
        agent.id: agent
    }
    assert agent_store.get_many([]) == {}
    assert AgentStore.get_many(agent_store, [agent.id]) == {agent.id: agent}
    with workspace_scope(42):
        assert agent_store.get_many([agent.id]) == {}


def _agent_ids(count: int) -> list[str]:
    return [f"ab{index:030x}" for index in range(count)]


def _seed_agents(engine: sa.Engine, ids: list[str]) -> dict[str, Agent]:
    workspace = current_workspace_id()
    agents = {}
    rows = []
    for index, agent_id in enumerate(ids):
        kind = "server" if index % 3 == 1 else "user"
        agent = Agent(
            id=agent_id,
            name=f"agent-{workspace}-{index}",
            created_at=1_700_000_000 + index,
            bundle_location=f"{agent_id}/hash",
            kind=kind,
            created_by="owner@example.com" if kind == "user" else None,
            project_id=f"{index + 1:032x}" if index % 3 == 0 else None,
        )
        agents[agent_id] = agent
        row = vars(agent).copy()
        del row["session_id"]
        rows.append(dict(row, workspace_id=workspace, kind=encode_agent_kind(kind)))
    with engine.begin() as connection:
        connection.execute(sa.insert(SqlAgent), rows)
    return agents


def _assert_get_many_parity(
    store: SqlAlchemyAgentStore,
    ids: list[str],
    expected: dict[str, Agent],
    chunks: list[int],
    *,
    include_project: bool = False,
) -> None:
    engine = store._engine
    reads: list[tuple[str, Any, str]] = []

    def capture(
        _conn: Any, _cursor: Any, sql: str, params: Any, context: Any, _many: bool
    ) -> None:
        if "FROM agents" in sql:
            assert current_query_name() == "omnigent.agent_store.load_agents"
            mysql_sql = str(context.compiled.statement.compile(dialect=mysql.dialect()))
            reads.append((sql, params, mysql_sql))

    if not include_project:
        expected = {key: replace(agent, project_id=None) for key, agent in expected.items()}
    with serving_features(set()) as active:
        for bounded in (False, True):
            if bounded:
                active.add(Feature.BOUNDED_STORE_READS_P1)
            reads.clear()
            sa.event.listen(engine, "before_cursor_execute", capture)
            try:
                with recorded_statements(engines=[engine]) as statements:
                    result = store.get_many(ids, include_project=include_project)
            finally:
                sa.event.remove(engine, "before_cursor_execute", capture)
            assert result == expected
            if not ids:
                assert statements == []
                continue

            # Count the whole operation, excluding only SQLite session setup.
            setup = {"PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"}
            queries = [sql for sql in statements if sql not in setup]
            assert queries == [sql for sql, _, _ in reads]
            sizes = chunks if bounded else [len(ids)]
            assert [len(params) - 1 for _, params, _ in reads] == sizes
            for sql, params, mysql_sql in reads:
                assert sql.startswith("SELECT ") and "agents.id IN (" in sql
                assert ("agents.project_id" in sql) == include_project
                if not bounded:
                    assert "FORCE INDEX" not in sql and "FORCE INDEX" not in mysql_sql
                    continue
                assert "FORCE INDEX (PRIMARY)" in mysql_sql
                if engine.dialect.name == "mysql":
                    assert "FORCE INDEX (PRIMARY)" in sql
                elif engine.dialect.name == "sqlite":
                    _assert_agent_pk_lookup(engine, sql, params)


def _assert_agent_pk_lookup(engine: sa.Engine, sql: str, params: tuple[Any, ...]) -> None:
    with engine.connect() as connection:
        plan = str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
    assert "SEARCH agents USING INDEX sqlite_autoindex_agents_1" in plan, plan
    assert "workspace_id=? AND id=?" in plan, plan
    assert "SCAN" not in plan and "TEMP B-TREE" not in plan, plan


@pytest.mark.parametrize("include_project", [False, True])
@pytest.mark.parametrize(
    ("size", "chunks"),
    [
        (0, []),
        (1, [1]),
        (199, [199]),
        (200, [200]),
        (201, [200, 1]),
        (400, [200, 200]),
        (401, [200, 200, 1]),
        (510, [200, 200, 110]),
    ],
)
def test_get_many_chunk_boundaries(
    agent_store: SqlAlchemyAgentStore,
    conversation_store: SqlAlchemyConversationStore,
    size: int,
    chunks: list[int],
    include_project: bool,
) -> None:
    ids = _agent_ids(size)
    expected = {}
    if ids:
        known = [key for index, key in enumerate(ids) if index != 2 and index % 9 != 7]
        expected = _seed_agents(agent_store._engine, known)
    if size > 2:
        # Session agents are user rows. Batch reads omit the reverse conversation lookup.
        session = conversation_store.create_session_with_agent(
            agent_id=ids[2],
            agent_name="session",
            agent_bundle_location=f"{ids[2]}/session",
            agent_description="Session-scoped agent",
            created_by="session@example.com",
        )
        expected[ids[2]] = replace(session.agent, session_id=None)
    _assert_get_many_parity(
        agent_store, ids[::-1], expected, chunks, include_project=include_project
    )


def test_get_many_uuid_spellings(agent_store: SqlAlchemyAgentStore) -> None:
    ids = _agent_ids(200)
    expected = _seed_agents(agent_store._engine, ids)
    aliases = [ids[0].upper(), str(uuid.UUID(ids[1])), f"ag_{ids[2]}"]
    _assert_get_many_parity(agent_store, aliases, {key: expected[key] for key in ids[:3]}, [3])
    _assert_get_many_parity(agent_store, ids + aliases + ids[:20], expected, [200])

    short = [" " * 32, " " * 30 + "ab"]
    _assert_get_many_parity(agent_store, short, {}, [2])
    _assert_get_many_parity(agent_store, short + ids + aliases, expected, [200, 2])


def test_get_many_invalid_uuid(agent_store: SqlAlchemyAgentStore) -> None:
    with serving_features(set()) as active:
        for ids in (["not-a-uuid"], [*_agent_ids(200), "not-a-uuid"]):
            active.clear()
            with pytest.raises(StatementError) as legacy:
                agent_store.get_many(ids)
            active.add(Feature.BOUNDED_STORE_READS_P1)
            with pytest.raises(StatementError) as bounded:
                agent_store.get_many(ids)
            assert isinstance(legacy.value.orig, InvalidUuidError)
            assert isinstance(bounded.value.orig, InvalidUuidError)
            assert bounded.value.orig.args == legacy.value.orig.args


def test_get_many_workspace_isolation(agent_store: SqlAlchemyAgentStore) -> None:
    ids = _agent_ids(202)
    local = _seed_agents(agent_store._engine, ids[:-1])
    with workspace_scope(current_workspace_id() + 1):
        other = _seed_agents(agent_store._engine, [ids[0], *ids[200:]])
        _assert_get_many_parity(agent_store, ids, other, [200, 2], include_project=True)
    _assert_get_many_parity(agent_store, ids, local, [200, 2], include_project=True)


@contextmanager
def _cached_engine(uri: str, engine: sa.Engine) -> Iterator[None]:
    # All session makers must bind to this pool when the store is constructed.
    key = db_utils.normalize_database_url(uri)
    previous = db_utils._engine_cache.get(key)
    db_utils._engine_cache[key] = engine
    try:
        yield
    finally:
        if previous is None:
            db_utils._engine_cache.pop(key, None)
        else:
            db_utils._engine_cache[key] = previous
        engine.dispose()


def test_get_many_releases_shared_checkout_before_chunk_transactions(db_uri: str) -> None:
    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    with _cached_engine(db_uri, engine):
        store = SqlAlchemyAgentStore(db_uri)
        assert store._engine is engine
        ids = _agent_ids(510)
        expected = _seed_agents(engine, ids)
        events: list[str] = []

        @sa.event.listens_for(engine, "checkout")
        def checkout(*_: object) -> None:
            events.append("checkout")

        @sa.event.listens_for(engine, "checkin")
        def checkin(*_: object) -> None:
            events.append("checkin")

        @sa.event.listens_for(engine, "begin")
        def begin(*_: object) -> None:
            events.append("begin")

        @sa.event.listens_for(engine, "commit")
        @sa.event.listens_for(engine, "rollback")
        def end(*_: object) -> None:
            events.append("end")

        @sa.event.listens_for(engine, "before_cursor_execute")
        def read(_conn: object, _cursor: object, sql: str, params: Any, *_: object) -> None:
            if "agents.id IN (" in sql:
                events.append(f"read {len(params) - 1}")

        with serving_features(set()) as active, shared_read_scope():
            assert store.get(ids[1]) == expected[ids[1]]
            legacy = store.get_many(ids, include_project=True)
            assert legacy == expected
            assert events == ["checkout", "begin", "read 510"]
            events.clear()

            active.add(Feature.BOUNDED_STORE_READS_P1)
            assert store.get_many(ids, include_project=True) == legacy
            assert events == ["end", "checkin"] + [
                event
                for size in (200, 200, 110)
                for event in ("checkout", "begin", f"read {size}", "end", "checkin")
            ]
            assert store.get(ids[1]) == expected[ids[1]]


def test_get_many_observes_deletion_between_chunks(agent_store: SqlAlchemyAgentStore) -> None:
    engine = agent_store._engine
    ids = _agent_ids(202)
    workspace = current_workspace_id()
    expected = _seed_agents(engine, ids)
    victim = ids[200]
    with workspace_scope(workspace + 1):
        other = _seed_agents(engine, [victim])

    # Hold a second connection so its commit lands exactly between the two reads.
    with engine.connect() as writer:

        def delete_after_first_chunk(*_: object) -> None:
            with writer.begin():
                writer.execute(
                    sa.delete(SqlAgent).where(
                        SqlAgent.workspace_id == workspace, SqlAgent.id == victim
                    )
                )

        sa.event.listen(engine, "checkin", delete_after_first_chunk, once=True)
        try:
            with serving_features({Feature.BOUNDED_STORE_READS_P1}):
                result = agent_store.get_many(ids, include_project=True)
        finally:
            sa.event.remove(engine, "checkin", delete_after_first_chunk)

    del expected[victim]
    with serving_features(set()):
        assert result == expected == agent_store.get_many(ids, include_project=True)
    with workspace_scope(workspace + 1):
        _assert_get_many_parity(agent_store, [victim], other, [1], include_project=True)


def test_get_many_d1_hydration_respects_100_bind_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    base = "http://d1.test/db"
    uri = "cloudflare_d1://acct:token@db"
    monkeypatch.setenv("CF_D1_BASE_URL", base)
    binds: list[int] = []

    def raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql, params = body["sql"], body.get("params") or []
        assert len(params) <= 100, sql
        if "FROM agents" in sql:
            assert "agents.id IN (" in sql
            assert params[0] == current_workspace_id()
            binds.append(len(params))
        # D1 auto-commits each request.
        results: dict[str, Any] = {"columns": [], "rows": []}
        if sql.lstrip().split()[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}:
            cursor = backing.execute(sql, params)
            if cursor.description:
                results["columns"] = [col[0] for col in cursor.description]
                results["rows"] = cursor.fetchall()
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": [{"results": results, "meta": {}, "success": True}],
            },
        )

    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):
        router.post(f"{base}/raw").mock(side_effect=raw)
        engine = sa.create_engine(uri)
        with _cached_engine(uri, engine):
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            SqlAgent.metadata.tables["agents"].create(engine)
            store = SqlAlchemyAgentStore(uri)
            ids = _agent_ids(105)
            expected = _seed_agents(engine, ids)
            with serving_features({Feature.BOUNDED_STORE_READS_P1}):
                assert store.get_many(ids, include_project=True) == expected
            assert binds == [100, 7]  # workspace plus 99 and 6 ids


def test_get_nonexistent(agent_store: SqlAlchemyAgentStore) -> None:
    assert agent_store.get("5ff5b2e31fe10beb80134394037b17b0") is None


def test_get_by_name(agent_store: SqlAlchemyAgentStore, db_uri: str) -> None:
    agent_store.create(
        agent_id="d949d15d8243d399d68ce236abee269d",
        name="claude",
        bundle_location="ag_test_claude/fakehash",
    )
    with recorded_statements(db_uri) as statements:
        found = agent_store.get_by_name("claude")
        assert agent_store.get_by_name("missing") is None
    assert found is not None
    assert found.name == "claude"
    lookups = [statement for statement in statements if "FROM agents" in statement]
    assert len(lookups) == 2
    assert all("LIMIT" in statement for statement in lookups)

    duplicate = agent_store.create(uuid.uuid4().hex, "second", "ag_second/fakehash")
    with agent_store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlAgent)
            .where(
                SqlAgent.workspace_id == current_workspace_id(),
                SqlAgent.id == duplicate.id,
            )
            .values(name="claude")
        )
    with pytest.raises(sa.exc.MultipleResultsFound):
        agent_store.get_by_name("claude")


def test_create_rejects_duplicate_template_name(agent_store: SqlAlchemyAgentStore) -> None:
    """Template names are unique within a workspace, enforced by the store.

    The DB has no partial unique index (MySQL can't build one), so the store's
    create() is the guard.
    """
    agent_store.create(
        agent_id="7881b57b13260d58fd37b103ee69db65",
        name="dup-name",
        bundle_location="ag_dup_a/fakehash",
    )
    with pytest.raises(IntegrityError):
        agent_store.create(
            agent_id="d924ef7a50570dbbf38c67b059afc7ef",
            name="dup-name",
            bundle_location="ag_dup_b/fakehash",
        )


def test_get_by_name_and_list_hide_session_scoped_agents(
    agent_store: SqlAlchemyAgentStore,
    db_uri: str,
) -> None:
    """Public agent lookup APIs return only template agents."""
    engine = get_or_create_engine(db_uri)
    with engine.begin() as conn:
        # kind moved to omnigent_conversation_metadata; conversations no longer has it.
        conn.execute(
            sa.text(
                "INSERT INTO conversations "
                "(id, created_at, updated_at, root_conversation_id) "
                "VALUES (:id, :ts, :ts, :id)",
            ),
            # Raw SQL bypasses the Uuid16 TypeDecorator, so bind 16 raw bytes;
            # a 32-char hex string overflows the BINARY(16) column on MySQL.
            {"id": bytes.fromhex("3e2c8fc48e056223d18a47a8d4660491"), "ts": 1700000000},
        )
        conn.execute(
            sa.text(
                "INSERT INTO agents "
                "(id, created_at, name, bundle_location, version, kind) "
                "VALUES (:id, :ts, :name, :loc, 1, 2)",  # kind=2 → 'session'
            ),
            {
                "id": bytes.fromhex("6ec5d35246127ba7b23bd47aa95208ec"),
                "ts": 1700000001,
                "name": "session-only-agent",
                "loc": "ag_agent_store_session/bundle",
            },
        )
    template_agent = agent_store.create(
        agent_id="ee6a8659002db5242a56278b73f7a06d",
        name="template-agent",
        bundle_location="ag_agent_store_template/bundle",
    )

    assert agent_store.get_by_name("session-only-agent") is None
    page = agent_store.list(limit=100, order="asc")
    listed_names = [agent.name for agent in page.data]
    assert "session-only-agent" not in listed_names
    assert template_agent.name in listed_names


def test_create_with_description(agent_store: SqlAlchemyAgentStore) -> None:
    agent = agent_store.create(
        agent_id="81b344a1abb05d6096989e2aff583e37",
        name="helper",
        bundle_location="ag_test_helper/fakehash",
        description="A helper agent",
    )
    assert agent.description == "A helper agent"


def test_delete(agent_store: SqlAlchemyAgentStore) -> None:
    agent = agent_store.create(
        agent_id="ef3b53ae229c2fa6af1e4189fa27b74e",
        name="temp",
        bundle_location="ag_test_temp/fakehash",
    )
    assert agent_store.delete(agent.id) is True
    assert agent_store.get(agent.id) is None
    assert agent_store.delete(agent.id) is False


def test_list_pagination(agent_store: SqlAlchemyAgentStore) -> None:
    for i in range(5):
        agent_store.create(
            agent_id=f"{i:032x}", name=f"agent-{i}", bundle_location=f"{i:032x}/fakehash"
        )

    page1 = agent_store.list(limit=2)
    assert len(page1.data) == 2
    assert page1.has_more is True

    page2 = agent_store.list(limit=2, after=page1.last_id)
    assert len(page2.data) == 2
    assert page2.has_more is True

    page3 = agent_store.list(limit=2, after=page2.last_id)
    assert len(page3.data) == 1
    assert page3.has_more is False


def test_list_returns_newest_first(agent_store: SqlAlchemyAgentStore) -> None:
    a1 = agent_store.create(
        agent_id="7dc777d26c3e1b66897f9fa0bf4848fb",
        name="first",
        bundle_location="ag_test_first/fakehash",
    )
    a2 = agent_store.create(
        agent_id="c7ba0ac9893ab0ecef5f36f17b808045",
        name="second",
        bundle_location="ag_test_second/fakehash",
    )
    page = agent_store.list()
    ids = {a.id for a in page.data}
    # Both returned; ordering is (created_at DESC, id DESC) —
    # same-second items are ordered by ID, not insertion order.
    assert ids == {a1.id, a2.id}


def test_list_order_asc(agent_store: SqlAlchemyAgentStore) -> None:
    for i in range(3):
        agent_store.create(
            agent_id=f"{i:032x}", name=f"agent-{i}", bundle_location=f"{i:032x}/fakehash"
        )
    page_desc = agent_store.list(order="desc")
    page_asc = agent_store.list(order="asc")
    assert [a.id for a in page_asc.data] == list(reversed([a.id for a in page_desc.data]))


def test_list_before_cursor(agent_store: SqlAlchemyAgentStore) -> None:
    for i in range(5):
        agent_store.create(
            agent_id=f"{i:032x}", name=f"agent-{i}", bundle_location=f"{i:032x}/fakehash"
        )
    # Paginate with after, then use before on the last page's first item
    # to go backwards and verify no overlap.
    page1 = agent_store.list(limit=3)
    page2 = agent_store.list(limit=3, after=page1.last_id)
    # before the first item of page2 should give us page1's items
    back = agent_store.list(limit=3, before=page2.first_id)
    assert [a.id for a in back.data] == [a.id for a in page1.data]


def test_list_asc_with_after_cursor(agent_store: SqlAlchemyAgentStore) -> None:
    for i in range(5):
        agent_store.create(
            agent_id=f"{i:032x}", name=f"agent-{i}", bundle_location=f"{i:032x}/fakehash"
        )
    page1 = agent_store.list(limit=2, order="asc")
    assert len(page1.data) == 2
    assert page1.has_more is True

    page2 = agent_store.list(limit=2, order="asc", after=page1.last_id)
    assert len(page2.data) == 2
    assert page2.has_more is True

    page3 = agent_store.list(limit=2, order="asc", after=page2.last_id)
    assert len(page3.data) == 1
    assert page3.has_more is False

    # All pages together should equal the full asc listing
    all_ids = [a.id for a in page1.data + page2.data + page3.data]
    full_asc = agent_store.list(limit=100, order="asc")
    assert all_ids == [a.id for a in full_asc.data]


@pytest.mark.parametrize("listing", ["asc", "desc", "project"])
def test_list_pages_seek_the_cursor_among_rows_sharing_its_created_at(
    agent_store: SqlAlchemyAgentStore, monkeypatch: pytest.MonkeyPatch, listing: str
) -> None:
    """Rows sharing a timestamp page by id, and each page seeks the whole sort key."""
    monkeypatch.setattr("omnigent.stores.agent_store.sqlalchemy_store.now_epoch", lambda: 1_000)
    project_id = uuid.uuid4().hex
    if listing == "project":
        SqlAlchemyProjectStore(agent_store.storage_location).create(project_id, "Board", None)
    for i in range(7):
        agent_id = uuid.uuid4().hex
        if listing == "project":
            agent_store.create_project_agent(
                agent_id,
                f"agent-{i}",
                f"{agent_id}/hash",
                owner=None,
                project_id=project_id,
            )
        else:
            agent_store.create(agent_id, f"agent-{i}", f"{agent_id}/hash")

    def page_after(limit: int, after: str | None = None):
        if listing == "project":
            return agent_store.list_project_agents(None, project_id, limit=limit, after=after)
        return agent_store.list(limit=limit, after=after, order=listing)

    everything = [a.id for a in page_after(100).data]
    assert len(everything) == 7
    statements: list[tuple[str, object]] = []

    def capture(
        _conn: object, _cursor: object, statement: str, params: object, *_: object
    ) -> None:
        if "LIMIT" in statement:
            statements.append((statement, params))

    sa.event.listen(agent_store._engine, "before_cursor_execute", capture)
    try:
        walked, after = [], None
        while True:
            page = page_after(3, after)
            walked += [a.id for a in page.data]
            if not page.has_more:
                break
            after = page.last_id
        if listing != "project":
            back = agent_store.list(limit=3, before=everything[3], order=listing)
            assert [a.id for a in back.data] == everything[:3]
    finally:
        sa.event.remove(agent_store._engine, "before_cursor_execute", capture)

    assert walked == everything
    assert len(statements) >= 3
    if agent_store._engine.dialect.name != "sqlite":
        return
    with agent_store._engine.connect() as connection:
        for statement, params in statements[1:]:
            plan = str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params).all())
            index = (
                "ix_agents_owner_project_created"
                if listing == "project"
                else "ix_agents_kind_owner_created"
            )
            assert index in plan and "(created_at,id)" in plan, plan


def test_list_mysql_deep_page_seeks_to_the_cursor(
    agent_store: SqlAlchemyAgentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On MySQL a page deep in rows sharing one timestamp examines O(limit) rows."""
    import re

    if agent_store._engine.dialect.name != "mysql":
        pytest.skip("MySQL execution-plan regression")
    monkeypatch.setattr("omnigent.stores.agent_store.sqlalchemy_store.now_epoch", lambda: 1_000)
    for i in range(600):
        agent_store.create(uuid.uuid4().hex, f"agent-{i}", f"loc-{i}/hash")
    with agent_store._engine.begin() as connection:
        connection.exec_driver_sql("ANALYZE TABLE agents").all()
    cursor = agent_store.list(limit=500, order="asc").data[-1].id
    plans: list[str] = []

    def explain(conn: Any, _cursor: object, statement: str, params: object, *_: object) -> None:
        if statement.startswith("SELECT agents.") and "LIMIT" in statement:
            plans.append(conn.exec_driver_sql("EXPLAIN ANALYZE " + statement, params).scalar_one())

    sa.event.listen(agent_store._engine, "before_cursor_execute", explain)
    try:
        page = agent_store.list(limit=50, after=cursor, order="asc")
    finally:
        sa.event.remove(agent_store._engine, "before_cursor_execute", explain)

    assert len(page.data) == 50
    assert len(plans) == 1
    assert "Index range scan" in plans[0], plans[0]
    examined = [
        float(value) for value in re.findall(r"actual time=[^)]*? rows=([\d.]+)", plans[0])
    ]
    assert examined and max(examined) <= 51, plans[0]


# ── Update tests ───────────────────────────────────────────────


def test_update_agent(agent_store: SqlAlchemyAgentStore) -> None:
    """update() changes bundle_location, bumps version, sets updated_at."""
    agent = agent_store.create(
        agent_id="409a6849f6efefc6ba8da809a29b9b0b",
        name="updatable",
        bundle_location="ag_test_upd/hash1",
        description="Original description",
    )
    # version=1 and updated_at=None on creation
    assert agent.version == 1
    assert agent.updated_at is None

    updated = agent_store.update("409a6849f6efefc6ba8da809a29b9b0b", "ag_test_upd/hash2")
    assert updated is not None
    assert updated.version == 2
    assert updated.bundle_location == "ag_test_upd/hash2"
    assert updated.updated_at is not None
    # Name stays the same
    assert updated.name == "updatable"
    assert updated.description == "Original description"
    replaced = agent_store.update(agent.id, "ag_test_upd/hash3", description="Replacement")
    assert replaced is not None and replaced.description == "Replacement"
    cleared = agent_store.update(agent.id, "ag_test_upd/hash4", description=None)
    assert cleared is not None and cleared.description is None and cleared.version == 4
    assert agent_store.get(agent.id) == cleared


def test_update_nonexistent_agent(agent_store: SqlAlchemyAgentStore) -> None:
    """update() returns None for a nonexistent agent."""
    assert agent_store.update("5ff5b2e31fe10beb80134394037b17b0", "loc") is None


def test_update_increments_version(agent_store: SqlAlchemyAgentStore) -> None:
    """Concurrent unconditional updates each increment the stored version."""
    agent = agent_store.create(
        agent_id="9dafdd1d4311d9f16337323a6d653308",
        name="versioned",
        bundle_location="ag_test_ver/h1",
    )
    ready = Barrier(2)

    def write(location: str) -> Agent | None:
        ready.wait(timeout=10)
        return agent_store.update(agent.id, location)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ["ag_test_ver/h2", "ag_test_ver/h3"]))
    assert all(result is not None for result in results)
    assert sorted(result.version for result in results if result is not None) == [2, 3]
    assert agent_store.get(agent.id) == next(
        result for result in results if result is not None and result.version == 3
    )


def test_update_stamps_created_by_when_null(agent_store: SqlAlchemyAgentStore) -> None:
    """update() claims an unowned (legacy) user agent on first authorized write."""
    agent = agent_store.create_user_agent(
        "c0000000000000000000000000000001", "claimable", "ag_claim/h1", owner=None
    )
    assert agent.created_by is None

    updated = agent_store.update(agent.id, "ag_claim/h2", "alice@example.com")
    assert updated is not None
    assert updated.created_by == "alice@example.com"


def test_update_never_gives_a_server_agent_an_owner(agent_store: SqlAlchemyAgentStore) -> None:
    """The server listing requires created_by IS NULL, so an owner would hide it."""
    agent = agent_store.create(
        agent_id="c0000000000000000000000000000003", name="shared", bundle_location="ag_s/h1"
    )

    updated = agent_store.update(agent.id, "ag_s/h2", "alice@example.com")

    assert updated is not None and updated.created_by is None
    assert [a.id for a in agent_store.list().data] == [agent.id]
    assert (
        agent_store.update_configuration(
            updated, updated.bundle_location, description=None, created_by="alice@example.com"
        )
        == updated
    )
    edited = agent_store.update_configuration(
        updated, "ag_s/h3", description=None, created_by="alice@example.com"
    )
    assert edited is not None and edited.created_by is None


def test_update_does_not_overwrite_existing_created_by(
    agent_store: SqlAlchemyAgentStore,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Claim-on-write only fills an empty owner; it never reassigns one."""
    created = conversation_store.create_session_with_agent(
        agent_id="c0000000000000000000000000000002",
        agent_name="owned",
        agent_bundle_location="ag_owned/h1",
        agent_description=None,
        created_by="owner@example.com",
    )
    assert created.agent.created_by == "owner@example.com"

    # A later write carrying a different identity must not steal ownership.
    updated = agent_store.update(created.agent.id, "ag_owned/h2", "attacker@example.com")
    assert updated is not None
    assert updated.created_by == "owner@example.com"


def test_update_created_by_none_leaves_owner_untouched(
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A template-refresh style update (created_by=None) never stamps an owner."""
    agent = agent_store.create(
        agent_id="c0000000000000000000000000000003",
        name="template-ish",
        bundle_location="ag_tmpl/h1",
    )
    updated = agent_store.update(agent.id, "ag_tmpl/h2")
    assert updated is not None
    assert updated.created_by is None


def test_create_session_with_agent_records_created_by(
    agent_store: SqlAlchemyAgentStore,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A session-scoped agent persists the creating user for owner checks."""
    created = conversation_store.create_session_with_agent(
        agent_id="c0000000000000000000000000000004",
        agent_name="scoped",
        agent_bundle_location="ag_scoped/h1",
        agent_description=None,
        created_by="alice@example.com",
    )
    assert created.agent.created_by == "alice@example.com"
    fetched = agent_store.get(created.agent.id)
    assert fetched is not None
    assert fetched.created_by == "alice@example.com"


def test_create_agent_has_version_1(agent_store: SqlAlchemyAgentStore) -> None:
    """Newly created agents start at version 1."""
    agent = agent_store.create(
        agent_id="3b1917f10e098e91d3e2fe6bd30104ef",
        name="fresh",
        bundle_location="ag_test_v1/hash",
    )
    assert agent.version == 1
    assert agent.updated_at is None


# ── get_names tests ───────────────────────────────────────────────


def test_get_names_returns_id_to_name_mapping(agent_store: SqlAlchemyAgentStore) -> None:
    """get_names batch-fetches agent names by ID."""
    agent_store.create(
        agent_id="3f1269c64e8e0dae1e03bd1472ff4d84",
        name="alpha",
        bundle_location="ag_names_a/hash",
    )
    agent_store.create(
        agent_id="1dd1e3e87699fdd5c6d60680291dbaef", name="beta", bundle_location="ag_names_b/hash"
    )
    result = agent_store.get_names(
        ["3f1269c64e8e0dae1e03bd1472ff4d84", "1dd1e3e87699fdd5c6d60680291dbaef"]
    )
    assert result == {
        "3f1269c64e8e0dae1e03bd1472ff4d84": "alpha",
        "1dd1e3e87699fdd5c6d60680291dbaef": "beta",
    }


def test_get_names_omits_missing_ids(agent_store: SqlAlchemyAgentStore) -> None:
    """get_names silently omits IDs not found in the store."""
    agent_store.create(
        agent_id="e78cb9ee170f482daddce8809f06daec",
        name="gamma",
        bundle_location="ag_names_c/hash",
    )
    result = agent_store.get_names(
        ["e78cb9ee170f482daddce8809f06daec", "5ff5b2e31fe10beb80134394037b17b0"]
    )
    assert result == {"e78cb9ee170f482daddce8809f06daec": "gamma"}


def test_get_names_empty_input(agent_store: SqlAlchemyAgentStore) -> None:
    """get_names with empty list returns empty dict without hitting DB."""
    assert agent_store.get_names([]) == {}


# ── list edge cases ───────────────────────────────────────────────


def test_list_empty(agent_store: SqlAlchemyAgentStore) -> None:
    """list on an empty store returns empty PagedList."""
    page = agent_store.list()
    assert page.data == []
    assert page.first_id is None
    assert page.last_id is None
    assert page.has_more is False


def test_delete_nonexistent_returns_false(agent_store: SqlAlchemyAgentStore) -> None:
    """delete returns False for an ID that was never created."""
    result = agent_store.delete("5996d55aa263c10a717e2ee631f46409")
    assert result is False


# ── Session-scoped agent → spawn-tree root resolution ──────────────
#
# Regression for OMNI-1611. Named ``sys_session_send`` children are created
# bound to the *same* agent_id as their mint, so several conversation rows share
# it. ``get()`` resolves ``agent.session_id`` to the agent's spawn-tree ROOT,
# which backs the owning-session auth check in ``validate_session_agent``
# (``check_session_access`` grants on the root's ACL). Every row sharing the
# agent_id carries the same ``root_conversation_id``, so the lookup is a single
# bounded query and returns the same root regardless of which row it reads — no
# "wrong row" to return, and never ``None`` for a session-scoped agent.


def _add_named_child(
    conversation_store: SqlAlchemyConversationStore,
    *,
    agent_id: str,
    parent_conversation_id: str,
    sub_agent_name: str,
) -> str:
    """Create a named sub-agent child bound to the parent's agent_id.

    Mirrors the production named-``sys_session_send`` create, which passes
    ``agent_id=<parent agent>`` and a non-null ``sub_agent_name``.

    :returns: The new child conversation id.
    """
    child = conversation_store.create_conversation(
        kind="sub_agent",
        title=f"{sub_agent_name}:child",
        parent_conversation_id=parent_conversation_id,
        agent_id=agent_id,
        sub_agent_name=sub_agent_name,
    )
    return child.id


def test_session_scoped_agent_resolves_to_root_top_level(
    agent_store: SqlAlchemyAgentStore,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A top-level-minted agent resolves to its own conversation, not a child.

    Guards the original unordered ``LIMIT 1`` bug: after named children share
    the agent_id, the reverse lookup must still return the owning session. For a
    top-level mint the spawn-tree root IS the mint conversation.
    """
    created = conversation_store.create_session_with_agent(
        agent_id="a0000000000000000000000000000001",
        agent_name="orchestrator-top",
        agent_bundle_location="ag_orchestrator_top/bundle",
        agent_description=None,
        title="orchestrator",
    )
    mint_id = created.conversation.id
    _add_named_child(
        conversation_store,
        agent_id=created.agent.id,
        parent_conversation_id=mint_id,
        sub_agent_name="worker_a",
    )
    _add_named_child(
        conversation_store,
        agent_id=created.agent.id,
        parent_conversation_id=mint_id,
        sub_agent_name="worker_b",
    )

    fetched = agent_store.get(created.agent.id)
    assert fetched is not None
    assert fetched.session_id == mint_id  # top-level mint == its own root
    # update() shares the same reverse lookup; it must resolve identically.
    updated = agent_store.update(created.agent.id, "ag_orchestrator_top/bundle2")
    assert updated is not None
    assert updated.session_id == mint_id


def test_session_scoped_agent_resolves_to_root_child_minted(
    agent_store: SqlAlchemyAgentStore,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A child-minted agent resolves to its spawn-tree root, never ``None``.

    This is the case the reverted ``parent_conversation_id IS NULL`` filter got
    wrong: a bundle uploaded as a child has a mint whose own
    ``parent_conversation_id`` is non-null, so that filter matched nothing and
    returned ``None`` — which would skip the owning-session auth check. Resolving
    the shared spawn-tree root returns a real, always-visible ancestor instead.
    """
    parent = conversation_store.create_conversation(
        kind="default",
        title="uploader-parent",
    )
    created = conversation_store.create_session_with_agent(
        agent_id="a0000000000000000000000000000002",
        agent_name="orchestrator-child",
        agent_bundle_location="ag_orchestrator_child/bundle",
        agent_description=None,
        title="child-minted orchestrator",
        parent_conversation_id=parent.id,
    )
    mint_id = created.conversation.id
    # The mint itself is a child (non-null parent), so parent-nullness could not
    # find it; its spawn-tree root is the uploader parent (top-level == own root).
    mint_conv = conversation_store.get_conversation(mint_id)
    assert mint_conv is not None
    assert mint_conv.parent_conversation_id == parent.id
    assert mint_conv.root_conversation_id == parent.id

    _add_named_child(
        conversation_store,
        agent_id=created.agent.id,
        parent_conversation_id=mint_id,
        sub_agent_name="worker_a",
    )
    _add_named_child(
        conversation_store,
        agent_id=created.agent.id,
        parent_conversation_id=mint_id,
        sub_agent_name="worker_b",
    )

    fetched = agent_store.get(created.agent.id)
    assert fetched is not None
    assert fetched.session_id is not None  # the #4501 regression: must not be None
    assert fetched.session_id == parent.id  # the shared spawn-tree root


def test_session_scoped_agent_without_children_resolves_to_root(
    agent_store: SqlAlchemyAgentStore,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """The common case — no named children — resolves to the mint (its own root)."""
    created = conversation_store.create_session_with_agent(
        agent_id="a0000000000000000000000000000003",
        agent_name="solo-agent",
        agent_bundle_location="ag_solo/bundle",
        agent_description=None,
        title="solo",
    )
    fetched = agent_store.get(created.agent.id)
    assert fetched is not None
    assert fetched.session_id == created.conversation.id


def test_session_scoped_agent_resolves_to_root_split_db(tmp_path: Path) -> None:
    """Split-DB: the lookup resolves the root when conversations live in the AP DB.

    ``conversations`` (agent_id + root_conversation_id) is on the AP DB while the
    agent row is on the Omnigent DB; the reverse lookup must target the AP engine.
    """
    omnigent_uri = f"sqlite:///{tmp_path}/omnigent.db"
    conv_uri = f"sqlite:///{tmp_path}/conversations.db"
    conversation_store = SqlAlchemyConversationStore(omnigent_uri, conv_uri)

    created = conversation_store.create_session_with_agent(
        agent_id="a0000000000000000000000000000004",
        agent_name="orchestrator-split",
        agent_bundle_location="ag_orchestrator_split/bundle",
        agent_description=None,
        title="split orchestrator",
    )
    mint_id = created.conversation.id
    _add_named_child(
        conversation_store,
        agent_id=created.agent.id,
        parent_conversation_id=mint_id,
        sub_agent_name="worker_a",
    )
    _add_named_child(
        conversation_store,
        agent_id=created.agent.id,
        parent_conversation_id=mint_id,
        sub_agent_name="worker_b",
    )

    agent_store = SqlAlchemyAgentStore(omnigent_uri, conv_uri)
    fetched = agent_store.get(created.agent.id)
    assert fetched is not None
    assert fetched.session_id == mint_id


# ── User agents ─────────────────────────────────────────────────

_OWNER = "alice@example.com"
_SHA = "0" * 64


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each new row its own created_at so "newest first" is deterministic."""
    ticks = iter(range(1_000, 100_000))
    monkeypatch.setattr(
        "omnigent.stores.agent_store.sqlalchemy_store.now_epoch", lambda: next(ticks)
    )


def _user_agent(
    store: SqlAlchemyAgentStore,
    name: str,
    *,
    owner: str | None = _OWNER,
    copy_of: str | None = None,
    location_prefix: str | None = None,
) -> Agent:
    """Insert a user agent; ``copy_of`` makes it a fork/switch copy sharing that blob."""
    agent_id = uuid.uuid4().hex
    prefix = copy_of or location_prefix or agent_id
    return store.create_user_agent(agent_id, name, f"{prefix}/{_SHA}", owner=owner)


def _names(page: PagedList[Agent]) -> list[str]:
    return [agent.name for agent in page.data]


def test_create_user_agent_is_owned_and_not_a_server_agent(
    agent_store: SqlAlchemyAgentStore,
) -> None:
    agent = _user_agent(agent_store, "orion")

    fetched = agent_store.get(agent.id)
    assert fetched is not None
    assert (fetched.created_by, fetched.session_id) == (_OWNER, None)
    # Unused installs are tenant input: no ${VAR} expansion against the server env.
    assert not fetched.operator_authored
    # Server-agent reads never return user agents.
    assert agent_store.get_by_name("orion") is None
    assert agent_store.list().data == []
    with pytest.raises(IntegrityError):
        agent_store.create_user_agent(agent.id, "orion", agent.bundle_location, owner=_OWNER)


def test_list_user_agents_is_newest_first_and_owner_only(
    agent_store: SqlAlchemyAgentStore, clock: None
) -> None:
    first = _user_agent(agent_store, "first")
    _user_agent(agent_store, "second")
    _user_agent(agent_store, "bobs", owner="bob@example.com")
    agent_store.create(uuid.uuid4().hex, "server-agent", "x/y")

    page = agent_store.list_user_agents(_OWNER)

    assert _names(page) == ["second", "first"]
    assert (page.has_more, page.last_id) == (False, first.id)
    assert _names(agent_store.list_user_agents("bob@example.com")) == ["bobs"]


def test_list_user_agents_skips_copies_and_keeps_legacy_originals(
    agent_store: SqlAlchemyAgentStore, clock: None
) -> None:
    orion = _user_agent(agent_store, "orion")
    # A fork/switch copy stores the source's bundle_location verbatim.
    _user_agent(agent_store, "orion (fork 1a2b)", copy_of=orion.id)
    legacy = agent_store.create_user_agent(
        "c4ac1f3bb01e4fd6a6e4b50b8b1f2f2a",
        "atlas",
        f"ag_c4ac1f3bb01e4fd6a6e4b50b8b1f2f2a/{_SHA}",
        owner=_OWNER,
    )

    assert {a.id for a in agent_store.list_user_agents(_OWNER).data} == {orion.id, legacy.id}


def test_list_user_agents_lists_every_original_by_id_even_when_names_repeat(
    agent_store: SqlAlchemyAgentStore, clock: None
) -> None:
    """Nothing is hidden by name, so every agent stays manageable by its id."""
    agent_store.create(uuid.uuid4().hex, "polly", "x/y")
    uploaded = _user_agent(agent_store, "orion")
    installed = _user_agent(agent_store, "orion")
    edited_fork = _user_agent(agent_store, "orion (fork 1a2b)")
    polly = _user_agent(agent_store, "polly")

    assert [a.id for a in agent_store.list_user_agents(_OWNER).data] == [
        polly.id,
        edited_fork.id,
        installed.id,
        uploaded.id,
    ]


def test_list_user_agents_reads_a_bounded_window(
    agent_store: SqlAlchemyAgentStore, clock: None
) -> None:
    orion = _user_agent(agent_store, "orion")
    copies = [
        _user_agent(agent_store, f"orion (fork {i})", copy_of=orion.id)
        for i in range(_USER_AGENT_READ_CAP)
    ]

    # The 50 newest rows are all copies: nothing to show, but the cursor moves.
    page = agent_store.list_user_agents(_OWNER)
    assert (page.data, page.has_more, page.last_id) == ([], True, copies[0].id)

    rest = agent_store.list_user_agents(_OWNER, after=page.last_id)
    assert ([a.id for a in rest.data], rest.has_more) == ([orion.id], False)


def test_list_user_agents_pages_by_limit(agent_store: SqlAlchemyAgentStore, clock: None) -> None:
    for name in ("a", "b", "c"):
        _user_agent(agent_store, name)

    page = agent_store.list_user_agents(_OWNER, limit=2)
    assert (_names(page), page.has_more) == (["c", "b"], True)
    rest = agent_store.list_user_agents(_OWNER, limit=2, after=page.last_id)
    assert (_names(rest), rest.has_more) == (["a"], False)


def test_list_user_agents_rejects_a_vanished_or_foreign_cursor(
    agent_store: SqlAlchemyAgentStore,
) -> None:
    bobs = _user_agent(agent_store, "bobs", owner="bob@example.com")
    with pytest.raises(StaleCursorError):
        agent_store.list_user_agents(_OWNER, after=uuid.uuid4().hex)
    with pytest.raises(StaleCursorError):
        agent_store.list_user_agents(_OWNER, after=bobs.id)


def test_list_user_agents_without_auth_lists_unowned_rows(
    agent_store: SqlAlchemyAgentStore,
) -> None:
    _user_agent(agent_store, "local-agent", owner=None)
    assert _names(agent_store.list_user_agents(None)) == ["local-agent"]
    assert agent_store.list_user_agents(_OWNER).data == []


def test_agent_store_defaults_report_user_agents_unsupported(
    agent_store: SqlAlchemyAgentStore,
) -> None:
    """A store that doesn't override the user-agent methods keeps working."""
    assert agent_store.supports_user_agents is True
    assert AgentStore.supports_user_agents.fget(agent_store) is False  # type: ignore[attr-defined]
    assert AgentStore.list_user_agents(agent_store, _OWNER).data == []
    with pytest.raises(NotImplementedError):
        AgentStore.create_user_agent(agent_store, "x", "n", "x/y", owner=_OWNER)
    assert agent_store.supports_config_edit is True
    assert AgentStore.supports_config_edit.fget(agent_store) is False  # type: ignore[attr-defined]
    agent = _user_agent(agent_store, "editable")
    with pytest.raises(NotImplementedError):
        AgentStore.update_configuration(agent_store, agent, "x/y", description=None)


@pytest.mark.parametrize("owner", [_OWNER, None])
def test_update_configuration_description_and_noop(
    agent_store: SqlAlchemyAgentStore, clock: None, owner: str | None
) -> None:
    agent = _user_agent(agent_store, "editable", owner=owner)
    assert (
        agent_store.update_configuration(agent, agent.bundle_location, description=None) == agent
    )
    updated = agent_store.update_configuration(agent, "new/bundle", description="New text")
    assert updated is not None
    assert updated == replace(
        agent,
        bundle_location="new/bundle",
        description="New text",
        version=2,
        updated_at=updated.updated_at,
    )
    assert updated.updated_at is not None
    assert agent_store.get(agent.id) == updated
    assert (
        agent_store.update_configuration(updated, "new/bundle", description="New text") == updated
    )
    cleared = agent_store.update_configuration(updated, "new/bundle", description=None)
    assert cleared is not None
    assert cleared.description is None and cleared.version == 3
    assert cleared.updated_at is not None
    assert cleared.updated_at > updated.updated_at
    assert agent_store.get(agent.id) == cleared


def test_update_configuration_concurrent_writers_and_deletion(
    agent_store: SqlAlchemyAgentStore, clock: None
) -> None:
    agent = _user_agent(agent_store, "editable")
    ready = Barrier(2)

    def write(location: str) -> Agent | None:
        ready.wait(timeout=10)
        return agent_store.update_configuration(agent, location, description=location)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ["first/bundle", "second/bundle"]))
    assert results.count(None) == 1
    winner = next(result for result in results if result is not None)
    assert winner.version == 2 and winner.description == winner.bundle_location
    assert agent_store.get(agent.id) == winner
    # A stale no-op must fail too, including after an unconditional reinstall.
    assert agent_store.update_configuration(agent, agent.bundle_location, description=None) is None
    reinstalled = agent_store.update(agent.id, "reinstalled/bundle")
    assert reinstalled is not None and reinstalled.version == 3
    assert agent_store.update_configuration(winner, "stale/bundle", description="stale") is None
    assert agent_store.get(agent.id) == reinstalled
    assert agent_store.delete(agent.id)
    for location in (reinstalled.bundle_location, "deleted/bundle"):
        assert (
            agent_store.update_configuration(
                reinstalled, location, description=reinstalled.description
            )
            is None
        )
    assert agent_store.get(agent.id) is None

    recreated = agent_store.create_user_agent(
        agent.id, agent.name, agent.bundle_location, owner=agent.created_by
    )
    assert recreated.created_at > agent.created_at
    assert recreated == replace(agent, created_at=recreated.created_at)
    for location in (agent.bundle_location, "stale/bundle"):
        assert agent_store.update_configuration(agent, location, description=None) is None
    assert agent_store.get(agent.id) == recreated
    assert (
        agent_store.update_configuration(recreated, recreated.bundle_location, description=None)
        == recreated
    )


@pytest.mark.parametrize("change_bundle", [False, True])
def test_update_configuration_claims_only_the_observed_unowned_user_agent(
    agent_store: SqlAlchemyAgentStore, change_bundle: bool
) -> None:
    agent = _user_agent(agent_store, "legacy", owner=None)
    location = "new/bundle" if change_bundle else agent.bundle_location
    claimed = agent_store.update_configuration(
        agent, location, description=None, created_by=_OWNER
    )
    assert claimed is not None and claimed.created_by == _OWNER and claimed.version == 2
    assert (
        agent_store.update_configuration(
            agent, location, description=None, created_by="bob@example.com"
        )
        is None
    )
    assert (
        agent_store.update_configuration(
            claimed, location, description=None, created_by="bob@example.com"
        )
        == claimed
    )
    edited = agent_store.update_configuration(
        claimed, location, description="Edited", created_by="bob@example.com"
    )
    assert edited is not None and edited.created_by == _OWNER and edited.version == 3
    assert agent_store.get(agent.id) == edited


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "f" * 32),
        ("kind", "server"),
        ("created_by", None),
        ("version", 99),
        ("bundle_location", "stale/bundle"),
    ],
)
@pytest.mark.parametrize("noop", [False, True])
def test_update_configuration_compares_observed_identity_and_revision(
    agent_store: SqlAlchemyAgentStore, field: str, value: object, noop: bool
) -> None:
    agent = _user_agent(agent_store, "editable")
    expected = replace(agent, **{field: value})
    location = expected.bundle_location if noop else "new/bundle"
    assert agent_store.update_configuration(expected, location, description=None) is None
    assert agent_store.get(agent.id) == agent


def test_agent_updates_are_workspace_scoped(agent_store: SqlAlchemyAgentStore) -> None:
    agent = _user_agent(agent_store, "editable")
    with workspace_scope(42):
        assert agent_store.update_configuration(agent, "new/bundle", description=None) is None
        assert agent_store.update(agent.id, "new/bundle") is None
        other = agent_store.create_user_agent(
            agent.id, agent.name, agent.bundle_location, owner=agent.created_by
        )
    updated = agent_store.update_configuration(agent, "new/bundle", description="New text")
    assert updated is not None and updated.version == 2
    updated = agent_store.update(agent.id, "reinstalled/bundle")
    assert updated is not None and updated.version == 3
    with workspace_scope(42):
        assert agent_store.get(agent.id) == other


def _in_project(
    store: SqlAlchemyAgentStore, name: str, project_id: str, owner: str = _OWNER
) -> Agent:
    """Insert one of *owner*'s agents in *project_id*, with its own bundle."""
    agent_id = uuid.uuid4().hex
    return store.create_project_agent(
        agent_id, name, f"{agent_id}/{_SHA}", owner=owner, project_id=project_id
    )


def _project(db_uri: str, owner: str | None = _OWNER) -> str:
    """A real project row, as the store's locked insert check requires."""
    return SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, uuid.uuid4().hex, owner).id


def _share_left_behind(db_uri: str, project_id: str) -> None:
    """More shares than share cleanup's one batch, so a deletion that reaches
    its final transaction has to come back and try again."""
    from omnigent.db.db_models import SqlProjectShare
    from omnigent.db.utils import get_or_create_engine

    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.insert(SqlProjectShare).values(
                [
                    {
                        "project_id": project_id,
                        "user_id": f"crowd-{i}",
                        "level": 1,
                        "created_at": 1,
                    }
                    for i in range(201)
                ]
            )
        )


def _clear_shares(db_uri: str, project_id: str) -> None:
    """Take the shares away, so the retrying deletion can finish."""
    from omnigent.db.db_models import SqlProjectShare
    from omnigent.db.utils import get_or_create_engine

    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.delete(SqlProjectShare).where(SqlProjectShare.project_id == project_id)
        )


def _turn_on_factory(db_uri: str, project_id: str, *, owner: str | None = _OWNER) -> None:
    """Enable Factory on the project, as its owner's first enable does."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore

    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=owner, changes={"enabled": True}
    )


def test_without_factory_a_personal_listing_reads_unchanged(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """Without Factory no project agent can exist, so its listing never names the
    project column and reads every original the owner owns, as it always did."""
    project, other_project = _project(db_uri), _project(db_uri)
    personal = _user_agent(agent_store, "personal")
    first, second = (
        _in_project(agent_store, "first", project),
        _in_project(agent_store, "second", project),
    )
    _in_project(agent_store, "elsewhere", other_project)
    _in_project(agent_store, "bobs", project, owner="bob@example.com")
    _in_project(agent_store, "role-agent", project)
    assert (first.project_id, personal.project_id) == (project, None)

    page = agent_store.list_project_agents(_OWNER, project, limit=1)
    assert _names(page) == ["role-agent"] and page.has_more
    rest = agent_store.list_project_agents(_OWNER, project, limit=1, after=page.last_id)
    assert _names(rest) == ["second"] and rest.has_more
    tail = agent_store.list_project_agents(_OWNER, project, limit=1, after=rest.last_id)
    assert _names(tail) == ["first"] and not tail.has_more
    # No Factory gate, so no filter: every original the owner owns lists,
    # wherever it lives, as before Factory existed.
    assert _names(agent_store.list_user_agents(_OWNER)) == [
        "role-agent",
        "elsewhere",
        "second",
        "first",
        "personal",
    ]
    # Promotion still makes a project agent personal, wherever it lists today.
    promoted = agent_store.promote_project_agent(second.id, owner=_OWNER, project_id=project)
    assert promoted is not None and promoted.project_id is None
    assert _names(agent_store.list_project_agents(_OWNER, project)) == ["role-agent", "first"]


def test_with_factory_a_personal_listing_keeps_project_agents_out_by_scope(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """With Factory available, a project agent — a role's own, or one the owner
    forked in — stays out of the personal listing until promoted, whatever its
    description says, and no edit moves it between lists."""
    agent_store.set_factory_available(lambda owner: True)  # as the server registers it
    project, other_project = _project(db_uri), _project(db_uri)
    personal = _user_agent(agent_store, "personal")
    _in_project(agent_store, "first", project)
    second = _in_project(agent_store, "second", project)
    _in_project(agent_store, "elsewhere", other_project)
    role_agent = _in_project(agent_store, "role-agent", project)
    assert agent_store.get_many([role_agent.id])[role_agent.id].project_id is None
    scoped = agent_store.get_many([role_agent.id, personal.id], include_project=True)
    assert scoped[role_agent.id].project_id == project
    assert scoped[personal.id].project_id is None

    # The project listing pages as before; the personal one holds only the
    # owner's own agents.
    page = agent_store.list_project_agents(_OWNER, project, limit=1)
    assert _names(page) == ["role-agent"] and page.has_more
    rest = agent_store.list_project_agents(_OWNER, project, limit=1, after=page.last_id)
    assert _names(rest) == ["second"] and rest.has_more
    tail = agent_store.list_project_agents(_OWNER, project, limit=1, after=rest.last_id)
    assert _names(tail) == ["first"] and not tail.has_more
    assert _names(agent_store.list_user_agents(_OWNER)) == ["personal"]
    assert _names(agent_store.list_project_agents(_OWNER, other_project)) == ["elsewhere"]

    # Editing a role agent's description, as the agents route does, changes
    # nothing about its scope: it stays out of the personal listing.
    edited = agent_store.update_configuration(
        role_agent, role_agent.bundle_location, description="the owner's own text"
    )
    assert edited is not None and edited.description == "the owner's own text"
    assert _names(agent_store.list_user_agents(_OWNER)) == ["personal"]

    # Only the owner promotes, only from the agent's own project, and
    # promotion returns the agent to the personal listing.
    assert (
        agent_store.promote_project_agent(second.id, owner=_OWNER, project_id=other_project)
        is None
    )
    assert (
        agent_store.promote_project_agent(second.id, owner="bob@example.com", project_id=project)
        is None
    )
    assert agent_store.promote_project_agent(personal.id, owner=_OWNER, project_id=project) is None
    promoted = agent_store.promote_project_agent(second.id, owner=_OWNER, project_id=project)
    assert promoted is not None and promoted.project_id is None
    assert _names(agent_store.list_user_agents(_OWNER)) == ["second", "personal"]
    assert _names(agent_store.list_project_agents(_OWNER, project)) == ["role-agent", "first"]


def test_a_flood_of_project_agents_spends_no_personal_page(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """Project agents excluded in SQL can't exhaust the personal listing's pages:
    a picker that reads five pages of fifty still reaches an ordinary agent."""
    agent_store.set_factory_available(lambda owner: True)  # as the server registers it
    project = _project(db_uri)
    ordinary = _user_agent(agent_store, "ordinary")
    # Newer than the ordinary agent: enough project agents to fill every page a
    # client reads — retained role agents accumulate as roles come and go.
    for i in range(300):
        _in_project(agent_store, f"role {i}", project)

    page = agent_store.list_user_agents(_OWNER, limit=50)
    assert [agent.id for agent in page.data] == [ordinary.id] and not page.has_more
    assert _names(agent_store.list_project_agents(_OWNER, project, limit=2)) == [
        "role 299",
        "role 298",
    ]


def test_a_deletion_that_fails_leaves_its_agents_project_scoped(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """A deletion that cannot finish leaves a live project's agents exactly
    where they were — project-scoped, out of the owner's personal list — and
    spends no statement on agents at all."""
    agent_store.set_factory_available(lambda owner: True)  # as the server registers it
    projects = SqlAlchemyProjectStore(db_uri)
    project = _project(db_uri)
    _turn_on_factory(db_uri, project)
    kept = _in_project(agent_store, "role-agent", project)
    _share_left_behind(db_uri, project)  # share cleanup cannot finish: the delete retries

    with recorded_statements(db_uri) as captured:
        with pytest.raises(OmnigentError, match="share cleanup is incomplete"):
            projects.delete(project, user_id=_OWNER)

    # No agent statement at all: detachment never ran while the project lived.
    assert not [statement for statement in captured if "agents" in statement.lower()]
    # And the agents are exactly where they were.
    scoped = agent_store.get_for_factory(kept.id)
    assert scoped is not None and scoped.project_id == project
    personal = {agent.id for agent in agent_store.list_user_agents(_OWNER).data}
    assert kept.id not in personal

    # The deletion that does finish returns them afterwards, bounded: the
    # post-commit detach runs one batch per call, never inside the deletion.
    _clear_shares(db_uri, project)
    assert projects.delete(project, user_id=_OWNER) is True
    assert agent_store.detach_project_agents(project, owner=_OWNER, max_batches=1) is True
    returned = agent_store.get_for_factory(kept.id)
    assert returned is not None and returned.project_id is None
    assert kept.id in {agent.id for agent in agent_store.list_user_agents(_OWNER).data}


def test_a_committed_deletion_returns_many_agents_in_bounded_batches(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """A committed deletion's agents come back to their owner one bounded
    batch at a time — the post-commit detach one batch per call, then the
    listing's recovery walking in whatever a bounded run leaves — touching no
    other column and deleting no row. An owner-less project on a single-user
    local server names the reserved local owner, not nobody."""
    agent_store.set_factory_available(lambda owner: True)  # as the server registers it
    project = _project(db_uri)
    _turn_on_factory(db_uri, project)
    ordinary = _user_agent(agent_store, "ordinary")
    # More project agents than one detachment batch.
    project_agents = [_in_project(agent_store, f"role {i}", project) for i in range(250)]

    # The deletion commits; the post-commit detach runs its one bounded batch.
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=_OWNER) is True
    assert agent_store.detach_project_agents(project, owner=_OWNER, max_batches=1) is False

    # The batch committed, and the listing's recovery walks the rest in: the
    # owner finds every one, across the listing's pages, within a bounded
    # number of them.
    _RECOVERY_CURSORS.clear()
    listed: set[str] = set()
    for _ in range(3):
        after: str | None = None
        while True:
            page = agent_store.list_user_agents(_OWNER, limit=50, after=after)
            listed |= {agent.id for agent in page.data}
            if not page.has_more:
                break
            after = page.last_id
        if {agent.id for agent in project_agents} <= listed:
            break
    assert listed == {ordinary.id} | {agent.id for agent in project_agents}
    for agent in project_agents[:3]:
        fetched = agent_store.get_for_factory(agent.id)
        assert fetched is not None and fetched.project_id is None
    assert agent_store.list_project_agents(_OWNER, project).data == []

    # A project without an owner, on a single-user local server: the detach
    # names the reserved local owner creation does, where a raw owner-less
    # lookup would match none of them.
    unowned = _project(db_uri, owner=None)
    _turn_on_factory(db_uri, unowned, owner=None)
    local_agent = _in_project(agent_store, "local role", unowned, owner=RESERVED_USER_LOCAL)
    assert SqlAlchemyProjectStore(db_uri).delete(unowned, user_id=None) is True
    assert (
        agent_store.detach_project_agents(unowned, owner=RESERVED_USER_LOCAL, max_batches=1)
        is True
    )
    fetched = agent_store.get_for_factory(local_agent.id)
    assert fetched is not None and fetched.project_id is None
    assert local_agent.id in {
        agent.id for agent in agent_store.list_user_agents(RESERVED_USER_LOCAL).data
    }


def test_a_deletion_runs_no_agent_work_while_the_factory_flag_is_off(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """With Factory off for the owner, a deletion spends no statement on
    agents at all — detachment gates itself on the owner's live flag — and
    the agents stay discoverable once Factory is on again: the listing's
    recovery returns them to their owner."""
    _RECOVERY_CURSORS.clear()
    agent_store.set_factory_available(lambda owner: owner != _OWNER)  # off for this owner
    project = _project(db_uri)
    _turn_on_factory(db_uri, project)
    kept = _in_project(agent_store, "role-agent", project)

    with recorded_statements(db_uri) as captured:
        assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=_OWNER) is True
        # The post-commit detach, as the deletion route runs it: gated, it
        # spends nothing.
        agent_store.detach_project_agents(project, owner=_OWNER, max_batches=1)

    assert not [statement for statement in captured if "agents" in statement.lower()]
    stranded = agent_store.get_for_factory(kept.id)
    assert stranded is not None and stranded.project_id == project

    # The flag-off listing reads the agent as it always did, and Factory on
    # again recovers it from the deleted project through the listing.
    assert kept.id in {agent.id for agent in agent_store.list_user_agents(_OWNER).data}
    agent_store.set_factory_available(lambda owner: True)
    for _ in range(3):
        agent_store.list_user_agents(_OWNER)
        if agent_store.get_for_factory(kept.id).project_id is None:
            break
    assert kept.id in {agent.id for agent in agent_store.list_user_agents(_OWNER).data}


def test_a_listing_returns_agents_orphaned_by_another_replica(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """A deletion this store's detachment never reached — an older replica's —
    leaves agents scoped to a project that is gone; a personal listing returns
    them to their owner instead of hiding them with nothing left to recover
    them through. The return walks the owner's project-scoped rows in index
    order, a bounded window at a time, so an orphan behind a full window of
    live-project agents is still reached, within a bounded number of
    listings."""
    _RECOVERY_CURSORS.clear()
    agent_store.set_factory_available(lambda owner: True)  # as the server registers it
    # Live projects with more agents than one recovery window, spread so the
    # orphan never lands in the first one: the walk must make progress.
    for i in range(5):
        for j in range(12):
            _in_project(agent_store, f"role {i}-{j}", _project(db_uri))
    orphan_project = _project(db_uri)
    orphaned = _in_project(agent_store, "orphan", orphan_project)
    # The base deletion path, from before detachment existed: a store whose
    # detach was never registered deletes the project with the agent still
    # pointing at it.
    assert SqlAlchemyProjectStore(db_uri).delete(orphan_project, user_id=_OWNER) is True
    stranded = agent_store.get_for_factory(orphaned.id)
    assert stranded is not None and stranded.project_id == orphan_project

    # Sixty-one project-scoped entries and a fifty-entry window: the orphan
    # is reached once every entry has been walked, wrap included.
    for _ in range(5):
        agent_store.list_user_agents(_OWNER)
        if agent_store.get_for_factory(orphaned.id).project_id is None:
            break

    returned = agent_store.get_for_factory(orphaned.id)
    assert returned is not None and returned.project_id is None
    assert orphaned.id in {agent.id for agent in agent_store.list_user_agents(_OWNER).data}


def test_recovery_cursors_take_turns_between_threads() -> None:
    """Concurrent listings share the cursor table, so one owner's compound
    step — a read with its touch, a write with its touch — must never
    interleave with another's: a full table's eviction striking between the
    steps would raise straight out of a listing."""
    from omnigent.stores.agent_store import sqlalchemy_store as module

    table = module._RECOVERY_CURSORS
    original = table.move_to_end
    entered = threading.Event()
    release = threading.Event()
    pausing = threading.local()

    def move_to_end(key, last=True):
        if getattr(pausing, "hold", False):
            pausing.hold = False
            entered.set()
            assert release.wait(timeout=5), "nothing released the paused step"
        return original(key, last=last)

    patch = pytest.MonkeyPatch()
    patch.setattr(table, "move_to_end", move_to_end)
    try:
        # The paused step sits inside its compound operation, holding the
        # table's lock; the same operation for another owner must wait its
        # turn, whatever that thread does to the table in the meantime.
        def take_a_turn(step, *args, **kwargs):
            pausing.hold = True
            return step(*args, **kwargs)

        def evict_and_take_a_turn(other_done):
            # A write that evicts: the table is capped at one entry, and this
            # owner's step can only run once the paused one finished.
            with pytest.MonkeyPatch.context() as cap_patch:
                cap_patch.setattr(module, "_RECOVERY_CURSOR_CAP", 1)
                module._remember_recovery_cursor(1, "other", "other-cursor")
            other_done.set()

        for step, paused_args in (
            (module._recovery_cursor, (1, "paused")),
            (module._remember_recovery_cursor, (1, "paused", "paused-cursor")),
        ):
            entered.clear()
            release.clear()
            table.clear()
            module._remember_recovery_cursor(1, "paused", "cursor")

            inside = threading.Thread(target=take_a_turn, args=(step, *paused_args))
            inside.start()
            assert entered.wait(timeout=5), "the paused step never reached its touch"

            other_done = threading.Event()
            other = threading.Thread(target=evict_and_take_a_turn, args=(other_done,))
            other.start()
            assert not other_done.wait(timeout=0.2), "the lock let a step interleave"
            release.set()
            inside.join(timeout=5)
            assert other_done.wait(timeout=5), "the waiting step never ran"
            other.join(timeout=5)

            # The evicted owner reads as unwalked, without an error.
            assert module._recovery_cursor(1, "paused") is None
            assert module._recovery_cursor(1, "other") == "other-cursor"
    finally:
        patch.undo()
        table.clear()


def test_a_personal_listing_runs_no_recovery_for_an_owner_factory_is_off_for(
    agent_store: SqlAlchemyAgentStore, clock: None, db_uri: str
) -> None:
    """A dynamic flag that resolves Factory off for this owner leaves the
    listing exactly as it was: no project filter, and none of the recovery's
    reads or writes."""
    _RECOVERY_CURSORS.clear()
    agent_store.set_factory_available(lambda owner: owner != _OWNER)
    project = _project(db_uri)
    kept = _in_project(agent_store, "role-agent", project)

    with recorded_statements(db_uri) as captured:
        page = agent_store.list_user_agents(_OWNER)

    # The owner sees their project agent, as before Factory: no filter.
    assert kept.id in {agent.id for agent in page.data}
    # And the listing spent no statement on the project column or the
    # projects table — recovery never ran.
    assert not [
        statement
        for statement in captured
        if "project_id" in statement and "agents" in statement.lower()
    ]
    assert not [statement for statement in captured if "FROM projects" in statement]


def test_get_by_name_reads_at_most_two_rows_and_refuses_a_duplicate(
    agent_store: SqlAlchemyAgentStore, db_uri: str
) -> None:
    """The name lookup is bounded in SQL. Two server rows of one name are refused, not picked."""
    agent_store.create(agent_id=uuid.uuid4().hex, name="shared-native", bundle_location="b/one")
    # A legacy row can share a template name that create refuses, so copy the row in SQL.
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO agents (id, created_at, name, bundle_location, version, description,"
                " updated_at, workspace_id, kind, created_by, project_id)"
                " SELECT :new_id, created_at, name, bundle_location, version, description,"
                " updated_at, workspace_id, kind, created_by, project_id FROM agents"
                " WHERE name = :name"
            ),
            {"new_id": uuid.uuid4().bytes, "name": "shared-native"},
        )
    with recorded_statements(db_uri) as statements:
        with pytest.raises(sa.exc.MultipleResultsFound):
            agent_store.get_by_name("shared-native")
    lookups = [statement for statement in statements if "FROM agents" in statement]
    assert lookups and all("LIMIT" in statement.upper() for statement in lookups), lookups
