"""Tests for the desktop viewer's browser attach and host data sockets."""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.host.frames import (
    CAP_DESKTOP_VNC,
    DESKTOP_TICKET_HEADER,
    HostDesktopOpenFrame,
    HostHelloFrame,
    decode_host_frame,
)
from omnigent.server import desktop_viewer
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.desktop_viewer import (
    WS_CLOSE_DESKTOP_BUSY,
    WS_CLOSE_DESKTOP_FORBIDDEN,
    WS_CLOSE_DESKTOP_HOST_OFFLINE,
    WS_CLOSE_DESKTOP_NOT_FOUND,
    WS_CLOSE_DESKTOP_RETRY,
    WS_CLOSE_DESKTOP_UNSUPPORTED,
    DesktopTicketStore,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes import desktop_viewer as desktop_viewer_routes
from omnigent.server.routes._host_launch import configure_host_sharding
from omnigent.server.routes.desktop_viewer import create_desktop_viewer_router
from omnigent.stores.host_store import HostStore
from omnigent.terminals.ws_common import WS_CLOSE_WRONG_REPLICA

_HOST_ID = "c2d81b1a6812ae1cf32221c5a2a70ba0"
_OWNER_EMAIL = "owner@example.com"
_OWNER = {"X-Forwarded-Email": _OWNER_EMAIL}
_DATA_PATH = f"/v1/hosts/{_HOST_ID}/desktop/data?omnigent_slice_key={_HOST_ID}"
_ATTACH_PATH = f"/v1/hosts/{_HOST_ID}/desktop/attach?omnigent_slice_key={_HOST_ID}"
_BROWSER = {**_OWNER, "Origin": "http://testserver"}
_ON = FeatureFlags(enabled_features=frozenset({Feature.DESKTOP_VIEWER}))


class _NoopHostWS:
    async def send_text(self, data: str) -> None:
        del data

    async def receive_text(self) -> str:
        raise AssertionError("not read in these tests")


class _Stack:
    def __init__(self, db_uri: str) -> None:
        self.registry = HostRegistry()
        self.host_store = HostStore(db_uri)
        self.tickets = DesktopTicketStore()
        self.app = FastAPI()
        self.app.state.feature_flags = _ON
        self.app.include_router(
            create_desktop_viewer_router(
                self.registry,
                self.host_store,
                auth_provider=UnifiedAuthProvider(source="header"),
                ticket_store=self.tickets,
            ),
            prefix="/v1",
        )
        self.client = TestClient(self.app)

    def connect_host(self, capabilities: list[str] | None = None) -> HostConnection:
        self.host_store.upsert_on_connect(_HOST_ID, "desktop-host", _OWNER_EMAIL)
        hello = HostHelloFrame(
            version="0.0.0-test",
            frame_protocol_version=1,
            name="desktop-host",
            capabilities=[CAP_DESKTOP_VNC] if capabilities is None else capabilities,
        )
        return self.registry.register(_HOST_ID, _NoopHostWS(), hello, owner=_OWNER_EMAIL)

    def mint(self, connection: HostConnection) -> str:
        ticket, _ = self.tickets.mint(host_id=_HOST_ID, connection=connection, owner=_OWNER_EMAIL)
        return ticket

    def open_frames(self, connection: HostConnection) -> list[HostDesktopOpenFrame]:
        frames = []
        while not connection.outbound_queue.empty():
            item = connection.outbound_queue.get_nowait()
            if item is not None:
                frame = decode_host_frame(item.data)
                assert isinstance(frame, HostDesktopOpenFrame)
                frames.append(frame)
        return frames

    def wait_open_frame(self, connection: HostConnection) -> HostDesktopOpenFrame:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            frames = self.open_frames(connection)
            if frames:
                return frames[0]
            time.sleep(0.01)
        raise AssertionError("no host.desktop_open frame")


@pytest.fixture()
def stack(db_uri: str) -> Iterator[_Stack]:
    stack = _Stack(db_uri)
    with stack.client:
        yield stack


def _refused(stack: _Stack, path: str, headers: dict[str, str]) -> int:
    with pytest.raises(WebSocketDisconnect) as refused:
        with stack.client.websocket_connect(path, headers=headers) as ws:
            ws.receive_bytes()
    return refused.value.code


def test_data_socket_is_refused_while_the_feature_is_off(stack: _Stack) -> None:
    connection = stack.connect_host()
    ticket = stack.mint(connection)
    stack.app.state.feature_flags = FeatureFlags()

    _refused(stack, _DATA_PATH, {**_OWNER, DESKTOP_TICKET_HEADER: ticket})

    # Refused before the ticket was looked at, so it still works.
    assert stack.tickets.consume(
        ticket, host_id=_HOST_ID, connection=connection, owner=_OWNER_EMAIL
    )


@pytest.mark.parametrize(
    "headers",
    [
        {**_OWNER, DESKTOP_TICKET_HEADER: "not-a-ticket"},
        _OWNER,
        {"X-Forwarded-Email": "stranger@example.com"},
    ],
    ids=["wrong-ticket", "no-ticket", "other-identity"],
)
def test_data_socket_needs_its_ticket_from_the_host_owner(
    stack: _Stack, headers: dict[str, str]
) -> None:
    connection = stack.connect_host()
    ticket = stack.mint(connection)
    if headers.get("X-Forwarded-Email") == "stranger@example.com":
        headers = {**headers, DESKTOP_TICKET_HEADER: ticket}

    assert _refused(stack, _DATA_PATH, headers) == WS_CLOSE_DESKTOP_FORBIDDEN


def test_data_socket_is_refused_without_a_credential(stack: _Stack) -> None:
    connection = stack.connect_host()
    ticket = stack.mint(connection)

    _refused(stack, _DATA_PATH, {DESKTOP_TICKET_HEADER: ticket})

    assert stack.tickets.consume(
        ticket, host_id=_HOST_ID, connection=connection, owner=_OWNER_EMAIL
    )


def test_a_ticket_for_a_replaced_host_connection_is_refused(stack: _Stack) -> None:
    ticket = stack.mint(stack.connect_host())
    stack.connect_host()  # the host reconnected

    code = _refused(stack, _DATA_PATH, {**_OWNER, DESKTOP_TICKET_HEADER: ticket})

    assert code == WS_CLOSE_DESKTOP_FORBIDDEN


def test_late_data_socket_after_timeout_is_refused(stack: _Stack) -> None:
    connection = stack.connect_host()
    ticket, pending = stack.tickets.mint(
        host_id=_HOST_ID, connection=connection, owner=_OWNER_EMAIL
    )
    stack.tickets.abandon(pending)

    code = _refused(stack, _DATA_PATH, {**_OWNER, DESKTOP_TICKET_HEADER: ticket})

    assert code == WS_CLOSE_DESKTOP_FORBIDDEN


def _attach_close(stack: _Stack, headers: dict[str, str] = _BROWSER) -> tuple[int, str]:
    with pytest.raises(WebSocketDisconnect) as closed:
        with stack.client.websocket_connect(_ATTACH_PATH, headers=headers) as ws:
            ws.receive_bytes()
    return closed.value.code, closed.value.reason


def test_attach_while_the_feature_is_off_sends_the_host_nothing(stack: _Stack) -> None:
    connection = stack.connect_host()
    stack.app.state.feature_flags = FeatureFlags()

    _attach_close(stack)

    assert stack.open_frames(connection) == []


@pytest.mark.parametrize(
    "viewer",
    ["stranger@example.com", "session-owner@example.com"],
    ids=["non-owner", "session-owner-not-host-owner"],
)
def test_only_the_host_owner_may_attach(stack: _Stack, viewer: str) -> None:
    connection = stack.connect_host()

    code, _ = _attach_close(stack, {"X-Forwarded-Email": viewer, "Origin": "http://testserver"})

    assert code == WS_CLOSE_DESKTOP_FORBIDDEN
    assert stack.open_frames(connection) == []


def test_attach_needs_a_sign_in(stack: _Stack) -> None:
    connection = stack.connect_host()

    _attach_close(stack, {"Origin": "http://testserver"})

    assert stack.open_frames(connection) == []


@pytest.mark.parametrize(
    ("origin", "admitted"),
    [
        ("https://attacker.example.com", False),
        (None, False),
        ("http://testserver", True),
        ("omnigent://internal", True),
    ],
    ids=["cross-site", "missing", "same-host", "first-party"],
)
def test_attach_needs_a_trusted_origin(stack: _Stack, origin: str | None, admitted: bool) -> None:
    connection = stack.connect_host(capabilities=[])
    headers = dict(_OWNER) if origin is None else {**_OWNER, "Origin": origin}

    code, _ = _attach_close(stack, headers)

    # An admitted origin gets as far as the capability check.
    assert code == (WS_CLOSE_DESKTOP_UNSUPPORTED if admitted else WS_CLOSE_DESKTOP_FORBIDDEN)
    assert stack.open_frames(connection) == []


def test_an_allowlisted_origin_is_trusted(stack: _Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", "https://*.example.test")
    stack.connect_host(capabilities=[])

    code, _ = _attach_close(stack, {**_OWNER, "Origin": "https://ui.example.test"})

    assert code == WS_CLOSE_DESKTOP_UNSUPPORTED


def test_an_origin_matching_the_forwarded_host_is_trusted(stack: _Stack) -> None:
    stack.connect_host(capabilities=[])
    headers = {
        **_OWNER,
        "Origin": "https://omni.example.com",
        "X-Forwarded-Host": "omni.example.com",
    }

    assert _attach_close(stack, headers)[0] == WS_CLOSE_DESKTOP_UNSUPPORTED


def test_an_unknown_host_is_not_found(stack: _Stack) -> None:
    assert _attach_close(stack)[0] == WS_CLOSE_DESKTOP_NOT_FOUND


@pytest.mark.parametrize("sharded", [False, True])
def test_a_host_without_a_tunnel_here_is_offline_or_elsewhere(
    stack: _Stack, sharded: bool
) -> None:
    stack.host_store.upsert_on_connect(_HOST_ID, "desktop-host", _OWNER_EMAIL)
    configure_host_sharding(sharded)
    try:
        code, _ = _attach_close(stack)
    finally:
        configure_host_sharding(False)

    assert code == (WS_CLOSE_WRONG_REPLICA if sharded else WS_CLOSE_DESKTOP_HOST_OFFLINE)


def test_a_host_without_the_capability_is_unsupported(stack: _Stack) -> None:
    connection = stack.connect_host(capabilities=[])

    assert _attach_close(stack)[0] == WS_CLOSE_DESKTOP_UNSUPPORTED
    assert stack.open_frames(connection) == []


def test_attaches_past_the_pending_limit_are_refused(stack: _Stack) -> None:
    connection = stack.connect_host()
    for _ in range(4):
        stack.mint(connection)

    assert _attach_close(stack)[0] == WS_CLOSE_DESKTOP_BUSY
    assert stack.open_frames(connection) == []


def test_attach_streams_bytes_between_browser_and_host(stack: _Stack) -> None:
    connection = stack.connect_host()

    with stack.client.websocket_connect(_ATTACH_PATH, headers=_BROWSER) as browser:
        frame = stack.wait_open_frame(connection)
        assert frame.attach_id
        data_headers = {**_OWNER, DESKTOP_TICKET_HEADER: frame.ticket}
        with stack.client.websocket_connect(_DATA_PATH, headers=data_headers) as data:
            data.send_bytes(b"RFB 003.008\n")
            assert browser.receive_bytes() == b"RFB 003.008\n"
            browser.send_bytes(b"RFB 003.008\n")
            assert data.receive_bytes() == b"RFB 003.008\n"
            browser.close()
            with pytest.raises(WebSocketDisconnect) as ended:
                data.receive_bytes()
    assert ended.value.code == 1000
    assert stack.tickets.pending_count(_HOST_ID) == 0
    assert stack.tickets.admit(_HOST_ID, max_pending=1, max_live=1)


def test_an_attach_whose_host_never_dials_back_asks_for_a_retry(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(desktop_viewer, "TICKET_TTL_S", 0.2)
    connection = stack.connect_host()

    code, _ = _attach_close(stack)

    assert code == WS_CLOSE_DESKTOP_RETRY
    frame = stack.open_frames(connection)[0]
    assert stack.tickets.pending_count(_HOST_ID) == 0
    assert (
        stack.tickets.consume(
            frame.ticket, host_id=_HOST_ID, connection=connection, owner=_OWNER_EMAIL
        )
        is None
    )


@pytest.mark.parametrize("change", ["host-reconnects", "flag-off", "sign-in-revoked"])
def test_watchdog_closes_when_host_connection_replaced(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setattr(desktop_viewer, "RECHECK_INTERVAL_S", 0.05)
    connection = stack.connect_host()

    with stack.client.websocket_connect(_ATTACH_PATH, headers=_BROWSER) as browser:
        frame = stack.wait_open_frame(connection)
        data_headers = {**_OWNER, DESKTOP_TICKET_HEADER: frame.ticket}
        with stack.client.websocket_connect(_DATA_PATH, headers=data_headers) as data:
            data.send_bytes(b"RFB 003.008\n")
            assert browser.receive_bytes() == b"RFB 003.008\n"
            if change == "host-reconnects":
                stack.connect_host()
            elif change == "flag-off":
                stack.app.state.feature_flags = FeatureFlags()
            else:
                monkeypatch.setattr(
                    desktop_viewer_routes, "reauthenticate_user_id", lambda *_: None
                )
            with pytest.raises(WebSocketDisconnect) as closed:
                browser.receive_bytes()
            with pytest.raises(WebSocketDisconnect):
                data.receive_bytes()

    expected = {
        "host-reconnects": WS_CLOSE_DESKTOP_RETRY,
        "flag-off": WS_CLOSE_DESKTOP_NOT_FOUND,
        "sign-in-revoked": WS_CLOSE_DESKTOP_FORBIDDEN,
    }[change]
    assert closed.value.code == expected
