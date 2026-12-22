"""Integration tests for the host WebSocket tunnel route."""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import itertools
import json
import logging
import math
import selectors
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlHost
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.errors import WrongReplicaError
from omnigent.host.frames import (
    CAP_MCP_TOOLS,
    CAP_SKILL_CONTENT,
    SERVER_CAP_TMUX_READINESS,
    SERVER_CAPABILITIES_HEADER,
    HostConnectionErrorFrame,
    HostHarnessReadinessFrame,
    HostHelloFrame,
    HostImportedLocalSession,
    HostImportLocalDoneFrame,
    HostImportLocalSessionChunkFrame,
    HostLaunchRunnerResultFrame,
    HostMcpToolsFrame,
    HostMcpToolsResultFrame,
    HostPluginsResultFrame,
    HostSkillContentFrame,
    HostSkillContentResultFrame,
    decode_host_frame,
    encode_host_frame,
    encode_import_local_session_frames,
    parse_server_capabilities,
)
from omnigent.runner.transports.ws_tunnel.diagnostics import OutboundFrame, TunnelDiagnostics
from omnigent.runner.transports.ws_tunnel.frames import (
    PingFrame,
    PongFrame,
    decode_frame,
    encode_frame,
)
from omnigent.server import tunnel_handshake
from omnigent.server.auth import AuthProvider
from omnigent.server.host_registry import HostRegistry
from omnigent.server.managed_hosts import (
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
    parse_sandbox_config,
)
from omnigent.server.routes._host_launch import host_absent_error
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.mcp_tools import create_mcp_tools_router
from omnigent.server.routes.skill_content import create_skill_content_router
from omnigent.stores.host_store import HOST_LIVENESS_TTL_S, HostStore, host_is_live
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.helpers import FakeSandboxLauncher, wait_for_tunnel_registration

_HOST_ID = "1444b179a19322377dcc75cf7fcd1bd2"
_TUNNEL_PATH = f"/v1/hosts/{_HOST_ID}/tunnel"
# Connect-to-first-output hang guard. The route resolves auth and host state off-thread
# before accept, so a stalled CI worker can outlast a 1s guard; scaled 4x on CI.
_HANDSHAKE_BUDGET_S = 5.0


def _websocket_scope(
    path: str,
    *,
    client_host: str = "127.0.0.1",
) -> dict[str, object]:
    """Build an ASGI WebSocket scope for a test path.

    :param path: WebSocket path, e.g.
        ``"/v1/hosts/1444b179a19322377dcc75cf7fcd1bd2/tunnel"``.
    :param client_host: ASGI client host, e.g. ``"127.0.0.1"``.
    :returns: A minimal ASGI WebSocket scope accepted by FastAPI.
    """
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": (client_host, 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
    }


async def _connect_route(
    app: FastAPI,
    path: str,
) -> ApplicationCommunicator:
    """Connect an ASGI WebSocket communicator to the host tunnel.

    :param app: FastAPI app containing the host tunnel router.
    :param path: WebSocket path.
    :returns: The connected ASGI communicator.
    """
    communicator = ApplicationCommunicator(app, _websocket_scope(path))
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert accepted["type"] == "websocket.accept", f"Expected {path} to accept; got {accepted!r}"
    return communicator


def _make_hello(
    name: str = "test-laptop",
    runners: list[str] | None = None,
    connection_id: str | None = None,
    version: str = "0.1.0-test",
) -> str:
    """Encode a HostHelloFrame for tests.

    :param name: Human-readable host name.
    :param runners: Live runner IDs, defaults to empty.
    :param version: Host software version, e.g. ``"0.24.0"``.
    :returns: JSON-encoded hello frame string.
    """
    return encode_host_frame(
        HostHelloFrame(
            version=version,
            frame_protocol_version=1,
            name=name,
            runners=runners or [],
            connection_id=connection_id,
        )
    )


@pytest.fixture()
def host_app(db_uri: str) -> tuple[FastAPI, HostRegistry, HostStore]:
    """Minimal FastAPI app with only the host tunnel route.

    :param db_uri: SQLite URI from the shared fixture.
    :returns: Tuple of (app, host_registry, host_store).
    """
    registry = HostRegistry()
    store = HostStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(registry, store),
        prefix="/v1",
    )
    return app, registry, store


async def _send_hello_and_wait(
    communicator: ApplicationCommunicator,
    registry: HostRegistry,
    *,
    host_id: str = _HOST_ID,
    name: str = "test-laptop",
    runners: list[str] | None = None,
    connection_id: str | None = None,
    version: str = "0.1.0-test",
) -> None:
    """Send hello and wait for registration.

    :param communicator: Connected ASGI communicator.
    :param registry: Host registry to poll.
    :param host_id: Expected host_id in the registry.
    :param name: Host name for the hello frame.
    :param runners: Live runner IDs for the hello frame.
    :param version: Host software version for the hello frame.
    """
    await communicator.send_input(
        {
            "type": "websocket.receive",
            "text": _make_hello(name, runners, connection_id, version),
        },
    )
    await wait_for_tunnel_registration(communicator, registry, host_id)


async def test_connected_log_line_reports_the_host_process_age(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connect line reports the host's process age, the hello wait and registration time."""
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.host_tunnel")
    app, registry, store = host_app
    upsert_on_connect = store.upsert_on_connect

    def slow_upsert(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.05)
        return upsert_on_connect(*args, **kwargs)

    monkeypatch.setattr(store, "upsert_on_connect", slow_upsert)
    comm = await _connect_route(app, _TUNNEL_PATH)
    # The host is slow to say hello, then the server is slow to register it.
    await asyncio.sleep(0.1)
    hello = {**json.loads(_make_hello()), "process_age_ms": 850}
    await comm.send_input({"type": "websocket.receive", "text": json.dumps(hello)})
    await wait_for_tunnel_registration(comm, registry, _HOST_ID)
    try:
        (connected,) = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "host_tunnel"
            and record.attributes.get("phase") == "connected"
        ]
        assert connected.attributes["process_age_ms"] == 850
        assert "process_age_ms=850" in connected.getMessage()
        # Each delay lands in its own number, so a slow connect names its side.
        hello_wait_ms = connected.attributes["hello_wait_ms"]
        registration_ms = connected.attributes["registration_ms"]
        assert hello_wait_ms >= 100
        assert registration_ms >= 50
        assert (
            f"hello_wait_ms={hello_wait_ms}, registration_ms={registration_ms})"
            in connected.getMessage()
        )
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(_wait_deregistered(registry, _HOST_ID), timeout=budget(2.0))


async def _receive_ping_and_pong(communicator: ApplicationCommunicator) -> PingFrame:
    """Read one application ping and answer it on the host tunnel."""
    while True:
        message = await communicator.receive_output(timeout=budget(2.0))
        if message["type"] != "websocket.send":
            continue
        frame = decode_frame(message["text"])
        if not isinstance(frame, PingFrame):
            continue
        await communicator.send_input(
            {
                "type": "websocket.receive",
                "text": encode_frame(PongFrame(ts=frame.ts)),
            }
        )
        return frame


async def _wait_offline(
    store: HostStore,
    host_id: str,
) -> None:
    """Poll until the host's DB status flips to ``"offline"``.

    :param store: Host store to query.
    :param host_id: Host id to check.
    """
    while True:
        host = store.get_host(host_id)
        if host is not None and host.status == "offline":
            return
        await asyncio.sleep(0.01)


async def _wait_deregistered(
    registry: HostRegistry,
    host_id: str,
) -> None:
    """Poll until the host is removed from the registry.

    :param registry: Host registry to poll.
    :param host_id: Host id expected to disappear.
    """
    while registry.get(host_id) is not None:
        await asyncio.sleep(0.01)


async def _wait_updated_at_at_least(
    store: HostStore,
    host_id: str,
    floor: int,
    *,
    timeout_s: float = 2.0,
) -> int:
    """Poll until a host's ``updated_at`` reaches ``floor``.

    :param store: Host store to query.
    :param host_id: Host id to check.
    :param floor: Minimum ``updated_at`` to wait for (epoch seconds).
    :param timeout_s: Max seconds to poll before raising.
    :returns: The observed ``updated_at`` once it reaches ``floor``.
    :raises asyncio.TimeoutError: If the floor is not reached in time.
    """

    async def _poll() -> int:
        while True:
            host = store.get_host(host_id)
            if host is not None and host.updated_at >= floor:
                return host.updated_at
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(_poll(), timeout=budget(timeout_s))


@pytest.mark.parametrize(
    ("hooked_cadence_s", "window_s", "fixed_window_s"),
    [(None, None, None), (120.0, 1.0, None), (120.0, 360.0, 0.75)],
    ids=["pings", "hooked-120s-cadence", "hooked-120s-cadence-wide-window"],
)
async def test_host_tunnel_ping_loop_persists_heartbeat(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    hooked_cadence_s: float | None,
    window_s: float | None,
    fixed_window_s: float | None,
) -> None:
    """
    Verify the ping loop refreshes the host's last-seen in the DB.

    This is the heartbeat that keeps a long-lived host fresh against the
    liveness TTL — the mechanism that, when it STOPS (crash, OOM, deploy,
    silent network drop), lets the freshness gate age a dead host out of
    the Connected group. Here we prove the live half: while the tunnel is
    up, the ping loop advances ``updated_at``.

    We shrink the ping interval and lift the miss threshold so the loop
    heartbeats rapidly and never declares the host dead during the test
    (otherwise ``set_offline`` would also bump ``updated_at`` and we
    couldn't attribute the advance to the heartbeat). We then age the row
    past the liveness TTL and assert the heartbeat drags it back while the
    host stays ``online``.

    With a hooked 120 s cadence the ping loop sleeps past half the liveness
    window, so no ping requests the write in time. The writer then persists on
    its own once half the window passes (the window is shrunk to 1 s here, as
    the ping interval is in the other case), so other replicas still see the
    host as live and send a client to the replica that holds it.

    A configured window wider than the fixed one doesn't stretch that wait:
    managed-host recovery and the other fixed-window checks would read the host
    as offline. The writer's gap stays capped at the fixed window minus one
    default ping, scaled here to 0.75 s - 0.25 s, against a 360 s configured window.
    """
    import omnigent.server.routes.host_tunnel as tunnel_mod

    # The default interval also spaces the writes (the write cap), so the hooked
    # cases scale it below their half-second gap.
    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.02 if hooked_cadence_s is None else 0.25)
    if fixed_window_s is not None:
        monkeypatch.setattr(tunnel_mod, "HOST_LIVENESS_TTL_S", fixed_window_s)
    # Never trip the ping-timeout path so the only writer of updated_at
    # during the test is the heartbeat (not set_offline).
    monkeypatch.setattr(tunnel_mod, "PING_MISS_THRESHOLD", 100_000)

    app, registry, store = host_app
    if hooked_cadence_s is not None:
        app.state.host_ping_interval_s = lambda: hooked_cadence_s
        app.state.host_liveness_ttl_s = lambda: window_s
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    # Age the row far into the past, as if the last touch were long ago.
    stale = now_epoch() - 10_000
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.execute(
            update(SqlHost).where(SqlHost.host_id == _HOST_ID).values(updated_at=stale)
        )
        session.commit()
    aged = store.get_host(_HOST_ID)
    assert aged is not None and not host_is_live(aged)

    # The ping loop should heartbeat within a couple of intervals,
    # dragging updated_at back to ~now while status stays online.
    observed = await _wait_updated_at_at_least(store, _HOST_ID, now_epoch() - 5)
    assert observed >= now_epoch() - 5, "ping loop did not persist a fresh heartbeat"

    host = store.get_host(_HOST_ID)
    assert host is not None
    assert host.status == "online", "heartbeat must not change status"
    assert host_is_live(host)
    # A replica without the tunnel re-addresses the client instead of reporting offline.
    assert isinstance(host_absent_error(host, sharded=True), WrongReplicaError)

    # Clean up the live tunnel so the loop stops.
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})


@pytest.mark.parametrize("failures", [1, 5])
async def test_host_tunnel_heartbeat_failure_does_not_kill_ping_loop(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failures: int,
) -> None:
    """A transient heartbeat-store failure leaves the tunnel alive and recovers."""
    import omnigent.server.routes.host_tunnel as tunnel_mod

    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.02)
    monkeypatch.setattr(tunnel_mod, "PING_MISS_THRESHOLD", 100_000)
    caplog.set_level(logging.INFO)

    app, registry, store = host_app
    original_heartbeat = store.heartbeat
    calls = 0

    def flaky_heartbeat(host_id: str) -> None:
        nonlocal calls
        calls += 1
        if calls <= failures:
            raise RuntimeError("private-store-error-detail")
        original_heartbeat(host_id)

    monkeypatch.setattr(store, "heartbeat", flaky_heartbeat)
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry, connection_id="heartbeat-persistence")
    try:
        await _receive_ping_and_pong(comm)
        await _receive_ping_and_pong(comm)

        async def recovered() -> None:
            while not any(
                getattr(record, "event_name", None) == "host_heartbeat_recovered"
                for record in caplog.records
            ):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(recovered(), timeout=budget(1.0))
        assert registry.get(_HOST_ID) is not None
        (failed,) = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "host_heartbeat_failed"
        ]
        assert failed.attributes["host_id"] == _HOST_ID
        assert failed.attributes["connection_id"] == "heartbeat-persistence"
        assert failed.attributes["error_type"] == "RuntimeError"
        assert failed.attributes["failure_count"] == 1
        assert failed.attributes["duration_s"] >= 0
        (recovery,) = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "host_heartbeat_recovered"
        ]
        assert recovery.attributes["failure_count"] == failures
        assert recovery.attributes["connection_id"] == "heartbeat-persistence"
        assert "private-store-error-detail" not in caplog.text
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(_wait_deregistered(registry, _HOST_ID), timeout=budget(2.0))


