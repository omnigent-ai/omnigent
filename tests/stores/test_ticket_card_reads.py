"""Batched board-card reads agree with each card's own reads, on every supported database.

A board page reads its cards' newest links, capped link totals and latest asks with one
statement per kind, built once per page size and reused with each call's bound values.
These tests mix page sizes, repeat them, change the project and workspace under a reused
size, and compare every card with the store's single-ticket reads.

These live with the store tests so the MySQL, PostgreSQL and CockroachDB lanes run them.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlProjectTicketSession, workspace_scope
from omnigent.factory.ticket_store import (
    CARD_AGENTS_TOTAL_MAX,
    CARD_SESSIONS_MAX,
    EventActor,
    SqlAlchemyProjectTicketStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

ACTOR = EventActor(user_id="filer@example.com")
# Links per card, cycling: none, fewer than, exactly and more than a card shows.
LINK_COUNTS = (0, 1, CARD_SESSIONS_MAX, CARD_SESSIONS_MAX + 2, 2)
CARDS = 12
# More page sizes than the reused statements' cache keeps (CARD_STATEMENT_CACHE_MAX).
PAGE_SIZES = range(1, 19)


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield


def _project(db_uri: str) -> str:
    project = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project, f"Cards {project[:8]}", ACTOR.user_id)
    return project


def _insert_links(
    store: SqlAlchemyProjectTicketStore, project: str, ticket: str, count: int, *, workspace: int
) -> None:
    """Insert *count* links, two per creation second, so ordering ties on created_at."""
    if not count:
        return
    rows = [
        {
            "workspace_id": workspace,
            "project_id": project,
            "ticket_id": ticket,
            "session_id": uuid.uuid4().hex,
            "involvement": None,
            "created_at": 1_000 + index // 2,
        }
        for index in range(count)
    ]
    with store._engine.begin() as connection:
        connection.execute(sa.insert(SqlProjectTicketSession), rows)


def _seed(store: SqlAlchemyProjectTicketStore, project: str, links: tuple[int, ...]) -> list[str]:
    tickets = []
    for index, count in enumerate(links):
        ticket = store.create_ticket(
            project, title=f"Card {index}", description="", stage_id="open", actor=ACTOR
        ).id
        _insert_links(store, project, ticket, count, workspace=0)
        for ask in range(index % 3):
            store.append_event(project, ticket, kind="ask", payload={"n": ask}, actor=ACTOR)
        store.append_event(project, ticket, kind="comment", payload={"text": "x"}, actor=ACTOR)
        tickets.append(ticket)
    return tickets


def _own_reads(
    store: SqlAlchemyProjectTicketStore, project: str, tickets: list[str]
) -> tuple[dict[str, list[str]], dict[str, int], dict[str, str]]:
    """What each card's single-ticket reads return: newest links, capped total, latest ask."""
    newest: dict[str, list[str]] = {}
    totals: dict[str, int] = {}
    asks: dict[str, str] = {}
    for ticket in tickets:
        page = store.ticket_sessions(project, ticket, limit=CARD_SESSIONS_MAX, newest_first=True)
        newest[ticket] = [link.session_id for link in page.items]
        total, after = 0, None
        while total <= CARD_AGENTS_TOTAL_MAX:
            links = store.ticket_sessions(project, ticket, after=after, limit=100)
            total += len(links.items)
            if links.next_cursor is None:
                break
            after = links.next_cursor
        totals[ticket] = min(total, CARD_AGENTS_TOTAL_MAX + 1)
        latest = store.latest_event(project, ticket, "ask")
        if latest is not None:
            asks[ticket] = latest.id
    return newest, totals, asks


def _assert_batch_matches(
    store: SqlAlchemyProjectTicketStore,
    project: str,
    cards: list[str],
    expected: tuple[dict[str, list[str]], dict[str, int], dict[str, str]],
) -> None:
    newest, totals, asks = expected
    unique = list(dict.fromkeys(cards))
    assert store.card_session_ids(project, cards) == {ticket: newest[ticket] for ticket in unique}
    assert store.card_session_totals(project, cards) == {
        ticket: totals[ticket] for ticket in unique
    }
    found = store.card_asks(project, cards)
    assert {ticket: event.id for ticket, event in found.items()} == {
        ticket: asks[ticket] for ticket in unique if ticket in asks
    }
    assert all(
        event.kind == "ask" and event.ticket_id == ticket for ticket, event in found.items()
    )


