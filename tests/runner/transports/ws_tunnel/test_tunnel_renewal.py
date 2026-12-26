"""Planned renewal keeps the old tunnel usable until credentials are ready."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import pytest
from fastapi import FastAPI
from websockets.asyncio.server import ServerConnection, serve

from omnigent.runner import _entry
from omnigent.runner.transports.ws_tunnel import serve as serve_module
from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    PingFrame,
    PongFrame,
    decode_frame,
    encode_frame,
)
from tests._helpers.polling import poll_until_async


@dataclass
class _AcceptedTunnel:
    socket: ServerConnection
    hello: HelloFrame
    messages: asyncio.Queue[str | bytes] = field(default_factory=asyncio.Queue)


@asynccontextmanager
async def _running_tunnel(
    factory: Callable[[], str | None],
    *,
    shutdown: asyncio.Event | None = None,
) -> AsyncIterator[tuple[asyncio.Queue[_AcceptedTunnel], asyncio.Task[None]]]:
    accepted: asyncio.Queue[_AcceptedTunnel] = asyncio.Queue()

    async def handle(socket: ServerConnection) -> None:
        raw = await socket.recv()
        hello = decode_frame(raw)
        assert isinstance(hello, HelloFrame)
        tunnel = _AcceptedTunnel(socket, hello)
        await accepted.put(tunnel)
        async for message in socket:
            await tunnel.messages.put(message)

    async with serve(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        task = asyncio.create_task(
            serve_module.serve_tunnel(
                FastAPI(),
                server_url=f"http://127.0.0.1:{port}",
                runner_id="renewal-test-runner",
                runner_version="test",
                auth_token_factory=factory,
                shutdown_event=shutdown,
            )
        )
        try:
            yield accepted, task
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


@pytest.fixture
def short_renewal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S", "0.05")
    monkeypatch.setattr(serve_module, "_TUNNEL_RENEWAL_RETRY_S", 0.02, raising=False)
    monkeypatch.setattr(serve_module, "_INITIAL_RECONNECT_DELAY_S", 0.01)
    monkeypatch.setattr(serve_module, "_RECYCLE_RECONNECT_MIN_S", 0.01)
    monkeypatch.setattr(serve_module, "_RECYCLE_RECONNECT_MAX_S", 0.02)


async def test_renewal_uses_prepared_credential_for_the_next_handshake(
    short_renewal: None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the socket changes; the provider is not called again in the gap."""
    # A recycle-spread reconnect would show up as a one-second retry below.
    monkeypatch.setattr(serve_module, "_RECYCLE_RECONNECT_MIN_S", 1.0)
    monkeypatch.setattr(serve_module, "_RECYCLE_RECONNECT_MAX_S", 1.0)

    class Credential:
        calls = 0
        renewals = 0

        def __call__(self) -> str:
            self.calls += 1
            return "bootstrap"

        def refresh(self) -> str:
            self.renewals += 1
            return "renewed"

    credential = Credential()

    with caplog.at_level("INFO", logger=serve_module.__name__):
        async with _running_tunnel(credential) as (accepted, _task):
            first = await asyncio.wait_for(accepted.get(), timeout=2)
            second = await asyncio.wait_for(accepted.get(), timeout=2)
            assert first.socket.request.headers["Authorization"] == "Bearer bootstrap"
            assert second.socket.request.headers["Authorization"] == "Bearer renewed"
            assert first.hello.connection_id != second.hello.connection_id
            assert first.socket.close_code == 1001
            assert first.socket.close_reason == "scheduled tunnel renewal"
            assert credential.calls == 1
            assert credential.renewals == 1
            assert any(
                getattr(record, "event_name", None) == "runner_tunnel_renewal_started"
                for record in caplog.records
            )
            disconnected = [
                record.attributes
                for record in caplog.records
                if getattr(record, "event_name", None) == "runner_tunnel_disconnected"
            ]
            assert disconnected
            assert all(row["disconnect_reason"] == "scheduled_renewal" for row in disconnected)
            assert all(row["recycle"] is True for row in disconnected)
            base = serve_module._INITIAL_RECONNECT_DELAY_S
            assert all(row["delay_s"] == base for row in disconnected)
            assert all(
                row["retry_in_s"] <= base * (1 + serve_module._RECONNECT_JITTER_FRACTION)
                for row in disconnected
            )
            assert "server recycled" not in caplog.text