@pytest.mark.parametrize(
    ("managed", "offline_fails"), [(False, False), (True, False), (True, True)]
)
async def test_host_tunnel_slow_heartbeat_does_not_delay_ping_or_offline_cleanup(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    managed: bool,
    offline_fails: bool,
) -> None:
    """A slow store write cannot block pings or race the offline transition."""
    import omnigent.server.routes.host_tunnel as tunnel_mod

    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.02)
    monkeypatch.setattr(tunnel_mod, "PING_MISS_THRESHOLD", 100_000)

    app, registry, store = host_app
    token = "blocked-heartbeat-token"
    if managed:
        _register_managed(store, host_id=_HOST_ID, token=token)
        config = ManagedSandboxConfig(
            server_url="https://managed-test.example.com",
            launcher_factory=FakeSandboxLauncher,
            token_ttl_s=7200,
            provider="modal",
        )
        app = FastAPI()
        app.include_router(
            create_host_tunnel_router(
                registry, store, sandbox_config=ManagedSandboxDeployment.single(config)
            ),
            prefix="/v1",
        )
    if offline_fails:

        def fail_offline(_host_id: str, **kwargs) -> None:
            raise RuntimeError("offline persistence failed")

        monkeypatch.setattr(store, "set_offline", fail_offline)
    original_heartbeat = store.heartbeat
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = 0

    def slow_heartbeat(host_id: str, **kwargs) -> None:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=budget(5.0))
        try:
            original_heartbeat(host_id, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(store, "heartbeat", slow_heartbeat)
    if managed:
        comm = ApplicationCommunicator(app, _managed_scope(_TUNNEL_PATH, token))
        await comm.send_input({"type": "websocket.connect"})
        accepted = await comm.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
        assert accepted["type"] == "websocket.accept"
    else:
        comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    try:
        assert await asyncio.to_thread(started.wait, budget(1.0))
        await _receive_ping_and_pong(comm)
        await _receive_ping_and_pong(comm)
        assert registry.get(_HOST_ID) is not None
        assert calls == 1
        with Session(get_or_create_engine(db_uri)) as session:
            row = session.execute(select(SqlHost).where(SqlHost.host_id == _HOST_ID)).scalar_one()
            before = (row.updated_at, row.token_expires_at)

        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(_wait_deregistered(registry, _HOST_ID), timeout=budget(2.0))
        if not offline_fails:
            await asyncio.wait_for(_wait_offline(store, _HOST_ID), timeout=budget(2.0))
        await comm.wait(timeout=budget(2.0))
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, budget(2.0))
        with contextlib.suppress(asyncio.TimeoutError):
            await comm.wait(timeout=budget(2.0))

    await asyncio.wait_for(_wait_deregistered(registry, _HOST_ID), timeout=budget(2.0))
    assert calls == 1
    assert store.is_online(_HOST_ID) == offline_fails
    if managed:
        with Session(get_or_create_engine(db_uri)) as session:
            row = session.execute(select(SqlHost).where(SqlHost.host_id == _HOST_ID)).scalar_one()
            assert row.token_expires_at == before[1]
            if offline_fails:
                assert row.updated_at == before[0]


@pytest.mark.parametrize("wall_clock_step", [-3600.0, 0.0, 3600.0])
async def test_host_tunnel_failed_heartbeat_still_times_out_silent_host(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wall_clock_step: float,
) -> None:
    import omnigent.server.routes.host_tunnel as tunnel_mod
    from omnigent.runner.transports.ws_tunnel import diagnostics
    from omnigent.server import host_registry

    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.02)
    monkeypatch.setattr(tunnel_mod, "PING_MISS_THRESHOLD", 3)
    caplog.set_level(logging.INFO, logger=tunnel_mod.__name__)
    app, registry, store = host_app

    loop = asyncio.get_running_loop()
    heartbeat_failed = asyncio.Event()

    def fail_heartbeat(_host_id: str) -> None:
        loop.call_soon_threadsafe(heartbeat_failed.set)
        raise RuntimeError("temporary store failure")

    monkeypatch.setattr(store, "heartbeat", fail_heartbeat)
    # Freeze the clock so the silence starts after one ping and the failed heartbeat,
    # however slowly the test runs.
    monotonic_now = time.monotonic()
    wall_clock_offset = 0.0
    shifted_clock = SimpleNamespace(
        time=lambda: time.time() + wall_clock_offset, monotonic=lambda: monotonic_now
    )
    monkeypatch.setattr(tunnel_mod, "time", shifted_clock)
    monkeypatch.setattr(host_registry, "time", shifted_clock)
    # This case models a responsive local loop. Separate diagnostics tests cover local stalls.
    monkeypatch.setattr(diagnostics, "_SAMPLE_INTERVAL_S", float("inf"))
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry, connection_id="host-silent")
    wall_clock_offset = wall_clock_step
    silence_started = False
    try:
        # This wait only catches a hang while the simulated silence closes the connection.
        async with asyncio.timeout(budget(2.0)):
            while True:
                message = await comm.receive_output(timeout=budget(2.0))
                if (
                    not silence_started
                    and message["type"] == "websocket.send"
                    and isinstance(decode_frame(message["text"]), PingFrame)
                ):
                    # Start the silence only after the heartbeat write has failed.
                    await heartbeat_failed.wait()
                    monotonic_now += (
                        tunnel_mod.PING_INTERVAL_S * tunnel_mod.PING_MISS_THRESHOLD + 0.001
                    )
                    silence_started = True
                if message["type"] == "websocket.close":
                    assert message["code"] == 4003
                    assert message["reason"] == "ping timeout"
                    break
        await comm.wait(timeout=budget(2.0))
        assert registry.get(_HOST_ID) is None
        assert not store.is_online(_HOST_ID)
        (timeout,) = [
            r.attributes
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_ping_timeout"
        ]
        assert timeout["connection_id"] == "host-silent"
        # A sleeping or offline host is expected; only a local stall warns.
        assert timeout["silence_source"] == "peer"
        assert all(
            r.levelno == logging.INFO
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_ping_timeout"
        )
        assert timeout["app_silence_timeout_s"] == 0.06
        assert timeout["last_app_ping_sent_age_s"] is not None
        assert timeout["last_app_pong_received_age_s"] is None
        (end,) = [
            r.attributes
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_tunnel"
            and r.attributes.get("phase") == "disconnected"
        ]
        assert end["connection_id"] == "host-silent"
        assert "host-ping" in end["ended_by"].split(",")
        assert end["close_requested_code"] == 4003
        assert end["close_requested_reason"] == "ping timeout"
        assert end["close_code"] is None  # No peer close event reached ASGI.
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=budget(2.0))


def _raise_runtime_error() -> float:
    raise RuntimeError("configuration unavailable")


@pytest.mark.parametrize(
    ("hook", "expected"),
    [
        (None, 30.0),
        (lambda: "120", 120.0),
        # The hook can only slow pings.
        (lambda: 7, 30.0),
        (lambda: 0, 30.0),
        (lambda: math.nan, 30.0),
        # Finite, but its three-interval silence window would overflow.
        (lambda: 1e308, 30.0),
        (_raise_runtime_error, 30.0),
    ],
    ids=[
        "unset",
        "numeric-string",
        "below-the-default",
        "zero",
        "nan",
        "too-large-to-sum",
        "raises",
    ],
)
def test_host_ping_interval_hook_falls_back_on_invalid_values(
    hook: Callable[[], Any] | None, expected: float
) -> None:
    from omnigent.server.routes.host_tunnel import host_ping_interval_s

    state = SimpleNamespace() if hook is None else SimpleNamespace(host_ping_interval_s=hook)
    assert host_ping_interval_s(state) == expected


def _ttl_state(ttl: Callable[[], Any] | None) -> SimpleNamespace:
    return SimpleNamespace() if ttl is None else SimpleNamespace(host_liveness_ttl_s=ttl)


@pytest.mark.parametrize(
    ("ping_s", "ttl", "expected"),
    [
        # Default 30 s pings against the 90 s window: every ping comes first.
        (30.0, None, None),
        # 120 s pings against the 90 s window: persist at half of it.
        (120.0, None, 45.0),
        # A wider window caps the gap at 90 - 30 = 60 s. Pings exactly at the cap
        # still come first, so 60 s pings write once each.
        (60.0, lambda: 180.0, None),
        (120.0, lambda: 360.0, 60.0),
        # A bad window hook uses the 90 s default rather than stopping the writer.
        (120.0, _raise_runtime_error, 45.0),
        (120.0, lambda: 0, 45.0),
    ],
    ids=["default-30-90", "120-90", "60-180-boundary", "120-360", "raises", "zero"],
)
def test_heartbeat_max_gap_is_half_the_window_capped_inside_the_fixed_window(
    ping_s: float, ttl: Callable[[], Any] | None, expected: float | None
) -> None:
    from omnigent.server.routes.host_tunnel import host_heartbeat_max_gap_s

    assert host_heartbeat_max_gap_s(_ttl_state(ttl), ping_s) == expected


class _VirtualSelector(selectors.DefaultSelector):
    """Jumps the clock to the loop's next timer instead of blocking until it fires."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        assert timeout is not None, "the replay went idle with no timer armed"
        self.now += timeout
        return super().select(0)


class _VirtualTimeLoop(asyncio.SelectorEventLoop):
    """An event loop on virtual time, so hours of pings replay in milliseconds."""

    def __init__(self) -> None:
        self._virtual_selector = _VirtualSelector()
        super().__init__(self._virtual_selector)

    def time(self) -> float:
        return self._virtual_selector.now


def _replay_heartbeat_writes(
    monkeypatch: pytest.MonkeyPatch,
    ping_times_s: list[float],
    *,
    max_gap_s: float | None,
    until_s: float,
    fail: bool = False,
    write_s: dict[int, float] | None = None,
) -> list[float]:
    """Run the real heartbeat writer on virtual time and return when it wrote.

    Each ping requests a write at its time (seconds after connect), as the ping
    loop does after each sleep. Writes are instant and recorded at their virtual
    start, so the result shows the writer's own scheduling: its waits, its gap
    timer and the write cap. With ``fail``, every write is recorded and then raises.
    ``write_s`` maps a write's index to how long it runs instead.
    """
    import omnigent.server.routes.host_tunnel as tunnel_mod

    async def run_inline(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        duration_s = (write_s or {}).get(len(writes), 0.0)
        result = func(*args, **kwargs)
        await asyncio.sleep(duration_s)
        return result

    # Writes run inline, so no worker thread races the virtual clock.
    monkeypatch.setattr(asyncio, "to_thread", run_inline)
    loop = _VirtualTimeLoop()
    writes: list[float] = []

    def heartbeat(_host_id: str) -> None:
        writes.append(loop.time())
        if fail:
            raise RuntimeError("store unavailable")

    store = SimpleNamespace(heartbeat=heartbeat)

    async def replay() -> None:
        requested = asyncio.Event()
        writer = asyncio.create_task(
            tunnel_mod._heartbeat_loop(
                requested,
                host_id=_HOST_ID,
                host_store=cast(HostStore, store),
                max_gap_s=lambda: max_gap_s,
            )
        )

        async def ping() -> None:
            for at_s in ping_times_s:
                await asyncio.sleep(at_s - loop.time())
                requested.set()

        pinger = asyncio.create_task(ping())
        await asyncio.sleep(until_s)
        writer.cancel()
        pinger.cancel()
        await asyncio.gather(writer, pinger, return_exceptions=True)

    try:
        loop.run_until_complete(replay())
    finally:
        loop.close()
    return writes


def _replay_setting(
    monkeypatch: pytest.MonkeyPatch,
    ping_s: float,
    window_s: float | None,
    *,
    phase_s: float,
    hours: float,
) -> tuple[list[float], list[float]]:
    """Replay pings every ``ping_s`` against a configured window; return pings and writes."""
    import omnigent.server.routes.host_tunnel as tunnel_mod

    until_s = hours * 3600.0
    ttl = None if window_s is None else (lambda: window_s)
    gap_s = tunnel_mod.host_heartbeat_max_gap_s(_ttl_state(ttl), ping_s)
    pings = [k * ping_s + phase_s for k in range(1, int(until_s / ping_s))]
    return pings, _replay_heartbeat_writes(monkeypatch, pings, max_gap_s=gap_s, until_s=until_s)


@pytest.mark.parametrize(
    ("ping_s", "window_s", "writes_per_hour", "longest_unwritten_s"),
    [
        # The defaults: no timer, one write per ping, as before.
        (30.0, None, 120, 30.0),
        # 60 s pings with a 180 s window: still no timer and one write per ping.
        (60.0, 180.0, 60, 60.0),
        # Pings slower than half the window: the timer writes in between.
        (120.0, None, 90, 45.0),
        (120.0, 360.0, 60, 60.0),
        # A timed write shortly before a ping: the cap holds the ping's write.
        (50.0, None, 108, 45.0),
        # A window under twice the interval can't be kept within half of it.
        (30.0, 10.0, 120, 30.0),
    ],
    ids=["30-90", "60-180", "120-90", "120-360", "50-90", "30-10"],
)
def test_heartbeat_writer_replays_each_setting_under_the_write_cap(
    monkeypatch: pytest.MonkeyPatch,
    ping_s: float,
    window_s: float | None,
    writes_per_hour: int,
    longest_unwritten_s: float,
) -> None:
    """Writes per hour and the longest a row goes unwritten, replayed for each setting.

    No setting writes more often than the default's one per 30 s. With a window of
    at least twice that, a connected host's row stays within half of it, and always
    inside the fixed 90 s window the other liveness checks use.
    """
    from omnigent.server.routes.host_tunnel import PING_INTERVAL_S

    # The first ping comes a second after its interval, so none ties with a timed write.
    _, writes = _replay_setting(monkeypatch, ping_s, window_s, phase_s=1.0, hours=3)

    assert sum(3600.0 <= at_s < 7200.0 for at_s in writes) == writes_per_hour
    assert max(b - a for a, b in itertools.pairwise(writes)) == pytest.approx(longest_unwritten_s)
    assert longest_unwritten_s < HOST_LIVENESS_TTL_S
    configured_s = window_s or HOST_LIVENESS_TTL_S
    kept_within_half = longest_unwritten_s <= configured_s / 2
    assert kept_within_half is (configured_s >= 2 * PING_INTERVAL_S)


@pytest.mark.parametrize(
    "offsets_s",
    [
        [0.0],
        # Alternately early and late: 29.5 s, then 30.5 s apart.
        [-0.25, 0.25],
        [-2.5, 2.5],
        # Nine pings 29.5 s apart in a row, 4.5 s early by the last, then on time.
        [-0.5 * k for k in range(1, 10)] + [0.0] * 9,
    ],
    ids=["on-time", "29.5-and-30.5-apart", "25-and-35-apart", "nine-29.5-apart-in-a-row"],
)
def test_heartbeat_writer_writes_each_default_ping_at_once_under_jitter(
    monkeypatch: pytest.MonkeyPatch, offsets_s: list[float]
) -> None:
    """At the default cadence the cap never holds a write, however the pings jitter.

    A held or merged write would leave the row unwritten for up to a minute.
    """
    from omnigent.server.routes.host_tunnel import PING_INTERVAL_S, host_heartbeat_max_gap_s

    pings = [k * PING_INTERVAL_S + offsets_s[k % len(offsets_s)] for k in range(1, 241)]
    writes = _replay_heartbeat_writes(
        monkeypatch,
        pings,
        max_gap_s=host_heartbeat_max_gap_s(SimpleNamespace(), PING_INTERVAL_S),
        until_s=pings[-1] + 1.0,
    )
    assert writes == pytest.approx(pings)


def test_heartbeat_write_cap_bounds_writes_and_serves_every_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At any cadence, window or phase, writes stay under one per interval.

    Writes are at least 25 s apart and any n intervals hold at most n + 1 of them.
    Every ping is served by a write within one interval, and a connected host's row
    stays inside the fixed window minus one interval.
    """
    from omnigent.server.routes.host_tunnel import (
        _HEARTBEAT_WRITE_EARLY_SHARE,
        PING_INTERVAL_S,
    )

    min_spacing_s = PING_INTERVAL_S * (1 - _HEARTBEAT_WRITE_EARLY_SHARE)
    for ping_s in (1.0, 10.0, 29.5, 30.0, 50.0, 59.0, 61.0, 120.0, 600.0):
        for window_s in (None, 10.0, 60.0, 180.0, 3600.0):
            for phase_s in (0.0, 4.9):
                setting = f"{ping_s} s pings, window {window_s}, phase {phase_s}"
                pings, writes = _replay_setting(
                    monkeypatch, ping_s, window_s, phase_s=phase_s, hours=2
                )
                spacings = [b - a for a, b in itertools.pairwise(writes)]
                assert min(spacings) >= min_spacing_s - 1e-6, setting
                for n in (1, 2, 10, 100):
                    assert all(
                        later - earlier > n * PING_INTERVAL_S
                        for earlier, later in zip(writes, writes[n + 1 :], strict=False)
                    ), (setting, n)
                assert max(spacings) <= HOST_LIVENESS_TTL_S - PING_INTERVAL_S + 1e-6, setting
                for at_s in pings:
                    if at_s > writes[-1]:
                        break
                    served = writes[bisect.bisect_left(writes, at_s - 1e-9)]
                    assert served - at_s <= PING_INTERVAL_S + 1e-6, (setting, at_s)


