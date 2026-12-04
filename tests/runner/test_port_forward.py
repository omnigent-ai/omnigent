"""Tests for the runner loopback port-forward relay."""

from __future__ import annotations

import socketserver
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.runner.port_forward import (
    list_loopback_listening_ports,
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


# ── Listening-port discovery ────────────────────────────────

_PROC_NET_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue "
    "tr tm->when retrnsmt   uid  timeout inode\n"
)

# /proc/net/tcp6 local addresses, as printed: each 4-byte group is
# word-wise little-endian, so ::1 ends in "01000000".
_TCP6_LOOPBACK = "00000000000000000000000001000000"
_TCP6_WILDCARD = "00000000000000000000000000000000"
_TCP6_LINK_LOCAL = "000080FE000000000000000001000000"
_TCP6_REMOTE = "00000000000000000000000000000000"


def _proc_net_dir(tmp_path: Path, *, tcp: str = "", tcp6: str = "") -> Path:
    """A fake ``/proc/net`` holding the given ``tcp`` / ``tcp6`` rows."""
    proc_net = tmp_path / "proc_net"
    proc_net.mkdir()
    if tcp:
        (proc_net / "tcp").write_text(_PROC_NET_HEADER + tcp, encoding="ascii")
    if tcp6:
        (proc_net / "tcp6").write_text(_PROC_NET_HEADER + tcp6, encoding="ascii")
    return proc_net


def test_list_loopback_listening_ports_reports_loopback_and_wildcard(
    tmp_path: Path,
) -> None:
    """Loopback and wildcard LISTEN sockets are listed; others are not."""
    proc_net = _proc_net_dir(
        tmp_path,
        tcp=(
            "   0: 0100007F:0BB8 00000000:0000 0A\n"  # 127.0.0.1:3000 LISTEN
            "   1: 00000000:1F90 00000000:0000 0A\n"  # 0.0.0.0:8080 LISTEN
            "   2: 0501A8C0:2328 00000000:0000 0A\n"  # 192.168.1.5:9000 LISTEN
            "   3: 0100007F:1435 00000000:0000 01\n"  # 127.0.0.1:5173, not LISTEN
        ),
        tcp6=(
            # ::1:5173 LISTEN, and ::1:3000 again (deduplicated below).
            f"   0: {_TCP6_LOOPBACK}:1435 {_TCP6_REMOTE}:0000 0A\n"
            f"   1: {_TCP6_LOOPBACK}:0BB8 {_TCP6_REMOTE}:0000 0A\n"
            f"   2: {_TCP6_WILDCARD}:2328 {_TCP6_REMOTE}:0000 0A\n"  # :::9000 LISTEN
            f"   3: {_TCP6_LINK_LOCAL}:1770 {_TCP6_REMOTE}:0000 0A\n"  # fe80::1:6000 LISTEN
        ),
    )
    assert list_loopback_listening_ports(proc_net) == [3000, 5173, 8080, 9000]


def test_list_loopback_listening_ports_skips_malformed_lines(tmp_path: Path) -> None:
    """Garbage rows are skipped; a valid row still reports its port."""
    proc_net = _proc_net_dir(
        tmp_path,
        tcp=(
            "not a proc line\n"
            "   0: ZZZZZZZZ:0BB8 00000000:0000 0A\n"
            "   1: 0100007F 00000000:0000 0A\n"
            "   2: 0100007F:0BB8 00000000:0000 0A\n"
        ),
    )
    assert list_loopback_listening_ports(proc_net) == [3000]


def test_list_loopback_listening_ports_missing_proc_net_returns_empty(
    tmp_path: Path,
) -> None:
    """No /proc/net (non-Linux runners) means no discovered ports."""
    assert list_loopback_listening_ports(tmp_path / "no-such-dir") == []
    assert list_loopback_listening_ports(tmp_path) == []