@pytest.mark.parametrize("failure", ["error", "missing"])
async def test_failed_refresh_keeps_the_old_socket_responsive(
    short_renewal: None,
    failure: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The credential service is unavailable; renewal must leave traffic flowing."""
    attempted = asyncio.Event()
    loop = asyncio.get_running_loop()
    allow_refresh = threading.Event()
    calls = 0

    def credential() -> str | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "bootstrap"
        # Announcing this attempt can let the test enable the next refresh.
        refresh_allowed = allow_refresh.is_set()
        loop.call_soon_threadsafe(attempted.set)
        if refresh_allowed:
            return "renewed"
        if failure == "error":
            raise OSError("credential provider unavailable")
        return None

    with caplog.at_level("WARNING", logger=serve_module.__name__):
        async with _running_tunnel(credential) as (accepted, _task):
            first = await asyncio.wait_for(accepted.get(), timeout=2)
            await asyncio.wait_for(attempted.wait(), timeout=2)
            await first.socket.send(encode_frame(PingFrame(ts=123)))
            response = decode_frame(await asyncio.wait_for(first.messages.get(), timeout=2))
            assert isinstance(response, PongFrame)
            assert response.ts == 123
            assert first.socket.close_code is None
            assert accepted.empty()
            allow_refresh.set()
            second = await asyncio.wait_for(accepted.get(), timeout=2)
            assert second.socket.request.headers["Authorization"] == "Bearer renewed"
    deferred = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_tunnel_renewal_deferred"
    ]
    assert deferred
    expected = (
        ("credential_refresh_failed", "OSError")
        if failure == "error"
        else ("credential_unavailable", None)
    )
    assert {(row["reason"], row["error_type"]) for row in deferred} == {expected}
    assert all(row["connection_id"] == first.hello.connection_id for row in deferred)


async def test_shutdown_during_refresh_does_not_start_another_connection(
    short_renewal: None,
) -> None:
    """A slow provider does not block traffic or tunnel coroutine shutdown."""
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    shutdown = asyncio.Event()
    calls = 0

    def credential() -> str:
        nonlocal calls
        calls += 1
        if calls > 1:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)
        return "token"

    try:
        async with _running_tunnel(credential, shutdown=shutdown) as (accepted, task):
            first = await asyncio.wait_for(accepted.get(), timeout=2)
            await asyncio.wait_for(started.wait(), timeout=2)
            await first.socket.send(encode_frame(PingFrame(ts=123)))
            response = decode_frame(await asyncio.wait_for(first.messages.get(), timeout=2))
            assert isinstance(response, PongFrame)
            shutdown.set()
            await asyncio.wait_for(task, timeout=2)
            assert first.socket.close_code == 1000
            assert accepted.empty()
    finally:
        release.set()


async def test_peer_close_during_refresh_reconnects_without_the_old_renewal(
    short_renewal: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old connection's credential worker must not keep its timer alive."""
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S", "0.2")
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    calls = 0

    def credential() -> str:
        nonlocal calls
        calls += 1
        call = calls
        if call == 2:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)
            loop.call_soon_threadsafe(finished.set)
            return "old-connection-renewal"
        return f"token-{call}"

    try:
        async with _running_tunnel(credential) as (accepted, _task):
            first = await asyncio.wait_for(accepted.get(), timeout=2)
            await asyncio.wait_for(started.wait(), timeout=2)
            await first.socket.close(code=1001, reason="peer recycle")
            second = await asyncio.wait_for(accepted.get(), timeout=2)
            assert second.socket.request.headers["Authorization"] == "Bearer token-3"
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=2)
            await second.socket.send(encode_frame(PingFrame(ts=123)))
            response = decode_frame(await asyncio.wait_for(second.messages.get(), timeout=2))
            assert isinstance(response, PongFrame)
            assert second.socket.close_code is None
            assert accepted.empty()
    finally:
        release.set()


async def test_stalled_bootstrap_renewal_does_not_hold_up_the_reconnect(
    short_renewal: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled renewal's credential worker must not block the usable bootstrap."""
    # Long enough that the replacement's own renewal cannot fire mid-assertion.
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S", "1.5")
    started = threading.Event()
    release = threading.Event()

    def provider() -> str:
        started.set()
        assert release.wait(timeout=5)
        return "renewed"

    # Credential discovery represents external SDK/OIDC storage, not the factory.
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda *args, **kwargs: provider)
    factory = _entry._InitialAuthTokenFactory("bootstrap", "https://example.invalid")

    try:
        async with _running_tunnel(factory) as (accepted, _task):
            first = await asyncio.wait_for(accepted.get(), timeout=2)
            await poll_until_async(started.is_set, timeout_s=5)
            await first.socket.close(code=1001, reason="peer recycle")
            second = await asyncio.wait_for(accepted.get(), timeout=2)
            assert second.socket.request.headers["Authorization"] == "Bearer bootstrap"
            release.set()
            # The late result switches later lookups but leaves this connection alone.
            await poll_until_async(lambda: factory() == "renewed", timeout_s=2)
            await second.socket.send(encode_frame(PingFrame(ts=7)))
            response = decode_frame(await asyncio.wait_for(second.messages.get(), timeout=2))
            assert isinstance(response, PongFrame)
            assert second.socket.close_code is None
            assert accepted.empty()
    finally:
        release.set()