def test_heartbeat_write_cap_spaces_failed_writes_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """While the store fails, 5 s pings still try the write once per interval."""
    from omnigent.server.routes.host_tunnel import PING_INTERVAL_S

    pings = [5.0 * k for k in range(1, 120)]
    attempts = _replay_heartbeat_writes(
        monkeypatch, pings, max_gap_s=None, until_s=590.0, fail=True
    )
    # The first retry may start up to 5 s ahead of its slot; the rest keep to them.
    assert attempts == pytest.approx([5.0] + [PING_INTERVAL_S * k for k in range(1, 20)])


def test_heartbeat_write_cap_shares_a_held_write_with_pings_made_during_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ping that comes while a write is held shares it instead of queueing another."""
    # The ping at 11 s is held until 26 s; the one at 21 s comes during that hold.
    writes = _replay_heartbeat_writes(
        monkeypatch, [1.0, 11.0, 21.0], max_gap_s=None, until_s=200.0
    )
    assert writes == pytest.approx([1.0, 26.0])


def test_heartbeat_write_cap_keeps_one_write_per_default_ping_after_a_slow_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a write runs past the next ping, default pings still write once each.

    The late write moves the cap's slots, so later writes run 5 s after their pings
    here, still 30 s apart.
    """
    pings = [30.0 * k for k in range(1, 21)]
    # The write at 30 s runs 40 s, so the ping at 60 s writes when it ends.
    writes = _replay_heartbeat_writes(
        monkeypatch, pings, max_gap_s=None, until_s=pings[-1] + 30.0, write_s={0: 40.0}
    )
    assert writes == pytest.approx([30.0, 70.0] + [at_s + 5.0 for at_s in pings[2:]])


@pytest.mark.parametrize(
    ("ping_s", "window_s"),
    [(30.0, 90.0), (60.0, 180.0)],
    ids=["default-30-90", "60-180"],
)
async def test_heartbeat_writer_writes_once_per_ping_until_the_window_narrows_live(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, ping_s: float, window_s: float
) -> None:
    """With pings inside half the window, each ping writes the row once and nothing else does.

    A window narrowed below the cadence takes effect at the writer's next wait,
    without a reconnect: the writer then also persists without a ping. Setting the
    window back turns that off again on the same connection.
    """
    import omnigent.server.routes.host_tunnel as tunnel_mod

    # The cap spaces writes by the default interval; shrink it so requests made
    # back to back here each write at once.
    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.02)
    window = [window_s]
    state = _ttl_state(lambda: window[0])
    gaps: list[float | None] = []

    def max_gap_s() -> float | None:
        gaps.append(tunnel_mod.host_heartbeat_max_gap_s(state, ping_s))
        return gaps[-1]

    store = HostStore(db_uri)
    store.upsert_on_connect(_HOST_ID, "laptop", "alice@example.com")
    engine = get_or_create_engine(db_uri)

    def age_row() -> None:
        with Session(engine) as session:
            session.execute(
                update(SqlHost)
                .where(SqlHost.host_id == _HOST_ID)
                .values(updated_at=now_epoch() - 10_000)
            )
            session.commit()

    def row_is_live() -> bool:
        host = store.get_host(_HOST_ID)
        return host is not None and host_is_live(host)

    requested = asyncio.Event()
    writes: asyncio.Queue[str] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    real_heartbeat = store.heartbeat

    def heartbeat(host_id: str) -> None:
        real_heartbeat(host_id)
        loop.call_soon_threadsafe(writes.put_nowait, host_id)

    monkeypatch.setattr(store, "heartbeat", heartbeat)
    task = asyncio.create_task(
        tunnel_mod._heartbeat_loop(
            requested, host_id=_HOST_ID, host_store=store, max_gap_s=max_gap_s
        )
    )

    async def ping_writes_the_row() -> None:
        age_row()
        assert not row_is_live()
        requested.set()
        assert await asyncio.wait_for(writes.get(), timeout=budget(1.0)) == _HOST_ID
        assert row_is_live()

    try:
        for _ in range(3):
            await ping_writes_the_row()
        # Back in its wait after the third write, with no timer armed.
        await poll_until_async(lambda: len(gaps) == 4, timeout_s=budget(1.0))
        assert gaps == [None] * 4
        assert writes.empty()

        window[0] = 1.0
        await ping_writes_the_row()
        # No ping now: the writer persists once half the new window passes.
        age_row()
        assert await asyncio.wait_for(writes.get(), timeout=budget(2.0)) == _HOST_ID
        assert row_is_live()
        assert not requested.is_set()
        assert gaps[4] == 0.5

        window[0] = window_s
        # A wait armed before the change may still end in one timed write.
        await poll_until_async(lambda: gaps[-1] is None, timeout_s=budget(2.0))
        while not writes.empty():
            writes.get_nowait()
        # Several of the narrowed window's gaps pass with no write.
        await asyncio.sleep(1.5)  # custom-lint: disable=sleep-then-assert -- no write in a window
        assert writes.empty()
        await ping_writes_the_row()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def test_ping_silence_window_keeps_90s_at_the_default_cadence() -> None:
    from omnigent.server.routes.host_tunnel import PING_INTERVAL_S, _PingSilenceWindow

    window = _PingSilenceWindow(PING_INTERVAL_S)
    # Exact, not approximate: with no hook the host gets the same 90 s that three
    # default intervals did before cadence changes phased in, at connect and on
    # every tick.
    assert window.window_s == 90.0
    assert window.gap_s == 30.0
    assert [window.next_tick(PING_INTERVAL_S) for _ in range(5)] == [90.0] * 5
    assert window.gap_s == 30.0


@pytest.mark.parametrize(
    ("connect_interval_s", "intervals_s", "windows_s", "gaps_s"),
    [
        # A cut keeps room for the pongs of the pings sent at the old cadence. The
        # gap waits one tick for the pong to the last old-cadence ping.
        (
            120.0,
            [120.0, 30.0, 30.0, 30.0],
            [360.0, 270.0, 180.0, 90.0],
            [120.0, 120.0, 30.0, 30.0],
        ),
        # A cut before the first ping phases in the same way.
        (120.0, [30.0, 30.0, 30.0], [270.0, 180.0, 90.0], [120.0, 30.0, 30.0]),
        # A raise widens the window only as the slower pings go out; the gap widens
        # with the first slower sleep.
        (
            30.0,
            [30.0, 120.0, 120.0, 120.0],
            [90.0, 180.0, 270.0, 360.0],
            [30.0, 120.0, 120.0, 120.0],
        ),
    ],
    ids=["cut-120s-to-30s", "cut-before-the-first-ping", "raise-30s-to-120s"],
)
def test_ping_silence_window_phases_in_a_cadence_change(
    connect_interval_s: float,
    intervals_s: list[float],
    windows_s: list[float],
    gaps_s: list[float],
) -> None:
    from omnigent.server.routes.host_tunnel import _PingSilenceWindow

    window = _PingSilenceWindow(connect_interval_s)
    assert window.gap_s == connect_interval_s
    ticks = [(window.next_tick(interval_s), window.gap_s) for interval_s in intervals_s]
    assert ticks == list(zip(windows_s, gaps_s, strict=True))


async def test_host_tunnel_ping_hook_drives_cadence_and_timeout(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import omnigent.server.routes.host_tunnel as tunnel_mod
    from omnigent.runner.transports.ws_tunnel import diagnostics
    from omnigent.server import host_registry

    # The hook can't ping faster than the module default, so the test lowers it too.
    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.01)
    monkeypatch.setattr(tunnel_mod, "PING_MISS_THRESHOLD", 3)
    caplog.set_level(logging.INFO, logger=tunnel_mod.__name__)
    app, registry, _store = host_app
    app.state.host_ping_interval_s = lambda: 0.02
    monotonic_now = time.monotonic()
    frozen_clock = SimpleNamespace(time=time.time, monotonic=lambda: monotonic_now)
    monkeypatch.setattr(tunnel_mod, "time", frozen_clock)
    monkeypatch.setattr(host_registry, "time", frozen_clock)
    monkeypatch.setattr(diagnostics, "_SAMPLE_INTERVAL_S", float("inf"))
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry, connection_id="host-hooked")
    silence_started = False
    try:
        async with asyncio.timeout(budget(2.0)):
            while True:
                message = await comm.receive_output(timeout=budget(2.0))
                if (
                    not silence_started
                    and message["type"] == "websocket.send"
                    and isinstance(decode_frame(message["text"]), PingFrame)
                ):
                    # Silent for longer than the hooked window (3 x 0.02 s).
                    monotonic_now += 0.061
                    silence_started = True
                if message["type"] == "websocket.close":
                    assert message["code"] == 4003
                    assert message["reason"] == "ping timeout"
                    break
        await comm.wait(timeout=budget(2.0))
        (timeout,) = [
            r.attributes
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_ping_timeout"
        ]
        # The timeout reports the cadence the hook set, not the module default.
        assert timeout["app_ping_interval_s"] == 0.02
        assert timeout["app_silence_timeout_s"] == pytest.approx(0.06)
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=budget(2.0))


