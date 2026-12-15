"""Tests for :class:`omnigent.server.accept_drain.AcceptDrainingServer`.

The burst-under-load behaviour is covered end to end by
``tests/e2e/test_busy_server_accepts_connection_burst_e2e.py``. These pin the
lifecycle: drained connections are served by uvicorn's protocol, the live
``accept_drain`` gate turns accept work on and off without a restart (off does
no accept work at all), running out of descriptors pauses and then resumes the
drain, shutdown waits for handoffs in flight and releases the listening socket
(the drain holds a second descriptor for it), and the stdlib loop gets nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
import uvicorn
import uvicorn.server

from omnigent.server import accept_drain, feature_flags
from omnigent.server.accept_drain import AcceptDrainingServer, _ListenQueueDrain
from omnigent.server.feature_flags import Feature, FeatureFlags
from tests._helpers.polling import poll_until_async

# uvloop (and the one-accept-per-wake rule) only exists off Windows.
uvloop = pytest.importorskip("uvloop")


class _Gate:
    """The server's live flag provider, switchable mid-test."""

    def __init__(self, on: bool) -> None:
        self.on = on

    def __call__(self) -> FeatureFlags:
        return FeatureFlags(frozenset({Feature.ACCEPT_DRAIN}) if self.on else frozenset())


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> _Gate:
    current = _Gate(on=True)
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", current)
    return current


class _CountingSocket:
    """Wraps the drain's descriptor to count its accept() calls and accepted connections."""

    def __init__(self, real: socket.socket, fail_first_with: int | None = None) -> None:
        self._real = real
        self._fail_first_with = fail_first_with
        self.calls = 0
        self.accepted = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def accept(self) -> tuple[socket.socket, Any]:
        self.calls += 1
        if self._fail_first_with is not None and self.calls == 1:
            raise OSError(self._fail_first_with, "simulated")
        conn = self._real.accept()
        self.accepted += 1
        return conn


def _spy(drain: _ListenQueueDrain, fail_first_with: int | None = None) -> _CountingSocket:
    spy = _CountingSocket(drain._sock, fail_first_with)
    drain._sock = spy  # type: ignore[assignment]
    return spy


async def _ok_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] != "http":
        return
    await send(
        {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]}
    )
    await send({"type": "http.response.body", "body": b"ok"})


def _listener() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    return sock


class _Server(AcceptDrainingServer):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # Keep pytest's signal handlers; the test stops the server itself.
        yield


def _config(**kwargs: Any) -> uvicorn.Config:
    return uvicorn.Config(_ok_app, lifespan="off", log_config=None, http="h11", **kwargs)


async def _serving(
    sock: socket.socket,
    body: Callable[[AcceptDrainingServer], Awaitable[None]],
    after_shutdown: Callable[[], Awaitable[None]] | None = None,
) -> AcceptDrainingServer:
    server = _Server(_config())
    task = asyncio.create_task(server.serve(sockets=[sock]))
    await poll_until_async(lambda: server.started, timeout_s=10)
    try:
        await body(server)
    finally:
        server.should_exit = True
        await task
    if after_shutdown is not None:
        # Still on the loop that ran the server, before anything is collected.
        await after_shutdown()
    return server


async def _burst(port: int, count: int) -> list[bytes]:
    """Queue *count* connections behind a held loop, then serve them all."""
    clients = [asyncio.create_task(_get(port)) for _ in range(count)]
    await asyncio.sleep(0)
    # custom-lint: disable-next=sleep-then-assert -- blocks the loop on purpose
    time.sleep(0.2)
    return await asyncio.wait_for(asyncio.gather(*clients), timeout=10)


async def _get(port: int) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
    data = await reader.read()
    writer.close()
    return data


def _served(response: bytes) -> bool:
    return response.startswith(b"HTTP/1.1 200") and response.endswith(b"ok")


def test_drained_connections_are_served_and_shutdown_releases_the_port(gate: _Gate) -> None:
    sock = _listener()
    port = sock.getsockname()[1]
    held: list[_ListenQueueDrain] = []

    async def body(server: AcceptDrainingServer) -> None:
        (drain,) = server._accept_drains
        # Keep the drain referenced past shutdown, so only close() can release it.
        held.append(drain)
        spy = _spy(drain)
        responses = await _burst(port, 50)
        assert all(_served(r) for r in responses)
        # Each connection was accepted once (by the drain or uvloop's own
        # listener, which takes one per wake) and served once.
        assert server.server_state.total_requests == 50
        assert spy.accepted >= 40

    async def port_is_released() -> None:
        # The drain's duplicate descriptor must not keep the listener open.
        # Bounded: a listener left open queues the connection and never answers.
        with pytest.raises(ConnectionRefusedError):
            await asyncio.wait_for(_get(port), timeout=2)

    server = asyncio.run(
        _serving(sock, body, port_is_released), loop_factory=uvloop.new_event_loop
    )
    assert server._accept_drains == []


