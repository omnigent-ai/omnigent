"""Tests for the desktop viewer's browser attach and host data sockets."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.host.frames import CAP_DESKTOP_VNC, DESKTOP_TICKET_HEADER, HostHelloFrame
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.desktop_viewer import WS_CLOSE_DESKTOP_FORBIDDEN, DesktopTicketStore
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes.desktop_viewer import create_desktop_viewer_router
from omnigent.stores.host_store import HostStore

_HOST_ID = "c2d81b1a6812ae1cf32221c5a2a70ba0"
_OWNER_EMAIL = "owner@example.com"
_OWNER = {"X-Forwarded-Email": _OWNER_EMAIL}
_DATA_PATH = f"/v1/hosts/{_HOST_ID}/desktop/data?omnigent_slice_key={_HOST_ID}"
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


@pytest.fixture()
def stack(db_uri: str) -> Iterator[_Stack]:
    yield _Stack(db_uri)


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