async def test_host_tunnel_ping_timeout_phases_in_a_shorter_cadence(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A host that may still answer a ping sent at the old cadence is not closed."""
    import omnigent.server.routes.host_tunnel as tunnel_mod
    from omnigent.runner.transports.ws_tunnel import diagnostics
    from omnigent.server import host_registry

    # The hook can't ping faster than the module default, so the test lowers it too.
    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.01)
    monkeypatch.setattr(tunnel_mod, "PING_MISS_THRESHOLD", 3)
    caplog.set_level(logging.INFO, logger=tunnel_mod.__name__)
    app, registry, _store = host_app
    monotonic_now = time.monotonic()
    frozen_clock = SimpleNamespace(time=time.time, monotonic=lambda: monotonic_now)
    monkeypatch.setattr(tunnel_mod, "time", frozen_clock)
    monkeypatch.setattr(host_registry, "time", frozen_clock)
    monkeypatch.setattr(diagnostics, "_SAMPLE_INTERVAL_S", float("inf"))
    cut = False
    ticks_after_cut = 0

    def ping_interval_s() -> float:
        # Once connected, only the ping loop calls this, once at the start of each tick.
        nonlocal monotonic_now, ticks_after_cut
        if not cut:
            return 0.04
        ticks_after_cut += 1
        if ticks_after_cut == 1:
            # Silent for longer than three new intervals (0.03 s), but not since the
            # ping three ticks back (0.04 + 0.04 + 0.01 s), whose pong may still come.
            monotonic_now += 0.07
        return 0.01

    app.state.host_ping_interval_s = ping_interval_s
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry, connection_id="host-cut")
    try:
        async with asyncio.timeout(budget(2.0)):
            while True:
                message = await comm.receive_output(timeout=budget(2.0))
                if (
                    not cut
                    and message["type"] == "websocket.send"
                    and isinstance(decode_frame(message["text"]), PingFrame)
                ):
                    cut = True
                if message["type"] == "websocket.close":
                    assert message["code"] == 4003
                    assert message["reason"] == "ping timeout"
                    break
        await comm.wait(timeout=budget(2.0))
        # The first tick at the new cadence kept the host; the next one, whose window
        # holds only one old interval (0.04 + 0.01 + 0.01 s), closed it.
        assert ticks_after_cut == 2
        (timeout,) = [
            r.attributes
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_ping_timeout"
        ]
        assert timeout["app_ping_interval_s"] == 0.01
        assert timeout["app_silence_timeout_s"] == pytest.approx(0.06)
        assert timeout["silent_s"] == pytest.approx(0.07)
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=budget(2.0))


async def test_host_tunnel_publishes_its_ping_gap_each_tick(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connect seeds the connection's ping gap and each tick publishes it, so the
    gap follows a cut once the pong to the last old ping is due."""
    import omnigent.server.routes.host_tunnel as tunnel_mod
    from omnigent.runner.transports.ws_tunnel import diagnostics
    from omnigent.server import host_registry

    app, registry, _store = host_app
    # The hook can't ping faster than the module default, so the test lowers it too.
    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.01)
    # A frozen clock: the host never reads as silent, so the ticks go on.
    monotonic_now = time.monotonic()
    frozen_clock = SimpleNamespace(time=time.time, monotonic=lambda: monotonic_now)
    monkeypatch.setattr(tunnel_mod, "time", frozen_clock)
    monkeypatch.setattr(host_registry, "time", frozen_clock)
    monkeypatch.setattr(diagnostics, "_SAMPLE_INTERVAL_S", float("inf"))
    cut = False
    # The gap each ping-loop tick finds as it reads the cadence: the one the connect
    # seeded, then the one the tick before it published. The connect's own reads come
    # before the seed, so only the ping loop's are kept.
    first_tick_gap_s: list[float | None] = []
    gaps_s: list[float | None] = []

    def ping_interval_s() -> float:
        task = asyncio.current_task()
        if task is None or task.get_name() != f"host-ping:{_HOST_ID}":
            return 0.01 if cut else 0.04
        conn = registry.get(_HOST_ID)
        gap_s = None if conn is None else conn.ping_gap_s
        if not first_tick_gap_s:
            first_tick_gap_s.append(gap_s)
        if not cut:
            return 0.04
        gaps_s.append(gap_s)
        return 0.01

    app.state.host_ping_interval_s = ping_interval_s
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry, connection_id="host-gap")
    try:
        conn = registry.get(_HOST_ID)
        assert conn is not None
        assert conn.ping_gap_s == 0.04
        async with asyncio.timeout(budget(2.0)):
            while len(gaps_s) < 3:
                message = await comm.receive_output(timeout=budget(2.0))
                if message["type"] == "websocket.send" and isinstance(
                    decode_frame(message["text"]), PingFrame
                ):
                    cut = True
        assert first_tick_gap_s == [0.04]
        # The first 0.01 s tick keeps 0.04 s, since the pong to the 0.04 s-paced ping
        # sent before it may still come; the next tick publishes the new cadence.
        assert gaps_s[:3] == [0.04, 0.04, 0.01]
    finally:
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=budget(2.0))


async def test_host_close_retains_blocked_send_before_cleanup(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stuck ASGI send remains visible after teardown cancels the sender."""
    from omnigent.runner.transports.ws_tunnel import diagnostics
    from omnigent.server.routes import host_tunnel

    app, registry, _store = host_app
    monkeypatch.setattr(host_tunnel, "PING_INTERVAL_S", 0.02)
    monkeypatch.setattr(host_tunnel, "PING_MISS_THRESHOLD", 100_000)
    monkeypatch.setattr(diagnostics, "_SAMPLE_INTERVAL_S", 0.01)
    caplog.set_level(logging.INFO, logger=host_tunnel.__name__)
    send_started = asyncio.Event()

    async def stalled_transport(scope, receive, send):
        async def send_with_stall(message):
            if message["type"] == "websocket.send":
                send_started.set()
                await asyncio.Event().wait()
            await send(message)

        await app(scope, receive, send_with_stall)

    comm = await _connect_route(stalled_transport, _TUNNEL_PATH)
    try:
        await _send_hello_and_wait(comm, registry, connection_id="host-blocked-send")
        conn = registry.get(_HOST_ID)
        assert conn is not None
        await asyncio.wait_for(send_started.wait(), timeout=budget(2.0))

        # Real pings queue behind the blocked send until the sampler reports it.
        async def send_reported() -> None:
            while not any(
                getattr(r, "event_name", None) == "host_tunnel_health" for r in caplog.records
            ):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(send_reported(), timeout=budget(3.0))
        await comm.send_input({"type": "websocket.disconnect", "code": 1006})
        await comm.wait(timeout=budget(2.0))
        (end,) = [
            r.attributes
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_tunnel"
            and r.attributes.get("phase") == "disconnected"
        ]
        assert end["connection_id"] == "host-blocked-send"
        assert end["close_code"] == 1006
        assert end["sends_in_flight"] == 1
        assert end["oldest_tracked_send_age_s"] > 0
        assert end["outbound_queue_depth"] >= 1
        assert end["app_pings_queued"] >= 1
        assert end["last_app_ping_sent_age_s"] is None
        assert end["send_cancellations"] == 0
        assert registry.get(_HOST_ID) is None
        (health,) = [
            r.attributes
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_tunnel_health"
        ]
        assert health["connection_id"] == "host-blocked-send"
        assert health["tunnel_side"] == "server"
        assert health["sends_in_flight"] == 1
    finally:
        comm.stop(exceptions=False)
        await asyncio.gather(comm.future, return_exceptions=True)


async def test_host_replacement_names_retirement_without_inventing_close_code(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, registry, store = host_app
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.host_tunnel")
    old = await _connect_route(app, _TUNNEL_PATH)
    new = await _connect_route(app, _TUNNEL_PATH)
    try:
        await _send_hello_and_wait(old, registry, connection_id="old-host-socket")
        await new.send_input(
            {
                "type": "websocket.receive",
                "text": _make_hello(connection_id="new-host-socket"),
            }
        )
        await old.wait(timeout=budget(2.0))
        conn = registry.get(_HOST_ID)
        assert conn is not None
        assert conn.hello.connection_id == "new-host-socket"
        assert store.is_online(_HOST_ID)
        (end,) = [
            r.attributes
            for r in caplog.records
            if getattr(r, "event_name", None) == "host_tunnel"
            and r.attributes.get("phase") == "disconnected"
        ]
        assert end["connection_id"] == "old-host-socket"
        assert end["ended_by"] == "host-sender"
        assert end["sender_end_reason"] == "queue_retired"
        assert end["retirement_reason"] == "replaced"
        assert end["close_code"] is None
        assert end["close_requested_code"] is None
        assert conn.diagnostics.snapshot()["outbound_queue_high_water"] is None
    finally:
        await new.send_input({"type": "websocket.disconnect", "code": 1000})
        await new.wait(timeout=budget(2.0))
        old.stop(exceptions=False)
        await asyncio.gather(old.future, return_exceptions=True)


@pytest.mark.parametrize(
    ("ping_interval_s", "ping_interval_after_connect_s", "incumbent_silent_s", "window_s"),
    [
        (None, None, 0.0, 90.0),
        # An idle host only answers pings, so with a 120 s cadence it can be
        # silent past the default 90 s window while still healthy.
        (120.0, None, 91.0, 360.0),
        # Until its ping loop moves to the new cadence, the host may still be
        # waiting for its next 120 s ping.
        (120.0, 30.0, 100.0, 360.0),
    ],
    ids=["default-cadence", "hooked-120s-cadence", "cut-120s-to-30s-after-connect"],
)
async def test_older_duplicate_host_cannot_replace_live_newer_host(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    ping_interval_s: float | None,
    ping_interval_after_connect_s: float | None,
    incumbent_silent_s: float,
    window_s: float,
) -> None:
    """A forgotten older daemon sharing the host id must not take over launches."""
    app, registry, store = host_app
    if ping_interval_s is not None:
        app.state.host_ping_interval_s = lambda: ping_interval_s
    current = await _connect_route(app, _TUNNEL_PATH)
    stale = await _connect_route(app, _TUNNEL_PATH)
    try:
        await _send_hello_and_wait(
            current,
            registry,
            name="current-host",
            connection_id="current-host-socket",
            version="0.24.0",
        )
        incumbent = registry.get(_HOST_ID)
        assert incumbent is not None
        assert incumbent.liveness_window_s == window_s
        if ping_interval_after_connect_s is not None:
            app.state.host_ping_interval_s = lambda: ping_interval_after_connect_s
        incumbent.last_frame_monotonic -= incumbent_silent_s
        await stale.send_input(
            {
                "type": "websocket.receive",
                "text": _make_hello(
                    name="stale-host", connection_id="stale-host-socket", version="0.3.0"
                ),
            }
        )

        sent = await stale.receive_output(timeout=budget(1.0))
        assert sent["type"] == "websocket.send"
        error = decode_host_frame(sent["text"])
        assert isinstance(error, HostConnectionErrorFrame)
        assert error.stage == "duplicate_host"
        assert error.retryable is False
        assert "0.24.0" in error.error
        assert "0.3.0" in error.error
        close = await stale.receive_output(timeout=budget(1.0))
        assert close["type"] == "websocket.close"
        assert close.get("code") == 4009

        conn = registry.get(_HOST_ID)
        assert conn is not None
        assert conn.hello.connection_id == "current-host-socket"
        assert conn.retirement_reason is None
        host = store.get_host(_HOST_ID)
        assert host is not None
        assert host.name == "current-host"
        assert store.is_online(_HOST_ID)
    finally:
        await current.send_input({"type": "websocket.disconnect", "code": 1000})
        await current.wait(timeout=budget(2.0))
        stale.stop(exceptions=False)
        await asyncio.gather(stale.future, return_exceptions=True)


@pytest.mark.parametrize(
    ("offline_result", "cancellation"),
    [
        ("success", "task"),
        ("success", "scope"),
        ("failure", "task"),
        ("failure", "scope"),
        ("blocked", "task"),
        ("blocked", "scope"),
        ("diagnostics_failure", "task"),
        ("diagnostics_failure", "scope"),
        ("diagnostics_blocked", "scope"),
        ("callback_blocked", "scope"),
        ("cleanup_blocked", "scope"),
    ],
)
async def test_host_tunnel_cancel_during_connect_callback_cleans_up_workers(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cancellation: str,
    offline_result: str,
) -> None:
    from omnigent.server.routes import host_tunnel

    registry = HostRegistry()
    store = HostStore(db_uri)
    app = FastAPI()
    entered = asyncio.Event()
    cleanup_completed = asyncio.Event()
    receive_cancelled = asyncio.Event()
    real_monitoring = TunnelDiagnostics.monitoring

    @contextlib.asynccontextmanager
    async def observed_monitoring(*args, **kwargs):
        try:
            async with real_monitoring(*args, **kwargs):
                yield
        finally:
            # Observe finalization at a cancellation checkpoint, retaining the real monitor.
            await anyio.lowlevel.checkpoint()
            if offline_result == "diagnostics_blocked":
                await asyncio.Event().wait()
            cleanup_completed.set()
            if offline_result == "diagnostics_failure":
                raise RuntimeError("test diagnostics finalization failure")

    monkeypatch.setattr(TunnelDiagnostics, "monitoring", observed_monitoring)
    offline_started = threading.Event()
    offline_release = threading.Event()
    offline_finished = threading.Event()
    offline_errors: list[Exception] = []
    real_set_offline = store.set_offline
    if offline_result in {"failure", "blocked"}:

        def interrupted_offline(host_id: str, **kwargs) -> None:
            assert host_id == _HOST_ID
            if offline_result == "failure":
                raise RuntimeError("test offline persistence failure")
            offline_started.set()
            try:
                assert offline_release.wait(timeout=budget(5.0))
                real_set_offline(host_id, **kwargs)
            except Exception as exc:
                offline_errors.append(exc)
                raise
            finally:
                offline_finished.set()

        # Hold only the persistence boundary; registration and reads remain real.
        monkeypatch.setattr(store, "set_offline", interrupted_offline)
    if offline_result in {"blocked", "diagnostics_blocked", "callback_blocked", "cleanup_blocked"}:
        monkeypatch.setattr(
            host_tunnel, "_DISCONNECT_CLEANUP_TIMEOUT_S", budget(0.5), raising=False
        )
    else:
        # The blocked cases check deadlines; other cases let shielded cleanup finish.
        monkeypatch.setattr(host_tunnel, "_DISCONNECT_CLEANUP_TIMEOUT_S", math.inf)
    if offline_result == "blocked":
        # Reconnects within one timestamp tick still need protection from a stale write.
        frozen_time = now_epoch()
        monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: frozen_time)

    async def on_connect(_host_id: str, _owner: str | None) -> None:
        entered.set()
        await asyncio.Event().wait()

    disconnected: list[str] = []

    async def on_disconnect(host_id: str, _owner: str | None) -> None:
        await anyio.lowlevel.checkpoint()
        disconnected.append(host_id)
        if offline_result == "callback_blocked":
            await asyncio.Event().wait()

    app.include_router(
        create_host_tunnel_router(
            registry, store, on_host_connect=on_connect, on_host_disconnect=on_disconnect
        ),
        prefix="/v1",
    )
    cancel_scopes: list[anyio.CancelScope] = []

    async def cancellable_app(scope, receive, send):
        async def slow_receive():
            try:
                return await receive()
            except asyncio.CancelledError:
                receive_cancelled.set()
                await asyncio.Event().wait()
                raise

        with anyio.CancelScope() as cancel_scope:
            cancel_scopes.append(cancel_scope)
            await app(
                scope, slow_receive if offline_result == "cleanup_blocked" else receive, send
            )

    comm = await _connect_route(cancellable_app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    await asyncio.wait_for(entered.wait(), timeout=budget(1.0))
    helpers = [
        task
        for task in asyncio.all_tasks()
        if task.get_name()
        in {
            f"host-sender:{_HOST_ID}",
            f"host-ping:{_HOST_ID}",
            f"host-receive:{_HOST_ID}",
            f"host-heartbeat:{_HOST_ID}",
            "tunnel-diagnostics",
        }
    ]
    assert len(helpers) == 5
    replacement = None
    try:
        if cancellation == "task":
            comm.future.cancel()
        else:
            # ASGI middleware can keep cancelling at every await during teardown.
            cancel_scopes[0].cancel()
        # This wait catches a hang even when the cleanup scopes have no deadline.
        done, _ = await asyncio.wait({comm.future}, timeout=budget(2.0))
        assert done, "Host tunnel cleanup did not finish within the outer wait"
        if cancellation == "task":
            with pytest.raises(asyncio.CancelledError):
                comm.future.result()
        else:
            comm.future.result()
        assert cleanup_completed.is_set() == (offline_result != "diagnostics_blocked")
        assert disconnected == [_HOST_ID]
        assert all(task.done() for task in helpers)
        assert registry.get(_HOST_ID) is None
        if offline_result == "cleanup_blocked":
            assert receive_cancelled.is_set()
            assert "Timed out cleaning up host" in caplog.text
        persisted = HostStore(db_uri).get_host(_HOST_ID)
        assert persisted is not None
        assert persisted.status == (
            "online" if offline_result in {"failure", "blocked"} else "offline"
        )
        if offline_result == "failure":
            assert "test offline persistence failure" in caplog.text
        if offline_result == "blocked":
            assert await asyncio.to_thread(offline_started.wait, budget(2.0))
            assert not offline_release.is_set()
            assert "Timed out cleaning up host" in caplog.text
            monkeypatch.setattr(store, "set_offline", real_set_offline)
            replacement = await _connect_route(cancellable_app, _TUNNEL_PATH)
            await _send_hello_and_wait(replacement, registry, connection_id="replacement")
            assert store.is_online(_HOST_ID)
            offline_release.set()
            assert await asyncio.to_thread(offline_finished.wait, budget(2.0))
            assert not offline_errors, f"Offline worker failed: {offline_errors}"
            assert store.is_online(_HOST_ID), "A timed-out write must not retire the reconnect"
        if offline_result == "diagnostics_failure":
            assert "test diagnostics finalization failure" in caplog.text
        if offline_result == "diagnostics_blocked":
            assert "Timed out closing host" in caplog.text
        if offline_result == "callback_blocked":
            assert "on_host_disconnect callback timed out" in caplog.text
    finally:
        offline_release.set()
        if offline_started.is_set():
            assert await asyncio.to_thread(offline_finished.wait, budget(2.0))
        comm.stop(exceptions=False)
        await asyncio.gather(comm.future, return_exceptions=True)
        if replacement is not None:
            replacement.stop(exceptions=False)
            await asyncio.gather(replacement.future, return_exceptions=True)
        for task in helpers:
            task.cancel()
        await asyncio.gather(*helpers, return_exceptions=True)


async def test_host_tunnel_accepts_and_registers(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    Verify that a host connecting and sending hello appears in the
    HostRegistry.

    If the host_id is missing from online_host_ids after hello, the
    registration path in the tunnel handler is broken.
    """
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    # Host should be registered.
    assert _HOST_ID in registry.online_host_ids()
    conn = registry.get(_HOST_ID)
    assert conn is not None
    assert conn.hello.name == "test-laptop"


async def test_host_tunnel_upgrade_advertises_server_capabilities(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """Hosts learn on the upgrade, before their hello, which readiness states this server takes."""
    app, _registry, _store = host_app
    communicator = ApplicationCommunicator(app, _websocket_scope(_TUNNEL_PATH))
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))

    assert accepted["type"] == "websocket.accept"
    headers = dict(accepted.get("headers") or [])
    advertised = headers[SERVER_CAPABILITIES_HEADER.lower().encode("ascii")].decode("ascii")
    assert SERVER_CAP_TMUX_READINESS in parse_server_capabilities(advertised)
    await communicator.send_input({"type": "websocket.disconnect", "code": 1000})