def test_live_gate_turns_accept_work_on_and_off_without_restart(gate: _Gate) -> None:
    gate.on = False
    sock = _listener()
    port = sock.getsockname()[1]

    async def body(server: AcceptDrainingServer) -> None:
        (drain,) = server._accept_drains
        spy = _spy(drain)
        # Off: uvicorn's own listener serves; the drain never calls accept().
        assert all([_served(await _get(port)) for _ in range(5)])
        assert spy.calls == 0

        gate.on = True
        assert _served(await _get(port))
        await poll_until_async(lambda: spy.calls >= 1, timeout_s=5)

        gate.on = False
        calls = spy.calls
        assert all([_served(await _get(port)) for _ in range(5)])
        assert spy.calls == calls

    asyncio.run(_serving(sock, body), loop_factory=uvloop.new_event_loop)


def test_running_out_of_descriptors_pauses_the_drain_then_resumes(
    gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accept_drain, "_RESOURCE_RETRY_DELAY_S", 0.5)
    sock = _listener()
    port = sock.getsockname()[1]

    async def body(server: AcceptDrainingServer) -> None:
        (drain,) = server._accept_drains
        spy = _spy(drain, fail_first_with=24)  # EMFILE
        # The first accept fails; uvloop's own listener still serves the client.
        assert _served(await _get(port))
        assert spy.calls == 1
        assert drain._retry is not None
        # Paused: new connections are served, and the drain makes no accept call.
        assert all([_served(await _get(port)) for _ in range(3)])
        assert spy.calls == 1
        assert drain._retry is not None
        # After the delay the drain watches again and accepts.
        await poll_until_async(lambda: drain._retry is None, timeout_s=5)
        assert all(_served(r) for r in await _burst(port, 10))
        assert spy.accepted >= 5

    asyncio.run(_serving(sock, body), loop_factory=uvloop.new_event_loop)


def test_shutdown_lets_in_flight_handoffs_register_first(
    gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []
    base_shutdown = uvicorn.server.Server.shutdown

    async def recording_shutdown(self: uvicorn.server.Server, sockets: Any = None) -> None:
        seen.append(len(self.server_state.connections))
        await base_shutdown(self, sockets)

    monkeypatch.setattr(uvicorn.server.Server, "shutdown", recording_shutdown)
    sock = _listener()

    async def scenario() -> None:
        # Bounded, so a missed connection fails the assertion instead of hanging.
        config = _config(timeout_graceful_shutdown=2)
        config.load()
        server = _Server(config)
        server.lifespan = config.lifespan_class(config)
        await server.startup(sockets=[sock])
        (drain,) = server._accept_drains
        client = socket.create_connection(sock.getsockname(), timeout=5)
        try:
            # Accept now, so the handoff is still in flight when shutdown starts.
            drain._on_readable()
            assert len(drain._pending) == 1
            await server.shutdown(sockets=[sock])
        finally:
            client.close()

    asyncio.run(scenario(), loop_factory=uvloop.new_event_loop)
    # uvicorn's own shutdown saw the drained connection and closed it.
    assert seen == [1]


def test_attach_failure_serves_with_uvicorns_listener_and_shuts_down(
    gate: _Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    events.append("startup")
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    events.append("shutdown")
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await _ok_app(scope, receive, send)

    # The second listener's dup fails, after the first drain is attached.
    real_dup, dups = accept_drain.os.dup, []

    def dup(fd: int) -> int:
        if dups:
            raise OSError(24, "simulated")
        dups.append(real_dup(fd))
        return dups[-1]

    monkeypatch.setattr(accept_drain.os, "dup", dup)
    first, second = _listener(), _listener()

    async def scenario() -> None:
        server = _Server(uvicorn.Config(app, lifespan="on", log_config=None, http="h11"))
        task = asyncio.create_task(server.serve(sockets=[first, second]))
        await poll_until_async(lambda: server.started, timeout_s=10)
        assert server._accept_drains == []
        # The attached drain's duplicate was closed with the rest.
        with pytest.raises(OSError):
            os.fstat(dups[0])
        for listener in (first, second):
            assert _served(await _get(listener.getsockname()[1]))
        server.should_exit = True
        await task

    asyncio.run(scenario(), loop_factory=uvloop.new_event_loop)
    assert events == ["startup", "shutdown"]


def test_stdlib_loop_already_drains_so_nothing_is_added(gate: _Gate) -> None:
    sock = _listener()
    port = sock.getsockname()[1]

    async def body(server: AcceptDrainingServer) -> None:
        assert server._accept_drains == []
        assert _served(await _get(port))

    asyncio.run(_serving(sock, body), loop_factory=asyncio.SelectorEventLoop)