async def test_zero_interval_disables_renewal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S", "0")
    calls = 0

    def credential() -> str:
        nonlocal calls
        calls += 1
        return "token"

    async with _running_tunnel(credential) as (accepted, _task):
        first = await asyncio.wait_for(accepted.get(), timeout=2)
        # Span multiple short-renewal test intervals while keeping real traffic.
        await asyncio.sleep(0.15)  # custom-lint: disable=sleep-then-assert -- must stay idle
        await first.socket.send(encode_frame(PingFrame(ts=1)))
        assert isinstance(decode_frame(await first.messages.get()), PongFrame)
        assert accepted.empty()
        assert calls == 1


@pytest.mark.parametrize(
    ("setting", "window"),
    [(None, (85500.0, 85800.0)), ("120", (118.8, 120.0)), ("86400", (86100.0, 86400.0))],
)
def test_renewal_jitter_only_shortens_the_interval(
    monkeypatch: pytest.MonkeyPatch,
    setting: str | None,
    window: tuple[float, float],
) -> None:
    if setting is None:
        monkeypatch.delenv("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S", setting)
    bounds: list[tuple[float, float]] = []

    def uniform(low: float, high: float) -> float:
        bounds.append((low, high))
        return low

    monkeypatch.setattr(serve_module.random, "uniform", uniform)
    interval = serve_module._tunnel_renewal_interval_s()
    assert interval is not None
    assert serve_module._tunnel_renewal_delay_s(interval) == pytest.approx(window[0])
    assert bounds == [pytest.approx(window)]


@pytest.mark.parametrize("interval", ["-1", "nan", "inf", "invalid"])
def test_invalid_renewal_interval_keeps_a_finite_default(
    monkeypatch: pytest.MonkeyPatch, interval: str
) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S", interval)
    assert serve_module._tunnel_renewal_interval_s() == 85800.0


# ── Close budgets: which closes wait out a slow peer ──────────────────────────


@pytest.fixture
def client_closes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str, float | None]]:
    """Record each runner-side close as ``(code, reason, close_timeout)`` at call time."""
    from websockets.asyncio.client import ClientConnection

    closes: list[tuple[int, str, float | None]] = []
    original = ClientConnection.close

    async def recording_close(self: ClientConnection, code: int = 1000, reason: str = "") -> None:
        closes.append((code, reason, self.close_timeout))
        await original(self, code, reason)

    monkeypatch.setattr(ClientConnection, "close", recording_close)
    return closes


async def test_renewal_close_keeps_the_graceful_close_budget(
    short_renewal: None,
    client_closes: list[tuple[int, str, float | None]],
) -> None:
    """A planned renewal closes the old socket with the full graceful close timeout."""

    class Credential:
        def __call__(self) -> str:
            return "bootstrap"

        def refresh(self) -> str:
            return "renewed"

    async with _running_tunnel(Credential(), shutdown=asyncio.Event()) as (accepted, _task):
        first = await asyncio.wait_for(accepted.get(), timeout=2)
        await asyncio.wait_for(accepted.get(), timeout=2)
        await asyncio.wait_for(first.socket.wait_closed(), timeout=2)

    assert first.socket.close_code == 1001
    renewal_closes = [
        timeout
        for _code, reason, timeout in client_closes
        if reason == serve_module._TUNNEL_RENEWAL_REASON
    ]
    assert renewal_closes == [serve_module._GRACEFUL_SHUTDOWN_CLOSE_TIMEOUT_S]


async def test_idle_shutdown_close_keeps_the_graceful_close_budget(
    client_closes: list[tuple[int, str, float | None]],
) -> None:
    """The idle reaper's close attests idle work and waits the full graceful close timeout."""
    from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON

    shutdown = asyncio.Event()
    async with _running_tunnel(lambda: "tok", shutdown=shutdown) as (accepted, task):
        first = await asyncio.wait_for(accepted.get(), timeout=2)
        shutdown.set()
        await asyncio.wait_for(task, timeout=5)
        await asyncio.wait_for(first.socket.wait_closed(), timeout=2)

    assert (first.socket.close_code, first.socket.close_reason) == (
        1000,
        RUNNER_IDLE_SHUTDOWN_CLOSE_REASON,
    )
    idle_closes = [
        timeout
        for _code, reason, timeout in client_closes
        if reason == RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
    ]
    assert idle_closes == [serve_module._GRACEFUL_SHUTDOWN_CLOSE_TIMEOUT_S]


async def test_cancelled_tunnel_still_closes_cleanly_for_the_server() -> None:
    """A stop cancels the tunnel task; the server still reads a clean 1000 close, not a drop."""
    from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON

    async with _running_tunnel(lambda: "tok", shutdown=asyncio.Event()) as (accepted, task):
        first = await asyncio.wait_for(accepted.get(), timeout=2)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.wait_for(first.socket.wait_closed(), timeout=2)

    assert first.socket.close_code == 1000
    assert first.socket.close_reason != RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