@pytest.mark.parametrize("code,reason", [(1000, "done"), (1006, ""), (1012, "restart")])
async def test_host_tunnel_deregisters_on_disconnect(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    caplog: pytest.LogCaptureFixture,
    code: int,
    reason: str,
) -> None:
    """
    Verify that the host is removed from the registry on disconnect.

    If the host remains registered after disconnect, the deregister
    call in the finally block is missing.
    """
    app, registry, _store = host_app
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.host_tunnel")
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry, connection_id="host-close")
    assert registry.get(_HOST_ID) is not None

    await comm.send_input({"type": "websocket.disconnect", "code": code, "reason": reason})
    # Poll until deregistered — a fixed sleep flakes under load (the
    # disconnect handler runs deregister asynchronously and may not
    # complete within a fixed window).
    await asyncio.wait_for(_wait_deregistered(registry, _HOST_ID), timeout=budget(2.0))

    assert registry.get(_HOST_ID) is None
    await comm.wait(timeout=budget(2.0))
    (end,) = [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "host_tunnel"
        and r.attributes.get("phase") == "disconnected"
    ]
    assert end["connection_id"] == "host-close"
    assert end["close_code"] == code
    assert end["close_reason"] == reason
    assert end["retirement_reason"] is None
    assert end["ended_by"] == "host-receive"
    assert end["tunnel_side"] == "server"
    assert end["protocol_keepalive_source"] == "unavailable_from_asgi"


async def test_host_tunnel_upserts_db_on_connect(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    Verify that the host is upserted into the DB on connect.

    If get_host returns None after connect, the upsert_on_connect
    call in the tunnel handler is missing.
    """
    app, _registry, store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, _registry)

    host = store.get_host(_HOST_ID)
    assert host is not None, "Host row should exist in DB after tunnel connect"
    assert host.name == "test-laptop"
    assert host.status == "online"


async def test_host_tunnel_reports_registration_failure(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-registration server exception closes with an actionable stage."""
    app, registry, store = host_app

    def _fail_upsert(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "upsert_on_connect", _fail_upsert)
    comm = await _connect_route(app, _TUNNEL_PATH)
    await comm.send_input(
        {"type": "websocket.receive", "text": _make_hello()},
    )

    sent = await comm.receive_output(timeout=budget(1.0))
    assert sent["type"] == "websocket.send"
    error = decode_host_frame(sent["text"])
    assert error == HostConnectionErrorFrame(
        stage="registration",
        error="database unavailable",
        retryable=True,
    )
    close = await comm.receive_output(timeout=budget(1.0))
    assert close["type"] == "websocket.close"
    assert close["code"] == 4005
    assert registry.get(_HOST_ID) is None


async def test_host_tunnel_rejects_duplicate_name_without_retry(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    app, registry, store = host_app
    store.upsert_on_connect("a" * 32, "desk", "local")
    store.upsert_on_connect(_HOST_ID, "laptop", "local")
    comm = await _connect_route(app, _TUNNEL_PATH)
    await comm.send_input({"type": "websocket.receive", "text": _make_hello("desk")})

    sent = await comm.receive_output(timeout=budget(1.0))
    error = decode_host_frame(sent["text"])
    assert isinstance(error, HostConnectionErrorFrame)
    assert error.stage == "registration"
    assert error.retryable is False
    assert "already used by another host" in error.error
    close = await comm.receive_output(timeout=budget(1.0))
    assert close["type"] == "websocket.close"
    assert close["code"] == 4009
    assert registry.get(_HOST_ID) is None
    assert store.get_host(_HOST_ID).name == "laptop"


async def test_registry_failure_marks_persisted_host_offline(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after the upsert must not leave a ghost-online host row."""
    app, registry, store = host_app

    def _fail_register(*args: object, **kwargs: object) -> None:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(registry, "register", _fail_register)
    # Wait until the route accepts the socket before queueing the hello frame.
    comm = await _connect_route(app, _TUNNEL_PATH)
    await comm.send_input({"type": "websocket.receive", "text": _make_hello()})

    # Wait for registration and cleanup, then check for a missing error frame.
    await comm.wait(timeout=budget(5.0))
    sent = await comm.receive_output(timeout=budget(1.0))
    error = decode_host_frame(sent["text"])
    assert error == HostConnectionErrorFrame(
        stage="registry",
        error="registry unavailable",
        retryable=True,
    )
    host = store.get_host(_HOST_ID)
    assert host is not None
    assert host.status == "offline"


async def test_host_tunnel_refreshes_harness_readiness_without_reconnect(
    db_uri: str,
) -> None:
    """A live host readiness update must replace the stale setup warning state."""
    registry = HostRegistry()
    store = HostStore(db_uri)
    updates: list[str] = []

    async def _on_host_update(host_id: str, _owner: str | None) -> None:
        updates.append(host_id)

    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(
            registry,
            store,
            on_host_update=_on_host_update,
        ),
        prefix="/v1",
    )
    comm = await _connect_route(app, _TUNNEL_PATH)
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostHelloFrame(
                    version="0.1.0-test",
                    frame_protocol_version=1,
                    name="test-laptop",
                    configured_harnesses={"pi": False},
                )
            ),
        }
    )
    await wait_for_tunnel_registration(comm, registry, _HOST_ID)

    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostHarnessReadinessFrame(configured_harnesses={"pi": True})
            ),
        }
    )

    async def _wait_until_ready() -> None:
        while True:
            host = store.get_host(_HOST_ID)
            if (
                host is not None
                and host.configured_harnesses == {"pi": True}
                and updates == [_HOST_ID]
            ):
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait_until_ready(), timeout=budget(0.5))

    conn = registry.get(_HOST_ID)
    assert conn is not None
    assert conn.hello.configured_harnesses == {"pi": True}
    assert updates == [_HOST_ID]


async def test_host_tunnel_sets_offline_on_disconnect(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    Verify that the host is marked offline in the DB on disconnect.

    If status is still 'online' after disconnect, the set_offline
    call in the finally block is missing.
    """
    app, registry, store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    await comm.send_input({"type": "websocket.disconnect", "code": 1000})

    # Poll until status flips — avoids the fixed-sleep race that
    # causes flakes under load (set_offline runs via to_thread and
    # may not complete within a fixed 0.1 s window).
    await asyncio.wait_for(_wait_offline(store, _HOST_ID), timeout=budget(2.0))

    host = store.get_host(_HOST_ID)
    assert host is not None
    assert host.status == "offline"


async def test_host_tunnel_rejects_bad_protocol_version(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    Verify that a hello with wrong protocol version closes with 4002.

    If the tunnel accepts a mismatched version, future frame
    encoding/decoding could silently fail.
    """
    app, _registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)

    bad_hello = encode_host_frame(
        HostHelloFrame(
            version="0.1.0",
            frame_protocol_version=99,
            name="laptop",
        )
    )
    await comm.send_input(
        {"type": "websocket.receive", "text": bad_hello},
    )

    sent = await comm.receive_output(timeout=budget(1.0))
    assert sent["type"] == "websocket.send"
    error = decode_host_frame(sent["text"])
    assert isinstance(error, HostConnectionErrorFrame)
    assert error.stage == "protocol"
    assert "frame_protocol_version mismatch" in error.error
    close = await comm.receive_output(timeout=budget(1.0))
    assert close["type"] == "websocket.close"
    assert close.get("code") == 4002


async def test_host_tunnel_rejects_non_hello_first_frame(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    Verify that a non-hello frame as the first message closes
    with 4001.

    The protocol requires hello as the first frame; sending
    anything else is a client bug.
    """
    app, _registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)

    result_frame = encode_host_frame(
        HostLaunchRunnerResultFrame(
            request_id="req_1",
            status="launched",
            runner_id="runner_x",
        )
    )
    await comm.send_input(
        {"type": "websocket.receive", "text": result_frame},
    )

    sent = await comm.receive_output(timeout=budget(1.0))
    assert sent["type"] == "websocket.send"
    error = decode_host_frame(sent["text"])
    assert error == HostConnectionErrorFrame(
        stage="hello",
        error="expected host.hello frame",
        retryable=False,
    )
    close = await comm.receive_output(timeout=budget(1.0))
    assert close["type"] == "websocket.close"
    assert close.get("code") == 4001


async def test_host_tunnel_closes_silent_peer_within_handshake_bound(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An accepted peer that never sends host.hello is closed with retryable 1013."""
    monkeypatch.setattr(tunnel_handshake, "HELLO_TIMEOUT_S", 0.2)
    app, registry, store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    try:
        close = await comm.receive_output(timeout=budget(5.0))
        assert close["type"] == "websocket.close"
        assert close.get("code") == 1013
        assert registry.get(_HOST_ID) is None
        assert await asyncio.to_thread(store.get_host, _HOST_ID) is None
        await asyncio.wait_for(comm.future, budget(1.0))
    finally:
        comm.stop(exceptions=False)
        await asyncio.gather(comm.future, return_exceptions=True)


async def test_host_tunnel_routes_launch_result_to_future(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    Verify that a launch_runner_result frame resolves the pending
    future on the HostConnection.

    This is the mechanism by which POST /v1/hosts/{id}/runners
    awaits the host's response. If the future doesn't resolve,
    the launch endpoint would time out.
    """
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    conn = registry.get(_HOST_ID)
    assert conn is not None

    # Simulate the server creating a pending launch future
    # (this is what the REST endpoint would do).
    loop = asyncio.get_event_loop()
    future: asyncio.Future[dict[str, str | None]] = loop.create_future()
    conn.pending_launches["req_test"] = future

    # Host sends the result.
    result_frame = encode_host_frame(
        HostLaunchRunnerResultFrame(
            request_id="req_test",
            status="launched",
            runner_id="runner_token_xyz",
        )
    )
    await comm.send_input(
        {"type": "websocket.receive", "text": result_frame},
    )

    # Future should resolve within a short time.
    result = await asyncio.wait_for(future, timeout=budget(2.0))
    assert result["status"] == "launched"
    assert result["runner_id"] == "runner_token_xyz"
    assert result["error"] is None


async def test_host_tunnel_reassembles_chunked_import_session(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verify that an import session sliced into chunk frames lands on the
    pending import queue as one whole session, identical to the payload a
    single ``host.import_local_session`` frame would deliver.
    """
    monkeypatch.setattr("omnigent.host.frames.IMPORT_SESSION_CHUNK_CHARS", 64)

    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    conn = registry.get(_HOST_ID)
    assert conn is not None
    queue: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    conn.pending_import_local["req_chunked"] = queue

    session = HostImportedLocalSession(
        external_session_id="s_giant",
        workspace="/repo",
        items=[{"type": "message", "response_id": "r1", "data": {"text": "x" * 400}}],
        title="giant",
        source="claude",
        archived=True,
    )
    texts = list(encode_import_local_session_frames("req_chunked", 1, session, allow_chunks=True))
    assert len(texts) > 1  # actually exercised the chunk path
    for text in texts:
        await comm.send_input({"type": "websocket.receive", "text": text})

    received = [await asyncio.wait_for(queue.get(), timeout=2.0) for _ in range(len(texts) + 1)]
    kind, payload = next(entry for entry in received if entry[0] == "session")
    assert kind == "session"
    assert payload["external_session_id"] == "s_giant"
    assert payload["items"] == session.items
    assert payload["archived"] is True
    assert payload["total"] == 1


async def test_host_tunnel_counts_corrupt_chunked_session_as_failed(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    Verify that a corrupt chunk sequence yields a session payload the import
    loop counts as failed (no ``external_session_id``) instead of stalling or
    killing the stream.
    """
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    conn = registry.get(_HOST_ID)
    assert conn is not None
    queue: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    conn.pending_import_local["req_corrupt"] = queue

    # A final slice arriving with a sequence gap can never reassemble.
    frame = encode_host_frame(
        HostImportLocalSessionChunkFrame(
            request_id="req_corrupt", total=1, seq=5, last=True, data="{}"
        )
    )
    await comm.send_input({"type": "websocket.receive", "text": frame})

    assert (await asyncio.wait_for(queue.get(), timeout=2.0))[0] == "progress"
    kind, payload = await asyncio.wait_for(queue.get(), timeout=2.0)
    assert kind == "session"
    assert "external_session_id" not in payload
    assert payload["total"] == 1


async def test_host_tunnel_counts_incomplete_chunked_session_as_failed(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """A done frame cannot silently discard a session missing its final slice."""
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    conn = registry.get(_HOST_ID)
    assert conn is not None
    queue: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    conn.pending_import_local["req_incomplete"] = queue

    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostImportLocalSessionChunkFrame(
                    request_id="req_incomplete", total=1, seq=0, last=False, data="{"
                )
            ),
        }
    )
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostImportLocalDoneFrame(request_id="req_incomplete", status="ok")
            ),
        }
    )

    received = [await asyncio.wait_for(queue.get(), timeout=2.0) for _ in range(3)]
    assert [kind for kind, _payload in received] == ["progress", "session", "done"]
    assert "external_session_id" not in received[1][1]


