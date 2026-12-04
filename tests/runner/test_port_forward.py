"""Tests for the runner loopback port-forward relay."""

from __future__ import annotations

import socketserver
import threading

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.runner.port_forward import (
    parse_port_denylist,
    port_forward_denylist,
    relay_loopback_port,
    validate_loopback_port,
)


class _EchoHandler(socketserver.BaseRequestHandler):
    """Echo back whatever the relay sends, then close."""

    def handle(self) -> None:
        data = self.request.recv(65536)
        if data:
            self.request.sendall(data)


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _relay_app() -> FastAPI:
    app = FastAPI()

    @app.websocket("/v1/sessions/{session_id}/resources/ports/{port}/connect")
    async def _route(websocket: WebSocket, session_id: str, port: int) -> None:
        await relay_loopback_port(websocket, session_id, port)

    return app


def test_relay_pipes_bytes_to_loopback_tcp() -> None:
    """Bytes sent on the WS reach the loopback TCP server and come back."""
    port = _free_port()
    server = socketserver.ThreadingTCPServer(("127.0.0.1", port), _EchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with TestClient(_relay_app()).websocket_connect(
            f"/v1/sessions/conv_1/resources/ports/{port}/connect"
        ) as ws:
            ws.send_bytes(b"hello relay")
            assert ws.receive_bytes() == b"hello relay"
    finally:
        server.shutdown()
        server.server_close()


def test_relay_closes_when_nothing_listens() -> None:
    """Dialling a dead loopback port closes the WS with 4407."""
    port = _free_port()
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with TestClient(_relay_app()).websocket_connect(
            f"/v1/sessions/conv_1/resources/ports/{port}/connect"
        ) as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 4407


def test_relay_refuses_denylisted_port() -> None:
    """A denylisted port closes the WS with 4406 before any dial."""
    port = _free_port()
    import os

    os.environ["OMNIGENT_PORT_FORWARD_DENYLIST"] = str(port)
    try:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with TestClient(_relay_app()).websocket_connect(
                f"/v1/sessions/conv_1/resources/ports/{port}/connect"
            ):
                pass
        assert exc_info.value.code == 4406
    finally:
        del os.environ["OMNIGENT_PORT_FORWARD_DENYLIST"]


def test_validate_loopback_port_accepts_dev_ports() -> None:
    """Ordinary dev-server ports pass validation."""
    for port in (80, 3000, 5173, 8000, 8080, 65535):
        validate_loopback_port(port, frozenset())


def test_validate_loopback_port_rejects_out_of_range() -> None:
    """Ports outside 1-65535 (and non-ints) are refused."""
    for port in (0, -1, 65536, "3000", None, True):
        with pytest.raises(ValueError):
            validate_loopback_port(port, frozenset())  # type: ignore[arg-type]


def test_validate_loopback_port_rejects_denylisted_ports() -> None:
    """A denylisted port is refused even though it is in range."""
    with pytest.raises(ValueError, match="denylisted"):
        validate_loopback_port(6767, frozenset({6767, 8080}))
    validate_loopback_port(3000, frozenset({6767, 8080}))


def test_parse_port_denylist_ignores_bad_entries() -> None:
    """Comma-separated denylists parse leniently."""
    assert parse_port_denylist("6767, 8080") == frozenset({6767, 8080})
    assert parse_port_denylist(" 6767 ,, not-a-port, 0, 70000 ") == frozenset({6767})
    assert parse_port_denylist(None) == frozenset()
    assert parse_port_denylist("") == frozenset()


def test_port_forward_denylist_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment denylist comes from the environment variable."""
    monkeypatch.setenv("OMNIGENT_PORT_FORWARD_DENYLIST", "6767,8080")
    assert port_forward_denylist() == frozenset({6767, 8080})
    monkeypatch.delenv("OMNIGENT_PORT_FORWARD_DENYLIST")
    assert port_forward_denylist() == frozenset()
