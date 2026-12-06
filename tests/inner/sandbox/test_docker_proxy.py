"""Admitted Docker streams last until EOF, a transport error, or environment close."""

from __future__ import annotations

import contextlib
import io
import json
import socket
import socketserver
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox.docker_policy import DockerPolicy
from omnigent.sandbox.docker_proxy import DockerProxy, _Handler


@pytest.fixture
def proxy(short_tmp_parent: Path) -> Iterator[DockerProxy]:
    admissions = short_tmp_parent / "admissions"
    admissions.mkdir()
    policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[],
        write_roots=[],
        write_files=[],
        allow_network=False,
        docker=True,
    )
    with DockerProxy(
        short_tmp_parent / "client.sock",
        short_tmp_parent / "engine.sock",
        DockerPolicy(policy, short_tmp_parent),
        admissions,
    ) as proxy:
        yield proxy


@pytest.fixture
def handler(proxy: DockerProxy) -> _Handler:
    handler = _Handler.__new__(_Handler)
    handler.server = proxy
    handler.command = "GET"
    handler.path = "/events"
    handler.request_version = "HTTP/1.1"
    handler.requestline = "GET /events HTTP/1.1"
    handler.headers = Message()
    handler.rfile = io.BytesIO()
    handler.wfile = io.BytesIO()
    return handler


@pytest.fixture
def upstream(proxy: DockerProxy, monkeypatch: pytest.MonkeyPatch) -> Mock:
    upstream = Mock(spec=socket.socket)
    upstream.timeout = None
    upstream.settimeout.side_effect = lambda value: setattr(upstream, "timeout", value)
    upstream.gettimeout.side_effect = lambda: upstream.timeout
    monkeypatch.setattr(proxy, "upstream_connection", lambda: contextlib.nullcontext(upstream))
    return upstream


@pytest.mark.parametrize(
    ("method", "target"),
    [
        ("POST", "/v1.45/containers/example/wait"),
        ("GET", "/events"),
        ("GET", "/containers/example/logs?follow=1&stdout=1"),
    ],
)
@pytest.mark.parametrize("idle_before", ["headers", "body"])
def test_admitted_stream_survives_idle_daemon(
    handler: _Handler, upstream: Mock, method: str, target: str, idle_before: str
) -> None:
    handler.command = method
    handler.path = target
    headers = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    body = b"3\r\none\r\n3\r\ntwo\r\n0\r\n\r\n"
    response = io.BytesIO(headers + body)
    idle_offset = 0 if idle_before == "headers" else len(headers)
    idle_reached = False

    def receive(size: int) -> bytes:
        nonlocal idle_reached
        if response.tell() >= idle_offset:
            idle_reached = True
            # A quiet daemon exhausts any finite read timeout, without real waiting.
            if upstream.gettimeout() is not None:
                raise TimeoutError("Daemon remained idle past the socket timeout")
        return response.read(size)

    upstream.recv.side_effect = receive

    handler._request()

    assert idle_reached
    assert handler.wfile.getvalue() == headers + body
    assert upstream.sendall.call_args.args[0].startswith(f"{method} {target} HTTP/1.1".encode())
    assert handler.close_connection


@pytest.mark.parametrize("forwarded", ["nothing", "headers", "body"])
def test_daemon_error_does_not_append_another_http_response(
    handler: _Handler, upstream: Mock, forwarded: str
) -> None:
    headers = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    prefix = b"" if forwarded == "nothing" else headers
    if forwarded == "body":
        prefix += b"3\r\none\r\n"
    response = io.BytesIO(prefix)

    def receive(size: int) -> bytes:
        data = response.read(size)
        if data:
            return data
        raise ConnectionResetError("Daemon disconnected")

    upstream.recv.side_effect = receive

    handler._request()

    result = handler.wfile.getvalue()
    if prefix:
        assert result == prefix
    else:
        assert result.startswith(b"HTTP/1.1 503 ")
        assert json.loads(result.split(b"\r\n\r\n", 1)[1]) == {
            "message": "The private Docker sandbox engine is unavailable"
        }


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(b"invalid status\r\n\r\n", id="bad-status"),
        pytest.param(
            b"HTTP/1.1 201 Created\r\nTransfer-Encoding: chunked\r\n\r\n5\r\n{}",
            id="truncated-chunk",
        ),
    ],
)
def test_invalid_create_response_reports_engine_unavailable_without_admission(
    handler: _Handler, upstream: Mock, response: bytes
) -> None:
    handler.command = "POST"
    handler.path = "/containers/create"
    handler.headers["Content-Length"] = "2"
    handler.rfile = io.BytesIO(b"{}")
    upstream.recv.side_effect = io.BytesIO(response).read

    handler._request()

    result = handler.wfile.getvalue()
    assert result.startswith(b"HTTP/1.1 503 ")
    assert result.count(b"HTTP/1.1 ") == 1
    assert json.loads(result.split(b"\r\n\r\n", 1)[1]) == {
        "message": "The private Docker sandbox engine is unavailable"
    }
    assert not list(handler.proxy.admissions.iterdir())