async def test_host_tunnel_caps_aggregate_chunk_reassembly_memory(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-request chunk buffers share one connection-level memory cap."""
    monkeypatch.setattr(
        "omnigent.server.routes.host_tunnel.IMPORT_SESSION_MAX_CONNECTION_REASSEMBLED_CHARS", 10
    )
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)

    conn = registry.get(_HOST_ID)
    assert conn is not None
    first: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    second: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    conn.pending_import_local.update({"req_first": first, "req_second": second})

    # An unsolicited request must not allocate any chunk buffer. If it did,
    # the first legitimate 6-character chunk below would exceed the 10-char cap.
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostImportLocalSessionChunkFrame(
                    request_id="req_unknown",
                    total=1,
                    seq=0,
                    last=False,
                    data="x" * 6,
                )
            ),
        }
    )

    for request_id in ("req_first", "req_second"):
        await comm.send_input(
            {
                "type": "websocket.receive",
                "text": encode_host_frame(
                    HostImportLocalSessionChunkFrame(
                        request_id=request_id,
                        total=1,
                        seq=0,
                        last=False,
                        data="x" * 6,
                    )
                ),
            }
        )

    assert (await asyncio.wait_for(first.get(), timeout=2.0))[0] == "progress"
    assert (await asyncio.wait_for(second.get(), timeout=2.0))[0] == "progress"
    kind, payload = await asyncio.wait_for(second.get(), timeout=2.0)
    assert kind == "session"
    assert "external_session_id" not in payload


def _chunked_session(external_session_id: str, payload: str) -> HostImportedLocalSession:
    """A one-item session whose chunk count is driven by *payload*."""
    return HostImportedLocalSession(
        external_session_id=external_session_id,
        workspace="/repo",
        items=[{"type": "message", "response_id": "r1", "data": {"text": payload}}],
        title=external_session_id,
        source="claude",
    )


async def _pending_import_queue(
    host_app: tuple[FastAPI, HostRegistry, HostStore], request_id: str
) -> tuple[ApplicationCommunicator, asyncio.Queue[tuple[str, dict[str, object]]]]:
    """Connect a host and register one pending import request on it."""
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    conn = registry.get(_HOST_ID)
    assert conn is not None
    queue: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    conn.pending_import_local[request_id] = queue
    return comm, queue


async def test_host_tunnel_imports_session_after_truncated_chunked_session(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session cut off before its final slice fails alone; the next one still imports."""
    monkeypatch.setattr("omnigent.host.frames.IMPORT_SESSION_CHUNK_CHARS", 64)
    comm, queue = await _pending_import_queue(host_app, "req_cut")

    cut = list(
        encode_import_local_session_frames(
            "req_cut", 2, _chunked_session("s_cut", "x" * 400), allow_chunks=True
        )
    )
    whole_session = _chunked_session("s_whole", "y" * 200)
    whole = list(
        encode_import_local_session_frames("req_cut", 2, whole_session, allow_chunks=True)
    )
    assert len(cut) > 2 and len(whole) > 1
    # The host moved on to the next session without ever sending s_cut's final slice.
    sent = [*cut[:-1], *whole]
    for text in sent:
        await comm.send_input({"type": "websocket.receive", "text": text})

    received = [await asyncio.wait_for(queue.get(), timeout=2.0) for _ in range(len(sent) + 2)]
    sessions = [payload for kind, payload in received if kind == "session"]
    assert [payload.get("external_session_id") for payload in sessions] == [None, "s_whole"]
    assert sessions[1]["items"] == whole_session.items


async def test_host_tunnel_imports_session_after_over_cap_chunked_session(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session rejected for size is counted once, its leftovers skipped, and the next imports."""
    monkeypatch.setattr("omnigent.host.frames.IMPORT_SESSION_CHUNK_CHARS", 64)
    monkeypatch.setattr(
        "omnigent.server.routes.host_tunnel.IMPORT_SESSION_MAX_CONNECTION_REASSEMBLED_CHARS", 300
    )
    comm, queue = await _pending_import_queue(host_app, "req_cap")

    big = list(
        encode_import_local_session_frames(
            "req_cap", 2, _chunked_session("s_big", "x" * 400), allow_chunks=True
        )
    )
    small_session = _chunked_session("s_small", "ok")
    small = list(
        encode_import_local_session_frames("req_cap", 2, small_session, allow_chunks=True)
    )
    assert len(big) > 6 and len(small) > 1
    # s_big blows the cap partway through and is cut off before its final slice.
    sent = [*big[:-2], *small]
    for text in sent:
        await comm.send_input({"type": "websocket.receive", "text": text})

    received = [await asyncio.wait_for(queue.get(), timeout=2.0) for _ in range(len(sent) + 2)]
    sessions = [payload for kind, payload in received if kind == "session"]
    assert [payload.get("external_session_id") for payload in sessions] == [None, "s_small"]
    assert sessions[1]["items"] == small_session.items


# ── Cross-owner re-registration rejection ───────────────────


class _FixedAuthProvider(AuthProvider):
    """Auth provider that resolves every request to one fixed user.

    :param user_id: The user id ``get_user_id`` always returns.
    """

    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    def get_user_id(self, request: object) -> str:
        """Return the fixed user id regardless of the request."""
        del request
        return self._user_id


def _owned_app(
    db_uri: str,
    *,
    authed_user: str,
) -> tuple[FastAPI, HostRegistry, HostStore]:
    """Build a host-tunnel app whose auth resolves to ``authed_user``.

    Wires a multi-user posture (``local_single_user=False``), so the
    host-hijack boundary that the cross-owner check enforces is active.

    :param db_uri: SQLite URI from the shared fixture.
    :param authed_user: Identity the connecting peer authenticates as.
    :returns: Tuple of (app, host_registry, host_store).
    """
    registry = HostRegistry()
    store = HostStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(
            registry,
            store,
            auth_provider=_FixedAuthProvider(authed_user),
            local_single_user=False,
        ),
        prefix="/v1",
    )
    return app, registry, store


async def test_cross_owner_refused_with_409_before_accept(db_uri: str) -> None:
    """A host_id owned by another user is refused with HTTP 409 pre-accept.

    Reproduces the stranded-host trap: a machine first registered under
    one identity (e.g. the single-user ``local`` owner) and later dialing
    in under a different account must NOT silently complete the handshake
    and then have its registration dropped by the host_id UNIQUE
    collision. The server detects the conflict before ``accept()`` and
    answers the upgrade with a 409 denial response, so the host can
    surface a specific, actionable error instead of looping.
    """
    app, registry, store = _owned_app(db_uri, authed_user="bob@example.com")
    # The host_id is already owned by someone else.
    store.upsert_on_connect(host_id=_HOST_ID, name="alices-laptop", user_id="alice@example.com")

    scope = _websocket_scope(_TUNNEL_PATH)
    # Advertise the denial-response extension, as uvicorn does in prod.
    scope["extensions"] = {"websocket.http.response": {}}
    comm = ApplicationCommunicator(app, scope)
    await comm.send_input({"type": "websocket.connect"})

    start = await comm.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert start["type"] == "websocket.http.response.start"
    assert start["status"] == 409
    body = await comm.receive_output(timeout=budget(1.0))
    assert body["type"] == "websocket.http.response.body"
    assert b"already registered to a different account" in body["body"]

    # Bob never registered, and Alice's row is untouched (no cross-user
    # takeover, and her host was not flipped offline).
    assert registry.get(_HOST_ID) is None
    host = store.get_host(_HOST_ID)
    assert host is not None
    assert host.user_id == "alice@example.com"
    assert host.status == "online"


async def test_cross_owner_refused_with_close_when_no_denial_extension(db_uri: str) -> None:
    """Without the denial-response extension, the refusal falls back to a close.

    The ASGI server may not advertise ``websocket.http.response``; the
    rejection must still land (as a pre-accept close → 403 on the client),
    just with the less specific message.
    """
    app, registry, store = _owned_app(db_uri, authed_user="bob@example.com")
    store.upsert_on_connect(host_id=_HOST_ID, name="alices-laptop", user_id="alice@example.com")

    # No "extensions" key in the scope → fallback path.
    comm = ApplicationCommunicator(app, _websocket_scope(_TUNNEL_PATH))
    await comm.send_input({"type": "websocket.connect"})

    closed = await comm.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert closed["type"] == "websocket.close"
    assert closed["code"] == 4009
    assert registry.get(_HOST_ID) is None


async def test_same_owner_reconnect_still_accepts(db_uri: str) -> None:
    """The cross-owner guard does not block a legitimate same-owner reconnect.

    A host owned by Bob that reconnects as Bob must accept and register —
    otherwise the new check would break normal reconnection.
    """
    app, registry, store = _owned_app(db_uri, authed_user="bob@example.com")
    store.upsert_on_connect(host_id=_HOST_ID, name="bobs-laptop", user_id="bob@example.com")

    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry, name="bobs-laptop")

    assert _HOST_ID in registry.online_host_ids()
    host = store.get_host(_HOST_ID)
    assert host is not None
    assert host.user_id == "bob@example.com"
    assert host.status == "online"

    await comm.send_input({"type": "websocket.disconnect", "code": 1000})


async def test_malformed_host_id_refused_with_400_before_accept(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """A non-UUID host_id is refused with HTTP 400 + body, not a bare close.

    Regression for the customer case where a host dialed in with a
    human-readable id (``superagent-databricks-host``). A pre-accept bare
    close reaches the client as an opaque 403 with an empty body,
    indistinguishable from an auth failure; a 400 denial response naming
    the cause lets the host surface an actionable error.
    """
    app, registry, _store = host_app
    scope = _websocket_scope("/v1/hosts/superagent-databricks-host/tunnel")
    # Advertise the denial-response extension, as uvicorn does in prod.
    scope["extensions"] = {"websocket.http.response": {}}
    comm = ApplicationCommunicator(app, scope)
    await comm.send_input({"type": "websocket.connect"})

    start = await comm.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert start["type"] == "websocket.http.response.start"
    assert start["status"] == 400
    body = await comm.receive_output(timeout=budget(1.0))
    assert body["type"] == "websocket.http.response.body"
    assert b"UUID" in body["body"]
    assert registry.get("superagent-databricks-host") is None


async def test_malformed_host_id_refused_with_close_when_no_denial_extension(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """Without the denial-response extension, the refusal falls back to a close."""
    app, registry, _store = host_app
    comm = ApplicationCommunicator(app, _websocket_scope("/v1/hosts/not-a-uuid/tunnel"))
    await comm.send_input({"type": "websocket.connect"})

    closed = await comm.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert closed["type"] == "websocket.close"
    assert closed["code"] == 4009
    assert registry.get("not-a-uuid") is None


# ── Managed-host launch-token auth ──────────────────────────


def _managed_scope(path: str, token: str) -> dict[str, object]:
    """Build a WebSocket scope carrying a managed-host launch token.

    :param path: WebSocket path, e.g. ``"/v1/hosts/5d23e459b50e20479abf5d3fa8e2f936/tunnel"``.
    :param token: Raw launch token for the managed-host header.
    :returns: ASGI WebSocket scope with the token header set.
    """
    scope = _websocket_scope(path)
    scope["headers"] = [(b"x-omnigent-host-token", token.encode("ascii"))]
    return scope


def _register_managed(
    store: HostStore,
    *,
    host_id: str,
    token: str,
    expires_in_s: int = 3600,
) -> None:
    """Pre-register a managed host credential for tunnel tests.

    Mirrors what the managed-launch orchestration does before the
    sandbox host dials in: an offline hosts row carrying the token
    digest.

    :param store: Host store to register into.
    :param host_id: Host id the token is scoped to.
    :param token: Raw launch token.
    :param expires_in_s: Seconds until token expiry (negative =
        already expired).
    """
    store.register_managed_host(
        host_id=host_id,
        name=f"managed-{host_id}",
        user_id="alice@example.com",
        token=token,
        provider="modal",
        sandbox_id="sb-tunnel-1",
        token_expires_at=now_epoch() + expires_in_s,
    )


async def test_managed_token_authenticates_as_record_owner(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """
    A valid launch token connects the host and flips its pre-registered
    row online under the RECORD's owner.

    The connecting sandbox presents no user credentials at all — if
    the host row's owner is anything but the token record's owner, the
    managed host would act for the wrong user (W4-class identity bug).
    """
    app, registry, store = host_app
    _register_managed(store, host_id=_HOST_ID, token="tunnel-token-ok")

    communicator = ApplicationCommunicator(app, _managed_scope(_TUNNEL_PATH, "tunnel-token-ok"))
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert accepted["type"] == "websocket.accept"

    await _send_hello_and_wait(communicator, registry, name=f"managed-{_HOST_ID}")

    host = store.get_host(_HOST_ID)
    assert host is not None
    assert host.user_id == "alice@example.com"
    assert host.status == "online"
    # The managed binding survives the connect upsert.
    assert host.sandbox_id == "sb-tunnel-1"


async def test_managed_heartbeat_renews_only_when_due_and_retries_failure(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routine heartbeats skip renewal, and a failed renewal remains due."""
    import omnigent.server.routes.host_tunnel as tunnel_mod

    # The write cap spaces writes by the default interval; shrink it so these
    # back-to-back requests each write at once.
    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.02)
    clock = 100.0
    monkeypatch.setattr(tunnel_mod, "monotonic", lambda: clock)
    monkeypatch.setattr(tunnel_mod, "now_epoch", lambda: int(clock))
    requested = asyncio.Event()
    completed: asyncio.Queue[tuple[str | None, int | None]] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    store = HostStore(db_uri)
    fail = False

    def heartbeat(
        host_id: str,
        *,
        managed_token: str | None,
        token_ttl_s: int | None,
        observed_at: int,
        cancelled: Callable[[], bool],
    ) -> None:
        assert host_id == _HOST_ID
        assert observed_at == int(clock)
        assert not cancelled()
        try:
            if fail:
                raise RuntimeError("temporary renewal failure")
        finally:
            loop.call_soon_threadsafe(completed.put_nowait, (managed_token, token_ttl_s))

    monkeypatch.setattr(store, "heartbeat", heartbeat)
    task = asyncio.create_task(
        tunnel_mod._heartbeat_loop(
            requested, host_id=_HOST_ID, host_store=store, managed_token="token", token_ttl_s=600
        )
    )
    try:
        for clock, fail, expected_ttl in [
            (100, False, 600),
            (100, False, None),
            (399, False, None),
            (400, True, 600),
            (400, False, 600),
            (699, False, None),
            (700, False, 600),
        ]:
            requested.set()
            assert await asyncio.wait_for(completed.get(), timeout=budget(1.0)) == (
                "token",
                expected_ttl,
            )
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize(
    ("provider", "launcher_provider"),
    [
        (None, "modal"),
        (None, "daytona"),
        (None, None),
        (None, "broken"),
        ("modal", "modal"),
        ("daytona", "daytona"),
    ],
)
async def test_managed_heartbeat_renews_token_for_reconnect(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    provider: str | None,
    launcher_provider: str | None,
) -> None:
    """An authenticated live tunnel keeps its token usable beyond launch expiry."""
    import omnigent.server.routes.host_tunnel as tunnel_mod
    import omnigent.stores.host_store as store_mod

    monkeypatch.setattr(tunnel_mod, "PING_INTERVAL_S", 0.02)
    monkeypatch.setattr(tunnel_mod, "PING_MISS_THRESHOLD", 100_000)
    elapsed = 0.0
    monkeypatch.setattr(tunnel_mod, "monotonic", lambda: elapsed)
    token_ttl_s = 600
    launcher = FakeSandboxLauncher()
    monkeypatch.setattr(launcher, "provider", launcher_provider)

    def launcher_factory() -> FakeSandboxLauncher:
        if launcher_provider is None:
            raise HTTPException(status_code=400, detail="provider unavailable")
        if launcher_provider == "broken":
            raise ValueError("invalid launcher configuration")
        return launcher

    server_url = "https://managed-test.example.com"
    if provider is None:
        deployment = ManagedSandboxDeployment.single(
            ManagedSandboxConfig(
                server_url=server_url,
                launcher_factory=launcher_factory,
                token_ttl_s=token_ttl_s,
            )
        )
    else:
        providers: list[dict[str, object]] = [{"provider": "daytona"}]
        if provider == "modal":
            providers.append({"provider": "modal", "token_ttl_s": token_ttl_s})
        deployment = parse_sandbox_config(
            {"server_url": server_url, "token_ttl_s": 1200, "providers": providers}
        )
        assert deployment is not None
    registry, store = HostRegistry(), HostStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(registry, store, sandbox_config=deployment), prefix="/v1"
    )
    token = "long-lived-sandbox-token"
    should_renew = provider == "modal" or (provider is None and launcher_provider == "modal")
    _register_managed(store, host_id=_HOST_ID, token=token)
    communicator = ApplicationCommunicator(app, _managed_scope(_TUNNEL_PATH, token))
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert accepted["type"] == "websocket.accept"
    await _send_hello_and_wait(communicator, registry)
    try:
        # Advance past every expiry the initial connection could have issued.
        renewed_at = now_epoch() + 7 * 24 * 3600
        elapsed += 7 * 24 * 3600
        monkeypatch.setattr(store_mod, "now_epoch", lambda: renewed_at)
        monkeypatch.setattr(tunnel_mod, "now_epoch", lambda: renewed_at)
        await _wait_updated_at_at_least(store, _HOST_ID, renewed_at)
        if should_renew:
            await poll_until_async(
                lambda: store.resolve_launch_token(_HOST_ID, token) is not None,
                timeout_s=budget(1.0),
            )
        assert (store.resolve_launch_token(_HOST_ID, token) is not None) == should_renew
        with Session(get_or_create_engine(db_uri)) as session:
            row = session.execute(select(SqlHost).where(SqlHost.host_id == _HOST_ID)).scalar_one()
            assert row.token_expires_at is not None
            if should_renew:
                assert row.token_expires_at == renewed_at + token_ttl_s
            else:
                assert row.token_expires_at < renewed_at
    finally:
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=budget(2.0))

    reconnected = ApplicationCommunicator(app, _managed_scope(_TUNNEL_PATH, token))
    await reconnected.send_input({"type": "websocket.connect"})
    response = await reconnected.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    if not should_renew:
        assert response["type"] == "websocket.close"
        assert response["code"] == 4004
        await reconnected.wait(timeout=budget(2.0))
        return
    assert response["type"] == "websocket.accept"
    try:
        await _send_hello_and_wait(reconnected, registry)
        assert store.is_online(_HOST_ID)
    finally:
        await reconnected.send_input({"type": "websocket.disconnect", "code": 1000})
        await reconnected.wait(timeout=budget(2.0))


