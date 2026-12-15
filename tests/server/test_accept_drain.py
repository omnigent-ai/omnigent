"""Tests for :class:`omnigent.server.accept_drain.AcceptDrainingServer`.

The burst-under-load behaviour is covered end to end by
``tests/e2e/test_busy_server_accepts_connection_burst_e2e.py``. These pin the
lifecycle: drained connections are served by uvicorn's protocol, shutdown
releases the listening socket (the drain holds a second descriptor for it), and
the drain stays off where it isn't needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
import uvicorn

from omnigent.server import accept_drain
from omnigent.server.accept_drain import ACCEPT_DRAIN_ENV, AcceptDrainingServer

# uvloop (and the one-accept-per-wake rule) only exists off Windows.
uvloop = pytest.importorskip("uvloop")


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


async def _serving(
    sock: socket.socket,
    body: Callable[[AcceptDrainingServer], Awaitable[None]],
    after_shutdown: Callable[[], Awaitable[None]] | None = None,
) -> AcceptDrainingServer:
    config = uvicorn.Config(_ok_app, lifespan="off", log_config=None, http="h11")
    server = _Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        await body(server)
    finally:
        server.should_exit = True
        await task
    if after_shutdown is not None:
        # Still on the loop that ran the server, before anything is collected.
        await after_shutdown()
    return server


async def _get(port: int) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
    data = await reader.read()
    writer.close()
    return data


def test_drained_connections_are_served_and_shutdown_releases_the_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ACCEPT_DRAIN_ENV, raising=False)
    sock = _listener()
    port = sock.getsockname()[1]

    async def body(server: AcceptDrainingServer) -> None:
        assert len(server._accept_drains) == 1
        # Hold the loop so the burst queues up, then let one wake take it all.
        clients = [asyncio.create_task(_get(port)) for _ in range(50)]
        await asyncio.sleep(0)
        time.sleep(0.2)
        responses = await asyncio.wait_for(asyncio.gather(*clients), timeout=10)
        assert all(r.startswith(b"HTTP/1.1 200") and r.endswith(b"ok") for r in responses)
        # Drained connections count toward uvicorn's connection state too.
        assert server.server_state.total_requests == 50

    async def port_is_released() -> None:
        # The drain's duplicate descriptor must not keep the listener open.
        with pytest.raises(ConnectionRefusedError):
            await _get(port)

    server = asyncio.run(
        _serving(sock, body, port_is_released), loop_factory=uvloop.new_event_loop
    )
    assert server._accept_drains == []


@pytest.mark.parametrize("value", ["0", "false", "off"])
def test_kill_switch_leaves_uvicorns_listener_alone(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(ACCEPT_DRAIN_ENV, value)
    sock = _listener()
    port = sock.getsockname()[1]

    async def body(server: AcceptDrainingServer) -> None:
        assert server._accept_drains == []
        assert (await _get(port)).startswith(b"HTTP/1.1 200")

    asyncio.run(_serving(sock, body), loop_factory=uvloop.new_event_loop)


def test_stdlib_loop_already_drains_so_nothing_is_added(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ACCEPT_DRAIN_ENV, raising=False)
    sock = _listener()
    port = sock.getsockname()[1]

    async def body(server: AcceptDrainingServer) -> None:
        assert server._accept_drains == []
        assert (await _get(port)).startswith(b"HTTP/1.1 200")

    asyncio.run(_serving(sock, body), loop_factory=asyncio.SelectorEventLoop)


def test_running_out_of_descriptors_pauses_the_drain_then_resumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ACCEPT_DRAIN_ENV, raising=False)
    monkeypatch.setattr(accept_drain, "_RESOURCE_RETRY_DELAY_S", 0.05)
    sock = _listener()
    port = sock.getsockname()[1]

    async def body(server: AcceptDrainingServer) -> None:
        (drain,) = server._accept_drains
        real_sock = drain._sock

        class _Exhausted:
            def __getattr__(self, name: str) -> Any:
                return getattr(real_sock, name)

            def accept(self) -> Any:
                raise OSError(24, "Too many open files")

        drain._sock = _Exhausted()  # type: ignore[assignment]
        drain._on_readable()
        assert drain._retry is not None
        drain._sock = real_sock
        await asyncio.sleep(0.2)
        assert drain._retry is None
        assert (await _get(port)).startswith(b"HTTP/1.1 200")

    asyncio.run(_serving(sock, body), loop_factory=uvloop.new_event_loop)
