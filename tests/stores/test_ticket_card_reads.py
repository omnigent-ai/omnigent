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