@pytest.mark.parametrize("target", ["/events", "/containers/create"])
def test_failed_header_write_never_attempts_another_status(
    handler: _Handler, upstream: Mock, target: str
) -> None:
    handler.path = target
    result = json.dumps({"Id": "a" * 64}).encode()
    if target == "/containers/create":
        handler.command = "POST"
        handler.headers["Content-Length"] = "2"
        handler.rfile = io.BytesIO(b"{}")
    response = (
        b"HTTP/1.1 201 Created\r\nContent-Length: "
        + str(len(result)).encode()
        + b"\r\n\r\n"
        + result
    )
    upstream.recv.side_effect = io.BytesIO(response).read
    output = io.BytesIO()
    writes = []

    def write(data: bytes) -> None:
        writes.append(bytes(data))
        output.write(data[:12])
        raise BrokenPipeError("Client disconnected during response headers")

    handler.wfile = Mock(write=Mock(side_effect=write))

    handler._request()

    assert output.getvalue() == b"HTTP/1.1 201"
    assert len(writes) == 1


@pytest.mark.parametrize(
    ("target", "upgrade"), [("/containers/example/attach", "tcp"), ("/session", "h2c")]
)
@pytest.mark.parametrize("relay_error", [None, ValueError("Relay closed"), OSError("Relay lost")])
def test_upgraded_response_keeps_the_duplex_relay(
    handler: _Handler,
    upstream: Mock,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    upgrade: str,
    relay_error: Exception | None,
) -> None:
    handler.command = "POST"
    handler.path = target
    handler.headers["Upgrade"] = upgrade
    response = (
        f"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: {upgrade}\r\n\r\n"
    ).encode()
    upstream.recv.side_effect = io.BytesIO(response).read
    relay = Mock(side_effect=relay_error)
    monkeypatch.setattr(handler, "_relay", relay)

    handler._request()

    assert handler.wfile.getvalue() == response
    relay.assert_called_once_with(upstream)
    assert f"Upgrade: {upgrade}\r\n".encode() in upstream.sendall.call_args.args[0]


def test_duplex_relay_preserves_both_directions_and_half_closes(handler: _Handler) -> None:
    client, client_peer = socket.socketpair()
    upstream, engine_peer = socket.socketpair()
    with client, client_peer, upstream, engine_peer:
        for connection in (client, client_peer, upstream, engine_peer):
            connection.setblocking(False)
        handler.connection = client
        client_peer.sendall(b"input")
        client_peer.shutdown(socket.SHUT_WR)
        engine_peer.sendall(b"output")
        engine_peer.shutdown(socket.SHUT_WR)

        handler._relay(upstream)

        assert engine_peer.recv(64) == b"input"
        assert engine_peer.recv(1) == b""
        assert client_peer.recv(64) == b"output"
        assert client_peer.recv(1) == b""


def test_close_releases_client_and_idle_upstream(
    proxy: DockerProxy, handler: _Handler, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socketserver.ThreadingMixIn, "process_request", Mock())
    monkeypatch.setattr(socketserver.ThreadingMixIn, "process_request_thread", Mock())
    client, client_peer = socket.socketpair()
    with client, client_peer, proxy.upstream_connection() as upstream:
        # Queue and accept a connected daemon peer without starting a worker.
        upstream.connect(proxy.server_address)
        engine_peer, _ = proxy.socket.accept()
        with engine_peer:
            for connection in (client, client_peer, upstream, engine_peer):
                connection.setblocking(False)
            handler.connection = client
            proxy.process_request(client, None)

            proxy.server_close()

            assert client_peer.recv(1) == b""
            assert engine_peer.recv(1) == b""
            assert client.fileno() == upstream.fileno() == -1
            with pytest.raises(ValueError, match="Invalid file descriptor"):
                handler._relay(upstream)
            proxy.process_request_thread(client, None)
    assert client.fileno() == upstream.fileno() == -1
    assert not proxy._connections
    assert all(proxy._slots.acquire(blocking=False) for _ in range(32))


def test_close_prevents_late_upstream_and_client_registration(proxy: DockerProxy) -> None:
    proxy.server_close()

    with pytest.raises(OSError, match="closing"), proxy.upstream_connection():
        pytest.fail("A closed environment admitted a daemon connection")
    client, peer = socket.socketpair()
    with client, peer:
        peer.setblocking(False)
        proxy.process_request(client, None)
        assert peer.recv(1) == b""
    assert not proxy._connections
    assert all(proxy._slots.acquire(blocking=False) for _ in range(32))


def test_close_releases_upstream_before_it_connects(proxy: DockerProxy) -> None:
    with proxy.upstream_connection() as upstream:
        proxy.server_close()

        assert upstream.fileno() == -1
        with pytest.raises(OSError):
            upstream.connect(str(proxy.engine))
    assert not proxy._connections


def test_worker_start_failure_releases_connection_and_slot(
    proxy: DockerProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        socketserver.ThreadingMixIn,
        "process_request",
        Mock(side_effect=RuntimeError("No worker available")),
    )
    client, peer = socket.socketpair()
    with client, peer:
        peer.setblocking(False)
        with pytest.raises(RuntimeError, match="No worker available"):
            proxy.process_request(client, None)
        assert peer.recv(1) == b""
    assert not proxy._connections
    assert all(proxy._slots.acquire(blocking=False) for _ in range(32))


def test_upstream_registration_is_released_on_error(proxy: DockerProxy) -> None:
    with pytest.raises(ValueError, match="Interrupted"), proxy.upstream_connection() as upstream:
        assert upstream in proxy._connections
        raise ValueError("Interrupted")
    assert upstream.fileno() == -1
    assert not proxy._connections