def test_card_reads_match_each_cards_own_reads_at_every_page_size(db_uri: str) -> None:
    store = SqlAlchemyProjectTicketStore(db_uri)
    project = _project(db_uri)
    links = tuple(LINK_COUNTS[index % len(LINK_COUNTS)] for index in range(CARDS))
    tickets = _seed(store, project, links)
    expected = _own_reads(store, project, tickets)
    assert {len(ids) for ids in expected[0].values()} == {0, 1, 2, CARD_SESSIONS_MAX}
    assert expected[2], "some cards have asks"
    # Every page size read twice, in both card orders.
    for size in PAGE_SIZES:
        cards = [tickets[index % CARDS] for index in range(size)]
        for _ in range(2):
            _assert_batch_matches(store, project, cards, expected)
            _assert_batch_matches(store, project, cards[::-1], expected)
    assert store.card_session_ids(project, []) == {}
    assert store.card_session_totals(project, []) == {}
    assert store.card_asks(project, []) == {}


def test_card_totals_cap_at_one_past_the_limit(db_uri: str) -> None:
    store = SqlAlchemyProjectTicketStore(db_uri)
    project = _project(db_uri)
    tickets = _seed(store, project, (CARD_AGENTS_TOTAL_MAX + 2, CARD_AGENTS_TOTAL_MAX, 0))
    assert store.card_session_totals(project, tickets) == {
        tickets[0]: CARD_AGENTS_TOTAL_MAX + 1,
        tickets[1]: CARD_AGENTS_TOTAL_MAX,
        tickets[2]: 0,
    }
    _assert_batch_matches(store, project, tickets, _own_reads(store, project, tickets))


def test_reused_page_sizes_read_each_calls_project_and_workspace(db_uri: str) -> None:
    store = SqlAlchemyProjectTicketStore(db_uri)
    first, second = _project(db_uri), _project(db_uri)
    first_tickets = _seed(store, first, (CARD_SESSIONS_MAX + 1, 0, 2))
    second_tickets = _seed(store, second, (1, CARD_SESSIONS_MAX, 0))
    # The same tickets' links in another workspace never reach this one.
    for ticket in first_tickets:
        _insert_links(store, first, ticket, 2, workspace=1)
    for project, tickets in ((first, first_tickets), (second, second_tickets)):
        _assert_batch_matches(store, project, tickets, _own_reads(store, project, tickets))
    # Another project's cards read under this one find nothing, at the same page size.
    assert store.card_session_ids(second, first_tickets) == {
        ticket: [] for ticket in first_tickets
    }
    assert store.card_session_totals(second, first_tickets) == dict.fromkeys(first_tickets, 0)
    assert store.card_asks(second, first_tickets) == {}
    with workspace_scope(1):
        assert store.card_session_totals(first, first_tickets) == dict.fromkeys(first_tickets, 2)
        assert store.card_asks(first, first_tickets) == {}


@pytest.mark.parametrize("cards", [1, 50])
def test_reused_card_statements_bind_every_per_call_value(cards: int) -> None:
    # A value fixed into a reused statement would answer later calls with this call's cards.
    from omnigent.factory import ticket_store

    per_call = {"workspace_id", "project_id"}
    per_call |= {f"{name}_{index}" for name in ("ticket", "card") for index in range(cards)}
    builders = (
        ticket_store._card_session_ids_statement,
        ticket_store._card_session_totals_statement,
        ticket_store._card_asks_statement,
    )
    for builder in builders:
        binds = builder(cards).compile().binds.values()
        assert {bind.key for bind in binds if bind.required} <= per_call
        assert all(bind.value is None for bind in binds if bind.key in per_call)
        # Every other bind is a constant: a per-card limit or the ask event code.
        fixed = {bind.value for bind in binds if bind.key not in per_call}
        assert fixed <= {
            1,
            CARD_SESSIONS_MAX,
            CARD_AGENTS_TOTAL_MAX + 1,
            ticket_store.EVENT_KINDS["ask"],
        }
        assert builder(cards) is builder(cards)