async def test_managed_token_is_revalidated_after_websocket_accept(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """Detaching after handshake auth still blocks final host registration."""
    app, registry, store = host_app
    _register_managed(store, host_id=_HOST_ID, token="tunnel-token-race")
    registered = store.get_host(_HOST_ID)
    assert registered is not None

    communicator = ApplicationCommunicator(app, _managed_scope(_TUNNEL_PATH, "tunnel-token-race"))
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert accepted["type"] == "websocket.accept"

    assert store.detach_stale_managed_sandbox(
        _HOST_ID,
        sandbox_id="sb-tunnel-1",
        expected_updated_at=registered.updated_at,
    )
    await communicator.send_input(
        {"type": "websocket.receive", "text": _make_hello(name=f"managed-{_HOST_ID}")},
    )
    response = await communicator.receive_output(timeout=budget(1.0))
    if response["type"] == "websocket.send":
        response = await communicator.receive_output(timeout=budget(1.0))
    assert response["type"] == "websocket.close"
    assert registry.get(_HOST_ID) is None
    detached = store.get_host(_HOST_ID)
    assert detached is not None
    assert detached.status == "offline"
    assert detached.sandbox_id is None
    assert detached.terminating_sandbox_id == "sb-tunnel-1"


@pytest.mark.parametrize(
    ("record_host_id", "token", "presented_token", "expires_in_s"),
    [
        # Unknown token: no credential registered at all. Also covers
        # the junk-header fail-closed case — a stray token header must
        # never downgrade into the anonymous/local auth path.
        (None, None, "no-such-token", 3600),
        # Token scoped to a DIFFERENT host id than the path.
        ("33fc174daced5821a9bfb975aa99b086", "tunnel-token-scoped", "tunnel-token-scoped", 3600),
        # Expired token.
        (_HOST_ID, "tunnel-token-expired", "tunnel-token-expired", -1),
    ],
)
async def test_invalid_managed_token_refused_before_accept(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
    record_host_id: str | None,
    token: str | None,
    presented_token: str,
    expires_in_s: int,
) -> None:
    """
    Unknown / wrong-host / expired tokens are refused with 4004 BEFORE
    the WS handshake completes (no acceptance oracle). The
    wrong-host case is the capability scoping: a leaked token must not
    register hosts other than the one it was minted for.
    """
    app, registry, store = host_app
    if record_host_id is not None and token is not None:
        _register_managed(
            store,
            host_id=record_host_id,
            token=token,
            expires_in_s=expires_in_s,
        )

    communicator = ApplicationCommunicator(app, _managed_scope(_TUNNEL_PATH, presented_token))
    await communicator.send_input({"type": "websocket.connect"})
    closed = await communicator.receive_output(timeout=budget(_HANDSHAKE_BUDGET_S))
    assert closed["type"] == "websocket.close"
    assert closed["code"] == 4004
    # Nothing registered on this replica, and the target host never
    # came online. (The expired case pre-registers an OFFLINE row for
    # _HOST_ID — that row existing is fine; it must just stay offline.)
    assert registry.get(_HOST_ID) is None
    host = store.get_host(_HOST_ID)
    assert host is None or host.status == "offline"


class _FakeSenderWebSocket:
    """Minimal ``send_text`` stand-in for ``_sender_loop`` unit tests.

    :param raises: Exception ``send_text`` raises, or ``None`` to
        record the frame instead.
    :param application_state: Post-raise state, mimicking Starlette's
        synchronous state flip when a concurrent close wins the race.
    :param client_state: Receive-side state; ``DISCONNECTED`` once the
        peer's close was received.
    """

    def __init__(
        self,
        *,
        raises: Exception | None = None,
        application_state: object = None,
        client_state: object = None,
    ) -> None:
        from starlette.websockets import WebSocketState

        self._raises = raises
        self.application_state = (
            application_state if application_state is not None else WebSocketState.CONNECTED
        )
        self.client_state = client_state if client_state is not None else WebSocketState.CONNECTED
        self.sent: list[str] = []

    async def send_text(self, data: str) -> None:
        if self._raises is not None:
            raise self._raises
        self.sent.append(data)


async def test_host_sender_loop_swallows_send_after_close_race() -> None:
    """A send racing a concurrent close (socket already DISCONNECTED)
    ends the sender loop quietly instead of raising into the route."""
    from types import SimpleNamespace

    from starlette.websockets import WebSocketState

    from omnigent.server.routes import host_tunnel

    ws = _FakeSenderWebSocket(
        raises=RuntimeError('Cannot call "send" once a close message has been sent.'),
        application_state=WebSocketState.DISCONNECTED,
    )
    conn = SimpleNamespace(
        host_id=_HOST_ID, outbound_queue=asyncio.Queue(), diagnostics=TunnelDiagnostics()
    )
    conn.outbound_queue.put_nowait(OutboundFrame("frame", queued_at=time.monotonic()))
    await host_tunnel._sender_loop(ws, conn)  # returns without raising


async def test_host_sender_loop_ends_quietly_when_the_peer_close_was_received() -> None:
    """uvicorn rejects a send once the peer's close was received, even though
    the server never sent its own close; the receive helper owns that disconnect."""
    from types import SimpleNamespace

    from starlette.websockets import WebSocketState

    from omnigent.server.routes import host_tunnel

    ws = _FakeSenderWebSocket(
        raises=RuntimeError(
            "Unexpected ASGI message 'websocket.send', after sending "
            "'websocket.close' or response already completed."
        ),
        application_state=WebSocketState.CONNECTED,
        client_state=WebSocketState.DISCONNECTED,
    )
    conn = SimpleNamespace(
        host_id=_HOST_ID, outbound_queue=asyncio.Queue(), diagnostics=TunnelDiagnostics()
    )
    conn.outbound_queue.put_nowait(OutboundFrame("frame", queued_at=time.monotonic()))
    await host_tunnel._sender_loop(ws, conn)  # returns without raising
    assert conn.sender_end_reason == "send_after_close"


async def test_host_sender_loop_reraises_send_failure_while_connected() -> None:
    """The same RuntimeError while the socket is still CONNECTED is a
    real error and must propagate to the route's error-logging path."""
    from types import SimpleNamespace

    from starlette.websockets import WebSocketState

    from omnigent.server.routes import host_tunnel

    ws = _FakeSenderWebSocket(
        raises=RuntimeError('Cannot call "send" once a close message has been sent.'),
        application_state=WebSocketState.CONNECTED,
    )
    conn = SimpleNamespace(
        host_id=_HOST_ID, outbound_queue=asyncio.Queue(), diagnostics=TunnelDiagnostics()
    )
    conn.outbound_queue.put_nowait(OutboundFrame("frame", queued_at=time.monotonic()))
    with pytest.raises(RuntimeError):
        await host_tunnel._sender_loop(ws, conn)


@pytest.fixture
async def startup_app(db_uri):
    import httpx
    from fastapi.responses import JSONResponse

    from omnigent.errors import OmnigentError
    from omnigent.host.frames import CAP_HARNESS_STARTUP
    from omnigent.server.routes.harness_startup import create_harness_startup_router

    app, registry, store = _owned_app(db_uri, authed_user="owner")
    auth = _FixedAuthProvider("owner")
    app.include_router(
        create_harness_startup_router(registry, store, auth_provider=auth), prefix="/v1"
    )

    @app.exception_handler(OmnigentError)
    async def error_handler(request, exc):
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    peer = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(peer, registry)
    conn = registry.get(_HOST_ID)
    conn.hello.capabilities.append(CAP_HARNESS_STARTUP)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, peer, registry, conn, auth
    finally:
        if not peer.future.done():
            await peer.send_input({"type": "websocket.disconnect", "code": 1000})
        await peer.wait(timeout=budget(2.0))


@pytest.mark.parametrize(
    "user,harness,state,status",
    [
        (None, "claude-native", "online", 401),
        ("stranger", "claude-native", "online", 403),
        ("owner", "claude-native", "offline", 409),
        ("owner", "claude-native", "old", 501),
        ("owner", "claude-native", "unknown", 404),
        ("owner", "pi-native", "online", 404),
        ("owner", "antigravity-native", "online", 404),
        ("owner", "opencode-native", "online", 404),
    ],
)
async def test_startup_gates_before_dispatch(
    startup_app, monkeypatch, user, harness, state, status
):
    client, peer, registry, conn, auth = startup_app
    monkeypatch.setattr(auth, "get_user_id", lambda request: user)
    host_id = _HOST_ID
    if state == "old":
        conn.hello.capabilities.clear()
    elif state == "offline":
        registry.deregister(_HOST_ID)
    elif state == "unknown":
        host_id = "0000000000000000000000000000beef"
    response = await client.get(f"/v1/hosts/{host_id}/harnesses/{harness}/startup")
    assert response.status_code == status
    assert not conn.pending_harness_startup
    if state != "offline":
        assert await peer.receive_nothing(timeout=0.01)


@pytest.mark.parametrize(
    "reply,status",
    [
        ({"extra": "SECRET"}, 200),
        ({"arg_count": "4"}, 502),
        ({"arg_count": -3}, 502),
        ({"arg_count": True}, 502),
        ({"args": "--model opus"}, 502),
        ({"args": ["--model", 5]}, 502),
        ({"configured_command": 5}, 502),
        ({"configured_args": ["--model", 5]}, 502),
        ({"environment": {"inherit": "true", "variables": {}, "unset": []}}, 502),
        ({"environment": {"inherit": True, "variables": {"TOKEN": 5}, "unset": []}}, 502),
        ({"environment": {"inherit": True, "variables": {}, "unset": [5]}}, 502),
        ("old", 200),
        ({"command": 5}, 502),
        ({"resolved_path": []}, 502),
        ({"command_source": "unknown"}, 502),
        (None, 502),
        ("disconnect", 502),
        ("replace", 502),
        ("timeout", 504),
    ],
)
async def test_startup_http_through_real_tunnel(startup_app, monkeypatch, reply, status):
    import json

    from omnigent.host.frames import HostHarnessStartupFrame

    client, peer, registry, conn, _ = startup_app
    if reply == "timeout":
        monkeypatch.setattr("omnigent.server.routes.harness_startup._STARTUP_TIMEOUT_S", 0.05)
    task = asyncio.create_task(client.get(f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/startup"))
    outbound = await peer.receive_output(timeout=budget(2.0))
    frame = decode_host_frame(outbound["text"])
    assert isinstance(frame, HostHarnessStartupFrame) and frame.harness == "claude-native"
    expected = {
        "command": "claude",
        "resolved_path": None,
        "command_source": "default",
        "arg_count": 2,
        "args": ["--model", "opus"],
        "configured_command": "env",
        "configured_args": ["TOKEN=visible-value", "claude", "--model", "opus"],
        "environment": {"inherit": True, "variables": {"TOKEN": "visible-value"}, "unset": []},
    }
    if reply == "disconnect":
        await peer.send_input({"type": "websocket.disconnect", "code": 1000})
    elif reply == "replace":
        registry.register(_HOST_ID, conn.ws, conn.hello, owner="owner")
    elif reply != "timeout":
        if reply == "old":
            payload = {
                key: value
                for key, value in expected.items()
                if key not in ("configured_command", "configured_args", "environment")
            }
            expected.update(configured_command=None, configured_args=None, environment=None)
        else:
            payload = {**expected, **reply} if isinstance(reply, dict) else reply
        await peer.send_input(
            {
                "type": "websocket.receive",
                "text": json.dumps(
                    {
                        "kind": "host.harness_startup_result",
                        "request_id": frame.request_id,
                        "startup": payload,
                    }
                ),
            }
        )
    response = await asyncio.wait_for(task, timeout=budget(2.0))
    assert response.status_code == status
    if status == 200:
        assert response.json() == expected
    assert "SECRET" not in response.text
    assert not conn.pending_harness_startup


async def test_host_tunnel_routes_plugins_result_to_future(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """A plugins_result resolves only its own pending request, and drops it."""
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    conn = registry.get(_HOST_ID)
    assert conn is not None

    loop = asyncio.get_event_loop()
    mine: asyncio.Future[HostPluginsResultFrame] = loop.create_future()
    other: asyncio.Future[HostPluginsResultFrame] = loop.create_future()
    conn.pending_plugins["req_mine"] = mine
    conn.pending_plugins["req_other"] = other

    result = HostPluginsResultFrame(
        request_id="req_mine", status="ok", plugins=[{"name": "hooks"}]
    )
    await comm.send_input({"type": "websocket.receive", "text": encode_host_frame(result)})

    resolved = await asyncio.wait_for(mine, timeout=budget(2.0))
    assert resolved.plugins == [{"name": "hooks"}]
    assert not other.done()
    assert list(conn.pending_plugins) == ["req_other"]


async def test_host_tunnel_routes_skill_content_result_to_future(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """A skill_content_result resolves only its own pending request, and drops it."""
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    conn = registry.get(_HOST_ID)
    assert conn is not None

    loop = asyncio.get_event_loop()
    mine: asyncio.Future[HostSkillContentResultFrame] = loop.create_future()
    other: asyncio.Future[HostSkillContentResultFrame] = loop.create_future()
    conn.pending_skill_content["req_mine"] = mine
    conn.pending_skill_content["req_other"] = other

    skill = {"name": "review", "description": "", "content": "Body", "truncated": False}
    result = HostSkillContentResultFrame(request_id="req_mine", status="ok", skill=skill)
    await comm.send_input({"type": "websocket.receive", "text": encode_host_frame(result)})

    resolved = await asyncio.wait_for(mine, timeout=budget(2.0))
    assert (resolved.status, resolved.skill and resolved.skill["name"]) == (
        "ok",
        "review",
    )
    assert not other.done()
    assert list(conn.pending_skill_content) == ["req_other"]


@pytest.mark.parametrize("invalid", [{"content": 5}, {"truncated": "no"}, {"name": None}])
async def test_malformed_skill_content_reply_returns_502(
    host_app: tuple[FastAPI, HostRegistry, HostStore], invalid: dict[str, object]
) -> None:
    import json

    import httpx

    app, registry, store = host_app
    app.include_router(create_skill_content_router(registry, store), prefix="/v1")
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    conn = registry.get(_HOST_ID)
    assert conn is not None
    conn.hello.capabilities.append(CAP_SKILL_CONTENT)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/skills/review")
        )
        sent = await comm.receive_output(timeout=budget(2.0))
        request = decode_host_frame(sent["text"])
        assert isinstance(request, HostSkillContentFrame)
        await comm.send_input(
            {
                "type": "websocket.receive",
                "text": json.dumps(
                    {
                        "kind": "host.skill_content_result",
                        "request_id": request.request_id,
                        "status": "ok",
                        "skill": {
                            "name": "review",
                            "description": "",
                            "content": "body",
                            "truncated": False,
                            **invalid,
                        },
                    }
                ),
            }
        )
        response = await asyncio.wait_for(task, timeout=budget(2.0))
    assert response.status_code == 502
    assert response.json() == {"detail": "host skill content lookup failed"}
    assert not conn.pending_skill_content
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})


async def test_host_tunnel_routes_mcp_tools_result_to_future(
    host_app: tuple[FastAPI, HostRegistry, HostStore],
) -> None:
    """A mcp_tools_result resolves only its own pending request, and drops it."""
    app, registry, _store = host_app
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    conn = registry.get(_HOST_ID)
    assert conn is not None

    loop = asyncio.get_event_loop()
    mine: asyncio.Future[HostMcpToolsResultFrame] = loop.create_future()
    other: asyncio.Future[HostMcpToolsResultFrame] = loop.create_future()
    conn.pending_mcp_tools["req_mine"] = mine
    conn.pending_mcp_tools["req_other"] = other

    tools = [{"name": "read", "description": None}]
    result = HostMcpToolsResultFrame(request_id="req_mine", status="ok", tools=tools)
    await comm.send_input({"type": "websocket.receive", "text": encode_host_frame(result)})

    resolved = await asyncio.wait_for(mine, timeout=budget(2.0))
    assert (resolved.status, resolved.tools and resolved.tools[0]["name"]) == (
        "ok",
        "read",
    )
    assert not other.done()
    assert list(conn.pending_mcp_tools) == ["req_other"]


@pytest.mark.parametrize(
    "invalid", [{"tools": "private"}, {"truncated": "no"}, {"connection": None}]
)
async def test_malformed_mcp_tools_reply_returns_502(
    host_app: tuple[FastAPI, HostRegistry, HostStore], invalid: dict[str, object]
) -> None:
    import json

    import httpx

    app, registry, store = host_app
    app.include_router(create_mcp_tools_router(registry, store), prefix="/v1")
    comm = await _connect_route(app, _TUNNEL_PATH)
    await _send_hello_and_wait(comm, registry)
    conn = registry.get(_HOST_ID)
    assert conn is not None
    conn.hello.capabilities.append(CAP_MCP_TOOLS)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.post(
                f"/v1/hosts/{_HOST_ID}/mcp-servers/tools",
                json={"harness": "claude", "server": "docs"},
            )
        )
        sent = await comm.receive_output(timeout=budget(2.0))
        request = decode_host_frame(sent["text"])
        assert isinstance(request, HostMcpToolsFrame)
        await comm.send_input(
            {
                "type": "websocket.receive",
                "text": json.dumps(
                    {
                        "kind": "host.mcp_tools_result",
                        "request_id": request.request_id,
                        "status": "ok",
                        "tools": [],
                        "connection": "connected",
                        "truncated": False,
                        **invalid,
                    }
                ),
            }
        )
        response = await asyncio.wait_for(task, timeout=budget(2.0))
    assert response.status_code == 502
    assert response.json() == {"detail": "host MCP tools lookup failed"}
    assert not conn.pending_mcp_tools
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})


