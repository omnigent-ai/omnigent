"""Tests for the desktop viewer's tickets, limits and stream splice."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from starlette.requests import HTTPConnection

from omnigent.db.db_models import current_workspace_id
from omnigent.server import auth
from omnigent.server.desktop_viewer import (
    TICKET_TTL_S,
    WS_CLOSE_DESKTOP_FELL_BEHIND,
    DesktopByteBuffer,
    DesktopTicketStore,
    pump_receive,
    splice_desktop_streams,
)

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


class _FakeSocket:
    """Starlette-shaped socket: ``receive`` dicts in, ``send_bytes`` and ``close`` recorded."""

    def __init__(self, *, block_sends: bool = False) -> None:
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[bytes] = []
        self.closed: tuple[int, str] | None = None
        self._unblock = asyncio.Event()
        if not block_sends:
            self._unblock.set()

    def feed(self, data: bytes) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "bytes": data})

    def hang_up(self, code: int = 1000, reason: str = "") -> None:
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": code, "reason": reason})

    async def receive(self) -> dict[str, Any]:
        return await self.inbox.get()

    async def send_bytes(self, data: bytes) -> None:
        await self._unblock.wait()
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = (code, reason or "")


async def _allowed() -> tuple[int, str] | None:
    return None


def _start(browser: _FakeSocket, data: _FakeSocket, *, buffer_bytes: int = 1 << 20, **kwargs: Any):
    browser_to_host = DesktopByteBuffer(buffer_bytes)
    reader = asyncio.create_task(pump_receive(browser, browser_to_host))  # type: ignore[arg-type]
    return asyncio.create_task(
        splice_desktop_streams(
            browser,  # type: ignore[arg-type]
            data,  # type: ignore[arg-type]
            browser_reader=reader,
            browser_to_host=browser_to_host,
            buffer_bytes=buffer_bytes,
            still_allowed=kwargs.pop("still_allowed", _allowed),
            **kwargs,
        )
    )


async def _until(predicate, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def test_splice_relays_bytes_unchanged_both_ways() -> None:
    browser, data = _FakeSocket(), _FakeSocket()
    splice = _start(browser, data)
    every_byte = bytes(range(256)) * 4
    large = b"\x00\xff" * 32 * 1024

    data.feed(b"RFB 003.008\n")
    data.feed(large)
    browser.feed(every_byte)
    await _until(lambda: len(browser.sent) == 2 and len(data.sent) == 1)
    browser.hang_up()
    end = await splice

    assert browser.sent == [b"RFB 003.008\n", large]
    assert data.sent == [every_byte]
    assert data.closed == (1000, "viewer left")
    assert end.data_code == 1000


async def test_a_peer_that_cannot_drain_closes_the_stream() -> None:
    browser, data = _FakeSocket(block_sends=True), _FakeSocket()
    splice = _start(browser, data, buffer_bytes=1024)

    for _ in range(4):
        data.feed(b"x" * 512)
    end = await asyncio.wait_for(splice, 2)

    assert browser.closed is not None and browser.closed[0] == WS_CLOSE_DESKTOP_FELL_BEHIND
    assert data.closed is not None and data.closed[0] == WS_CLOSE_DESKTOP_FELL_BEHIND
    assert end.browser_code == WS_CLOSE_DESKTOP_FELL_BEHIND


@pytest.mark.parametrize(
    ("host_close", "browser_close"),
    [
        ((4502, "VNC server not reachable"), (4502, "VNC server not reachable")),
        ((1000, ""), (1000, "desktop stream ended")),
        ((1006, ""), (1011, "desktop stream ended")),
    ],
)
async def test_the_host_closing_closes_the_browser_with_its_reason(
    host_close: tuple[int, str], browser_close: tuple[int, str]
) -> None:
    browser, data = _FakeSocket(), _FakeSocket()
    splice = _start(browser, data)

    data.feed(b"last frame")
    data.hang_up(*host_close)
    await asyncio.wait_for(splice, 2)

    assert browser.sent == [b"last frame"]
    assert browser.closed == browser_close


async def test_a_text_message_from_the_browser_ends_the_stream() -> None:
    browser, data = _FakeSocket(), _FakeSocket()
    splice = _start(browser, data)

    browser.inbox.put_nowait({"type": "websocket.receive", "text": "hello"})
    await asyncio.wait_for(splice, 2)

    assert browser.closed == (1003, "binary messages only")
    assert data.closed == (1000, "viewer left")


async def test_the_recheck_closes_a_stream_that_is_no_longer_allowed() -> None:
    browser, data = _FakeSocket(), _FakeSocket()
    verdicts: list[tuple[int, str] | None] = [None, (4404, "desktop viewer turned off")]

    async def still_allowed() -> tuple[int, str] | None:
        return verdicts.pop(0) if verdicts else (4404, "desktop viewer turned off")

    splice = _start(browser, data, still_allowed=still_allowed, recheck_interval_s=0.01)
    await asyncio.wait_for(splice, 2)

    assert browser.closed == (4404, "desktop viewer turned off")
    assert data.closed == (4404, "desktop viewer turned off")


async def test_a_failing_recheck_closes_both_sockets_cleanly() -> None:
    browser, data = _FakeSocket(), _FakeSocket()

    async def still_allowed() -> tuple[int, str] | None:
        raise RuntimeError("database unavailable")

    splice = _start(browser, data, still_allowed=still_allowed, recheck_interval_s=0.01)
    end = await asyncio.wait_for(splice, 2)

    assert browser.closed == (1011, "desktop stream ended")
    assert data.closed == (1011, "desktop stream ended")
    assert end.browser_code == 1011


def test_reauthentication_ignores_the_identity_cached_at_the_handshake() -> None:
    provider = auth.UnifiedAuthProvider(source="header")
    # The handshake cached one sign-in; the request's credential now names another.
    scope = {
        "type": "websocket",
        "headers": [(b"x-forwarded-email", b"other@example.com")],
        auth._CONNECTION_IDENTITY_KEY: auth._ConnectionIdentity(
            provider, current_workspace_id(), "owner@example.com", None
        ),
    }
    connection = HTTPConnection(scope)

    assert provider.get_user_id(connection) == "owner@example.com"
    assert auth.reauthenticate_user_id(provider, connection) == "other@example.com"
    assert auth._CONNECTION_IDENTITY_KEY in scope
