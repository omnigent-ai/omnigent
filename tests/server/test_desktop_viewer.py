"""Tests for the desktop viewer's tickets, limits and stream splice."""

from __future__ import annotations

import pytest

from omnigent.server.desktop_viewer import TICKET_TTL_S, DesktopTicketStore

_HOST = "a" * 32


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def clock() -> _Clock:
    return _Clock()


@pytest.fixture()
def store(clock: _Clock) -> DesktopTicketStore:
    return DesktopTicketStore(clock=clock)


def _mint(store: DesktopTicketStore, connection: object, owner: str | None = "owner@example.com"):
    return store.mint(host_id=_HOST, connection=connection, owner=owner)


def test_a_ticket_is_32_random_bytes_and_consumed_once(store: DesktopTicketStore) -> None:
    connection = object()
    ticket, pending = _mint(store, connection)
    other, _ = _mint(store, connection)

    assert len(ticket) == 43 and ticket != other
    consumed = store.consume(
        ticket, host_id=_HOST, connection=connection, owner="owner@example.com"
    )
    assert consumed is pending
    again = store.consume(ticket, host_id=_HOST, connection=connection, owner="owner@example.com")
    assert again is None


def test_an_expired_ticket_is_refused(store: DesktopTicketStore, clock: _Clock) -> None:
    connection = object()
    ticket, _ = _mint(store, connection)

    clock.now += TICKET_TTL_S + 0.1

    assert (
        store.consume(ticket, host_id=_HOST, connection=connection, owner="owner@example.com")
        is None
    )
    assert store.pending_count(_HOST) == 0


@pytest.mark.parametrize(
    ("host_id", "same_connection", "owner"),
    [
        ("b" * 32, True, "owner@example.com"),
        (_HOST, False, "owner@example.com"),
        (_HOST, True, "stranger@example.com"),
    ],
    ids=["other-host", "replaced-connection", "other-owner"],
)
def test_a_ticket_only_matches_its_host_connection_and_owner(
    store: DesktopTicketStore, host_id: str, same_connection: bool, owner: str
) -> None:
    connection = object()
    ticket, pending = _mint(store, connection)

    presented = connection if same_connection else object()

    assert store.consume(ticket, host_id=host_id, connection=presented, owner=owner) is None
    # A mismatched presentation burns nothing: the right peer can still use it.
    right = store.consume(ticket, host_id=_HOST, connection=connection, owner="owner@example.com")
    assert right is pending


def test_an_unknown_ticket_is_refused(store: DesktopTicketStore) -> None:
    assert store.consume("nope", host_id=_HOST, connection=object(), owner=None) is None


def test_admit_caps_pending_attaches_and_abandon_frees_a_slot(store: DesktopTicketStore) -> None:
    connection = object()
    held = [_mint(store, connection)[1] for _ in range(4)]

    assert not store.admit(_HOST, max_pending=4, max_live=4)
    store.abandon(held[0])
    store.abandon(held[0])  # idempotent
    assert store.admit(_HOST, max_pending=4, max_live=4)
    assert store.pending_count(_HOST) == 3


def test_live_viewers_are_capped(store: DesktopTicketStore) -> None:
    connection = object()
    live = []
    for _ in range(4):
        ticket, pending = _mint(store, connection)
        store.consume(ticket, host_id=_HOST, connection=connection, owner="owner@example.com")
        assert store.go_live(pending, max_live=4)
        live.append(pending)

    assert not store.admit(_HOST, max_pending=4, max_live=4)
    ticket, extra = _mint(store, connection)
    store.consume(ticket, host_id=_HOST, connection=connection, owner="owner@example.com")
    assert not store.go_live(extra, max_live=4)

    store.end_live(live[0])
    store.end_live(live[0])  # idempotent
    assert store.admit(_HOST, max_pending=4, max_live=4)
