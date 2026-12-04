"""Tests for the shared graceful-shutdown Server subclass.

``ShutdownSignalingServer`` is the single launcher behaviour that ``omnigent
server`` and the deploy entrypoints share. These guard its contract directly
(fast, no port bind).
"""

from __future__ import annotations

import asyncio
import importlib
from typing import Any

import pytest
import uvicorn
import uvicorn.server
from uvicorn.main import STARTUP_FAILURE

from omnigent.runtime import session_stream
from omnigent.server import graceful_shutdown, shutdown_state
from omnigent.server.graceful_shutdown import (
    SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S,
    SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S_DEFAULT,
    ShutdownSignalingServer,
    serve,
)


async def _dummy_app(scope: object, receive: object, send: object) -> None:
    """Minimal ASGI callable so uvicorn.Config has something to hold."""


def _server() -> ShutdownSignalingServer:
    return ShutdownSignalingServer(uvicorn.Config(_dummy_app))


def test_shutdown_drains_sse_and_marks_shutdown_before_the_graceful_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSE drain and the shutdown mark must both run before uvicorn's base
    graceful wait: afterwards the drain is too late (streams get force-cancelled)
    and the mark is too late (runner-disconnect reconciliation misreads the
    self-inflicted tunnel loss as the runners dying).
    """
    calls: list[str] = []
    monkeypatch.setattr(shutdown_state, "mark_server_shutting_down", lambda: calls.append("mark"))
    monkeypatch.setattr(session_stream, "shutdown_all", lambda: calls.append("drain"))

    captured: dict[str, object] = {}

    async def _base_shutdown(self: uvicorn.server.Server, sockets: object = None) -> None:
        calls.append("super")
        captured["sockets"] = sockets

    monkeypatch.setattr(uvicorn.server.Server, "shutdown", _base_shutdown)

    sentinel = object()
    asyncio.run(_server().shutdown(sockets=sentinel))  # type: ignore[arg-type]

    assert calls == ["mark", "drain", "super"]
    assert captured["sockets"] is sentinel


def test_serve_exits_non_zero_when_lifespan_startup_fails() -> None:
    """Like ``uvicorn.run()``, a failed startup must not exit 0: failure-only
    restart policies would leave the server down. ``Server.run()`` alone returns.
    """

    async def _failing_startup(scope: object, receive: Any, send: Any) -> None:
        await receive()
        await send({"type": "lifespan.startup.failed", "message": "boom"})

    with pytest.raises(SystemExit) as exc_info:
        serve(uvicorn.Config(_failing_startup))
    assert exc_info.value.code == STARTUP_FAILURE


def test_graceful_timeout_defaults_to_five_seconds() -> None:
    assert SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S_DEFAULT == 5
    assert isinstance(SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S, int)
    assert SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S > 0


def test_graceful_timeout_honours_the_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operators can widen the drain window via OMNIGENT_SERVER_SHUTDOWN_TIMEOUT_S."""
    monkeypatch.setenv("OMNIGENT_SERVER_SHUTDOWN_TIMEOUT_S", "17")
    try:
        reloaded = importlib.reload(graceful_shutdown)
        assert reloaded.SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S == 17
    finally:
        monkeypatch.delenv("OMNIGENT_SERVER_SHUTDOWN_TIMEOUT_S", raising=False)
        importlib.reload(graceful_shutdown)


class _CrashedListener:
    """Stands in for an HTTPS listener whose serve task already failed."""

    def __init__(self) -> None:
        self.waited = False

    def request_stop(self) -> None:
        pass

    async def wait_stopped(self, task: asyncio.Task[None]) -> None:
        self.waited = True
        await task


@pytest.mark.parametrize("crashed_after_exit", [False, True])
def test_a_crashed_https_listener_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, crashed_after_exit: bool
) -> None:
    """A crash before shutdown is logged by the task callback; one during
    shutdown (``should_exit`` already set) is logged by the shutdown wait."""

    async def _base_shutdown(self: uvicorn.server.Server, sockets: object = None) -> None:
        pass

    monkeypatch.setattr(uvicorn.server.Server, "shutdown", _base_shutdown)
    listener = _CrashedListener()
    server = ShutdownSignalingServer(uvicorn.Config(_dummy_app), https_listener=listener)  # type: ignore[arg-type]
    server.servers = []
    server.should_exit = crashed_after_exit

    async def _crash() -> None:
        raise OSError("listener socket closed")

    async def _run() -> None:
        server._https_task = asyncio.create_task(_crash())
        server._https_task.add_done_callback(server._on_https_listener_done)
        await asyncio.sleep(0.01)
        await server.shutdown()

    asyncio.run(_run())

    assert listener.waited is crashed_after_exit
    failures = [record for record in caplog.records if record.exc_info is not None]
    assert [str(record.exc_info[1]) for record in failures] == ["listener socket closed"]


class _DrainingListener:
    """Stands in for an HTTPS listener whose open requests take a moment to drain."""

    def __init__(self, plain_listener: _PlainListener) -> None:
        self._plain_listener = plain_listener
        self.plain_closed_during_drain: bool | None = None

    def request_stop(self) -> None:
        pass

    async def wait_stopped(self, task: asyncio.Task[None]) -> None:
        self.plain_closed_during_drain = self._plain_listener.closed
        await asyncio.sleep(0.2)
        await task


class _PlainListener:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_https_drain_closes_the_plain_port_and_shares_the_graceful_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While HTTPS drains, the plain port takes no new connections, and uvicorn's
    own drain gets only what is left of the one graceful window."""
    uvicorn_windows: list[float | None] = []

    async def _base_shutdown(self: uvicorn.server.Server, sockets: object = None) -> None:
        uvicorn_windows.append(self.config.timeout_graceful_shutdown)

    monkeypatch.setattr(uvicorn.server.Server, "shutdown", _base_shutdown)
    plain_listener = _PlainListener()
    listener = _DrainingListener(plain_listener)
    server = ShutdownSignalingServer(
        uvicorn.Config(_dummy_app, timeout_graceful_shutdown=5),
        https_listener=listener,  # type: ignore[arg-type]
    )
    server.servers = [plain_listener]  # type: ignore[list-item]

    async def _run() -> None:
        server._https_task = asyncio.create_task(asyncio.sleep(0))
        await server.shutdown()

    asyncio.run(_run())

    assert listener.plain_closed_during_drain is True
    assert uvicorn_windows == [4]