@pytest.mark.parametrize("enabled", [False, True])
def test_card_session_totals_empty_and_oversized_pages_run_no_sql(
    db_uri: str, enabled: bool
) -> None:
    from omnigent.factory.ticket_store import TICKET_PAGE_MAX
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyProjectTicketStore(db_uri)
    project = uuid.uuid4().hex
    oversized = [uuid.uuid4().hex for _ in range(TICKET_PAGE_MAX + 1)]
    flags = {Feature.BOUNDED_STORE_READS_P2} if enabled else set()
    with serving_features(flags), recorded_statements(db_uri) as statements:
        assert store.card_session_totals(project, []) == {}
        with pytest.raises(ValueError, match="Too many ticket cards"):
            store.card_session_totals(project, oversized)
    assert statements == []


@pytest.mark.parametrize(
    "groups", [(1,), (19,), (19, 1), (19, 6), (19, 19, 12), (19, 19, 19, 19, 19, 5)]
)
def test_card_session_totals_live_flag_parity_and_sql_budget(
    db_uri: str, groups: tuple[int, ...]
) -> None:
    from omnigent.db.db_models import current_workspace_id
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyProjectTicketStore(db_uri)
    workspace = current_workspace_id()
    project, other_project = uuid.uuid4().hex, uuid.uuid4().hex
    tickets = [uuid.uuid4().hex for _ in range(sum(groups))]
    boundary_counts = (505, 500, 501, 0, 1, 10)
    expected = {}
    for index, ticket in enumerate(tickets):
        position = index % 19
        count = boundary_counts[position] if position < len(boundary_counts) else index % 3
        _insert_links(store, project, ticket, count, workspace=workspace)
        expected[ticket] = min(count, CARD_AGENTS_TOTAL_MAX + 1)
    assert expected[tickets[0]] == 501
    _insert_links(store, other_project, tickets[-1], 3, workspace=workspace)
    _insert_links(store, project, tickets[-1], 7, workspace=workspace + 1)
    cards = tickets.copy()
    if len(tickets) > 1:
        cards.insert(19, tickets[0])
        cards.append(str(uuid.UUID(tickets[-1])))

    with serving_features(set()) as active:
        for enabled in (False, True, False):
            if enabled:
                active.add(Feature.BOUNDED_STORE_READS_P2)
            else:
                active.clear()
            with recorded_statements(db_uri) as statements:
                assert store.card_session_totals(project, cards) == expected
            queries = [
                " ".join(statement.upper().split())
                for statement in statements
                if statement not in {"PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"}
            ]
            sizes = groups if enabled else (len(tickets),)
            assert [sql.count("UNION ALL") + 1 for sql in queries] == list(sizes)
            for sql, size in zip(queries, sizes, strict=True):
                assert sql.count("LIMIT ") == size
                assert sql.count("ORDER BY PROJECT_TICKET_SESSIONS.SESSION_ID") == size
                if enabled:
                    assert "COUNT(" not in sql
                    unaliased = sql.replace(" AS TICKET_ID", "").replace(" AS SESSION_ID", "")
                    keys = "PROJECT_TICKET_SESSIONS.TICKET_ID, PROJECT_TICKET_SESSIONS.SESSION_ID"
                    assert unaliased.count(f"SELECT {keys} FROM PROJECT_TICKET_SESSIONS") == size
                else:
                    assert sql.count("COUNT(*)") == size
                    assert sql.count("FROM (SELECT ") == size

            empty = dict.fromkeys(tickets, 0)
            assert store.card_session_totals(other_project, cards) == {**empty, tickets[-1]: 3}
            with workspace_scope(workspace + 1):
                assert store.card_session_totals(project, cards) == {**empty, tickets[-1]: 7}