@pytest.mark.parametrize("enabled", [True, False])
async def test_host_requests_recovery_without_blocking_tunnel(
    db_uri: str, enabled: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.frames import HostRecoverSessionsFrame

    monkeypatch.setattr("omnigent.server.routes.host_tunnel.PING_INTERVAL_S", 0.02)
    registry, store = HostRegistry(), HostStore(db_uri)
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def recover(connection, runners):
        calls.append((connection.host_id, runners))
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(registry, store, on_session_recovery=recover), prefix="/v1"
    )
    comm = await _connect_route(app, _TUNNEL_PATH)
    hello = decode_host_frame(_make_hello())
    assert isinstance(hello, HostHelloFrame)
    hello.recover_interrupted_sessions = enabled
    await comm.send_input({"type": "websocket.receive", "text": encode_host_frame(hello)})
    await wait_for_tunnel_registration(comm, registry, _HOST_ID)
    request = {
        "type": "websocket.receive",
        "text": encode_host_frame(HostRecoverSessionsFrame(runners=["alive"])),
    }
    await comm.send_input(request)
    if enabled:
        await asyncio.wait_for(started.wait(), timeout=budget(2))
    await comm.send_input(request)
    await _receive_ping_and_pong(comm)
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    await asyncio.wait_for(_wait_deregistered(registry, _HOST_ID), timeout=budget(2))
    if enabled:
        await asyncio.wait_for(cancelled.wait(), timeout=budget(2))
        assert calls == [(_HOST_ID, ["alive"])]
    else:
        assert calls == []