def test_card_session_totals_return_each_group_to_a_warmed_single_connection_pool(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db.utils import create_small_pool_engine, shared_read_scope
    from omnigent.factory import ticket_store
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    try:
        assert isinstance(engine.pool, sa.pool.QueuePool)
        monkeypatch.setattr(ticket_store, "get_or_create_engine", lambda _uri: engine)
        store = SqlAlchemyProjectTicketStore(db_uri)
        project = uuid.uuid4().hex
        tickets = [uuid.uuid4().hex for _ in range(50)]
        for ticket in tickets[::19]:
            _insert_links(store, project, ticket, 1, workspace=0)
        with serving_features(set()) as active, shared_read_scope():
            expected = store.card_session_totals(project, tickets)
            assert engine.pool.checkedout() == 1
            active.add(Feature.BOUNDED_STORE_READS_P2)
            checkouts: list[str] = []
            sa.event.listen(engine, "checkout", lambda *_args: checkouts.append("checkout"))
            assert store.card_session_totals(project, tickets) == expected
            assert len(checkouts) == 3
            assert engine.pool.checkedout() == 0
            assert store.card_session_totals(project, tickets[:1]) == {tickets[0]: 1}
            assert engine.pool.checkedout() == 1
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_card_session_totals_d1_raw_requests_bound_every_wrapped_union(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import json
    import sqlite3

    import httpx
    import respx

    from omnigent.factory import ticket_store
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests.db.test_d1_fts_dialect import _TXN_KEYWORDS, _d1_response

    dialect = pytest.importorskip("sqlalchemy_cloudflare_d1.dialect")
    base_url = "http://d1.test/db"
    monkeypatch.setenv("CF_D1_BASE_URL", base_url)
    backing = sqlite3.connect(":memory:", isolation_level=None)
    sqlite_engine = sa.create_engine("sqlite://", creator=lambda: backing)
    d1_engine = sa.create_engine("cloudflare_d1://acct:token@db")
    reads: list[tuple[str, int]] = []

    def raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql = body["sql"]
        params = body.get("params", [])
        assert len(params) <= 100
        if sql.lstrip().split()[0].upper() in _TXN_KEYWORDS:
            return httpx.Response(200, json=_d1_response([], []))
        if "project_ticket_sessions" in sql:
            reads.append((" ".join(sql.upper().split()), len(params)))
        cursor = backing.execute(
            sql, [base64.b64decode(value) if isinstance(value, str) else value for value in params]
        )
        columns = [column[0] for column in cursor.description or ()]
        rows = [
            [
                base64.b64encode(value).decode() if isinstance(value, bytes) else value
                for value in row
            ]
            for row in cursor
        ]
        return httpx.Response(200, json=_d1_response(columns, rows))

    try:
        assert isinstance(d1_engine.dialect, dialect.CloudflareD1Dialect)
        SqlProjectTicketSession.__table__.create(sqlite_engine)
        engines = {"sqlite": sqlite_engine, "d1": d1_engine}
        monkeypatch.setattr(ticket_store, "get_or_create_engine", engines.__getitem__)
        legacy = SqlAlchemyProjectTicketStore("sqlite")
        project = uuid.uuid4().hex
        tickets = [uuid.uuid4().hex for _ in range(25)]
        for index, ticket in enumerate(tickets):
            _insert_links(legacy, project, ticket, (0, 1, 10, 505)[index % 4], workspace=0)
        with serving_features(set()) as active, respx.mock() as router:
            expected = legacy.card_session_totals(project, tickets)
            router.post(f"{base_url}/raw").mock(side_effect=raw)
            active.add(Feature.BOUNDED_STORE_READS_P2)
            store = SqlAlchemyProjectTicketStore("d1")
            assert store.card_session_totals(project, tickets) == expected
        assert [binds for _, binds in reads] == [76, 24]
        for (sql, _), size in zip(reads, (19, 6), strict=True):
            assert sql.count("UNION ALL") == size - 1
            assert sql.count("FROM (SELECT ") == size
            assert "COUNT(" not in sql
    finally:
        d1_engine.dispose()
        sqlite_engine.dispose()
        backing.close()


def test_card_session_totals_mysql_uses_bare_primary_key_ranges(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    from sqlalchemy.dialects import mysql

    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    store = SqlAlchemyProjectTicketStore(db_uri)
    monkeypatch.setattr(SqlAlchemyProjectTicketStore, "_dialect", "mysql")
    tickets = [uuid.uuid4().hex for _ in range(19)]
    with (
        serving_features({Feature.BOUNDED_STORE_READS_P2}),
        patch.object(store, "_session") as maker,
    ):
        execute = maker.return_value.__enter__.return_value.execute
        store.card_session_totals(uuid.uuid4().hex, tickets)
        execute.assert_called_once()
        statement = execute.call_args.args[0]
    sql = " ".join(str(statement.compile(dialect=mysql.dialect())).upper().split())
    assert "COUNT(" not in sql and "FROM (" not in sql
    branches = sql.split(" UNION ALL ")
    assert len(branches) == len(tickets)
    for branch in branches:
        assert "FROM PROJECT_TICKET_SESSIONS FORCE INDEX (PRIMARY)" in branch
        assert "ORDER BY PROJECT_TICKET_SESSIONS.SESSION_ID ASC LIMIT" in branch
