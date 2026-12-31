"""Codex discovery failures retain diagnostics for the launch that failed."""

from __future__ import annotations

import asyncio
import errno
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from omnigent.debug_logging import PRIMARY_SESSION_ID_ENV_VAR, record_to_row
from omnigent.harnesses.codex_native import forwarder
from omnigent.harnesses.codex_native.app_server import CodexAppServerClient, CodexNativeAppServer
from omnigent.harnesses.codex_native.bridge import (
    read_bridge_startup_error,
    read_bridge_startup_failure,
    read_bridge_state,
    write_bridge_startup_error,
)
from omnigent.inner import terminal as terminal_module
from omnigent.inner.terminal import TerminalInstance
from omnigent.process_logging import RedactingLogFormatter
from omnigent.runner.native import orchestration

_STDERR_ENV = "OMNIGENT_HARNESS_STDERR_ENABLED"


@dataclass
class _Startup:
    app_server: CodexNativeAppServer
    event_client: SimpleNamespace
    bridge_dir: Path
    close_order: list[str]
    subagent_router: object
    turn_router: object
    shutdown_subagent: AsyncMock
    shutdown_turn: AsyncMock
    session_id: str = "child-codex-startup"


@pytest.fixture
def startup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Startup:
    """Provide an owned launch without starting subprocesses or network clients."""
    monkeypatch.delenv(_STDERR_ENV, raising=False)
    close_order: list[str] = []
    app_server = CodexNativeAppServer(
        codex_path="/test/codex",
        socket_path=tmp_path / "app-server.sock",
        codex_home=tmp_path / "codex-home",
        env={},
        config_overrides=[],
        cwd=tmp_path / "workspace",
        bridge_dir=tmp_path,
        proc=SimpleNamespace(pid=4242, returncode=None),  # type: ignore[arg-type]
        codex_cli_version=(0, 154, 0),
        recent_stderr=[],
    )

    async def close_client() -> None:
        close_order.append("client")

    async def close_app_server() -> None:
        close_order.append("app_server")
        app_server.proc = None
        app_server.stderr_task = None

    monkeypatch.setattr(app_server, "close", AsyncMock(side_effect=close_app_server))
    shutdown_subagent = AsyncMock(side_effect=lambda *_args: close_order.append("subagent"))
    shutdown_turn = AsyncMock(side_effect=lambda *_args: close_order.append("turn"))
    monkeypatch.setattr(orchestration, "_shutdown_session_router_async", shutdown_subagent)
    monkeypatch.setattr(orchestration, "_shutdown_session_turn_router_async", shutdown_turn)
    context = _Startup(
        app_server=app_server,
        event_client=SimpleNamespace(close=AsyncMock(side_effect=close_client)),
        bridge_dir=tmp_path,
        close_order=close_order,
        subagent_router=object(),
        turn_router=object(),
        shutdown_subagent=shutdown_subagent,
        shutdown_turn=shutdown_turn,
    )
    monkeypatch.setitem(orchestration._AUTO_CODEX_APP_SERVERS, context.session_id, app_server)
    return context


async def _discover(startup: _Startup, **kwargs: object) -> None:
    await orchestration._codex_discover_thread_and_forward(
        session_id=startup.session_id,
        bridge_dir=startup.bridge_dir,
        codex_ws_url="ws://127.0.0.1:9999",
        codex_home=startup.app_server.codex_home,
        workspace=str(startup.app_server.cwd),
        event_client=startup.event_client,  # type: ignore[arg-type]
        routing_summary="provider 'test' (model=gpt-test)",
        app_server=startup.app_server,
        subagent_router=startup.subagent_router,  # type: ignore[arg-type]
        turn_router=startup.turn_router,  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


def _failure_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "codex_thread_start_failed"
    ]


@pytest.mark.parametrize(
    ("error", "configured_timeout", "login_required", "timeout_s", "reason", "cause"),
    [
        (TimeoutError(), None, False, 30.0, "timeout", "startup timed out after 30s"),
        (TimeoutError(), 120.0, False, 120.0, "timeout", "startup timed out after 120s"),
        (
            RuntimeError("event stream ended"),
            None,
            False,
            30.0,
            "event_stream_ended",
            "event stream ended before a thread was created",
        ),
        (
            RuntimeError("event stream ended"),
            120.0,
            True,
            None,
            "event_stream_ended",
            "event stream ended before a thread was created",
        ),
    ],
)
async def test_startup_failure_is_visible_at_error_and_belongs_to_child(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
    error: Exception,
    configured_timeout: float | None,
    login_required: bool,
    timeout_s: float | None,
    reason: str,
    cause: str,
) -> None:
    monkeypatch.setenv(PRIMARY_SESSION_ID_ENV_VAR, "parent-runner-session")
    monkeypatch.setattr(forwarder, "wait_for_thread_started", AsyncMock(side_effect=error))

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await _discover(
            startup,
            thread_start_timeout_seconds=configured_timeout,
            login_required=login_required,
        )

    records = _failure_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.ERROR
    attributes = record.attributes
    assert attributes["reason"] == reason
    assert attributes["timeout_s"] == timeout_s
    assert attributes["login_required"] is login_required
    assert attributes["elapsed_ms"] >= 0
    assert attributes["app_server_state"] == "running"
    assert attributes["app_server_pid"] == 4242
    assert attributes.get("app_server_returncode") is None
    assert attributes["codex_version"] == "0.154.0"
    assert attributes["error_impact"] == "blocking"
    assert attributes["error_phase"] == "harness_startup"
    # A live TUI leaves the category to the exception classifier.
    assert "error_category" not in attributes

    row = record_to_row(record, source="runner")
    assert row["session_id"] == startup.session_id
    assert row["event_name"] == "codex_thread_start_failed"
    assert row["attributes"]["reason"] == reason
    assert row["attributes"]["app_server_pid"] == "4242"

    error_text = read_bridge_startup_error(startup.bridge_dir)
    assert error_text is not None
    assert cause in error_text
    assert type(error).__name__ in error_text
    assert "Launch routing: provider 'test' (model=gpt-test)" in error_text
    assert read_bridge_state(startup.bridge_dir) is None
    assert startup.close_order == ["client", "app_server", "subagent", "turn"]
    assert startup.session_id not in orchestration._AUTO_CODEX_APP_SERVERS
    startup.shutdown_subagent.assert_awaited_once_with(startup.session_id, startup.subagent_router)
    startup.shutdown_turn.assert_awaited_once_with(startup.session_id, startup.turn_router)


async def test_failure_snapshots_reader_and_process_before_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
) -> None:
    async def broken_stderr_reader() -> None:
        raise ValueError("private stderr-reader exception detail")

    reader = asyncio.create_task(broken_stderr_reader())
    with pytest.raises(ValueError):
        await reader
    startup.app_server.stderr_task = reader
    startup.app_server.proc.returncode = 17
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", AsyncMock(side_effect=RuntimeError())
    )

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await _discover(startup)

    [record] = _failure_records(caplog)
    assert record.attributes["app_server_state"] == "exited"
    assert record.attributes["app_server_pid"] == 4242
    assert record.attributes["app_server_returncode"] == 17
    assert record.attributes["stderr_reader_state"] == "failed"
    assert record.attributes["stderr_reader_error_type"] == "ValueError"
    assert "private stderr-reader exception detail" not in str(record_to_row(record, "runner"))
    assert startup.app_server.proc is None
    assert startup.app_server.stderr_task is None


async def test_failure_diagnostics_use_original_launch_not_registry_replacement(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
) -> None:
    replacement = SimpleNamespace(proc=SimpleNamespace(pid=9999, returncode=9), close=AsyncMock())
    monkeypatch.setitem(orchestration._AUTO_CODEX_APP_SERVERS, startup.session_id, replacement)
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", AsyncMock(side_effect=TimeoutError())
    )

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await _discover(startup)

    [record] = _failure_records(caplog)
    assert record.attributes["app_server_pid"] == 4242
    assert record.attributes["app_server_state"] == "running"
    assert record.attributes.get("app_server_returncode") is None
    replacement.close.assert_not_awaited()
    assert orchestration._AUTO_CODEX_APP_SERVERS[startup.session_id] is replacement
    assert startup.close_order == ["client", "app_server", "subagent", "turn"]
    assert read_bridge_startup_error(startup.bridge_dir) is None


def _exited_terminal(tmp_path: Path) -> TerminalInstance:
    instance = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "terminal.sock",
        private_dir=tmp_path / "terminal",
        keep_alive_after_exit=True,
        running=False,
    )
    instance._remember_exit_status("1 2")
    instance._last_exit_snapshot = (
        "Authorization: Bearer "
        + "private-early-exit-token" * 1000
        + "\n"
        + "startup details\n" * 100
        + "\x1b[31merror: unexpected argument '--invalid' found\x1b[0m\n"
        + "\n" * 80
        + "Pane is dead (status 2, Wed Sep 23 00:00:00 2026)"
    )
    instance._remember_pane_snapshot("visible usage hint; initial error scrolled away")
    return instance


@pytest.mark.parametrize("capture", [None, "0", "1"])
@pytest.mark.parametrize("login_required", [False, True])
async def test_terminal_exit_fails_without_waiting_for_thread_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
    capture: str | None,
    login_required: bool,
) -> None:
    if capture is not None:
        monkeypatch.setenv(_STDERR_ENV, capture)
    terminal = _exited_terminal(startup.bridge_dir)
    cancelled = asyncio.Event()

    async def thread_never_starts(*_args: object, **_kwargs: object) -> str:
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        raise AssertionError("unreachable")

    monkeypatch.setattr(forwarder, "wait_for_thread_started", thread_never_starts)
    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await asyncio.wait_for(
            _discover(
                startup,
                terminal_instance=terminal,
                thread_start_timeout_seconds=120,
                login_required=login_required,
            ),
            timeout=1,
        )

    [record] = _failure_records(caplog)
    assert record.attributes["reason"] == "terminal_exited"
    assert record.attributes["terminal_exit_status"] == 2
    assert record.attributes["terminal_instance_id"] == terminal.diagnostic_id
    assert record.attributes["app_server_state"] == "running"
    assert record.attributes["app_server_pid"] == 4242
    assert cancelled.is_set()
    error = read_bridge_startup_error(startup.bridge_dir)
    assert error is not None and "terminal exited with status 2" in error
    local_line = RedactingLogFormatter(use_colors=False).format(record)
    row = record_to_row(record, "runner")
    if capture == "1":
        tail = record.attributes["terminal_last_output"]
        assert "unexpected argument '--invalid'" in tail
        assert "omitted" in tail
        assert len(tail) < 4096
        assert tail in local_line
        assert tail in error
    else:
        assert "terminal_last_output" not in record.attributes
        assert "unexpected argument" not in str(row) + local_line + error
    assert "private-early-exit-token" not in str(row) + local_line + error
    assert "\x1b" not in str(row) + local_line + error
    assert startup.close_order == ["client", "app_server", "subagent", "turn"]


@pytest.mark.parametrize(
    ("pane_output", "expected_code"),
    [
        (
            "RuntimeError: can't start new thread\nPane is dead (status 1)",
            "host_process_limit",
        ),
        ("Error: something unrecognized\nPane is dead (status 1)", "codex_thread_not_started"),
    ],
)
async def test_classified_pre_thread_exit_records_specific_code(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
    pane_output: str,
    expected_code: str,
) -> None:
    """A recognized TUI exit before thread/start names its cause, not the generic code."""
    monkeypatch.setenv(_STDERR_ENV, "1")
    terminal = _exited_terminal(startup.bridge_dir)
    terminal._remember_exit_status("1 1")
    terminal._last_exit_snapshot = pane_output

    async def thread_never_starts(*_args: object, **_kwargs: object) -> str:
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr(forwarder, "wait_for_thread_started", thread_never_starts)
    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await asyncio.wait_for(_discover(startup, terminal_instance=terminal), timeout=1)

    failure = read_bridge_startup_failure(startup.bridge_dir)
    assert failure is not None
    assert failure.code == expected_code
    [record] = _failure_records(caplog)
    if expected_code == "host_process_limit":
        assert failure.title == "The host ran out of processes"
        assert failure.remediation is not None and "Close sessions" in failure.remediation
        assert record.attributes["error_code"] == "host_process_limit"
        assert record.attributes["error_category"] == "host"
    else:
        assert failure.title is None
        assert "error_code" not in record.attributes


@pytest.mark.parametrize("refused_for_limit", [True, False])
async def test_starting_pane_the_host_refuses_to_probe_fails_with_its_limit(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
    refused_for_limit: bool,
) -> None:
    """A pane whose probes the host refuses long enough fails as the limit, not a wait."""
    terminal = TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=startup.bridge_dir / "terminal.sock",
        private_dir=startup.bridge_dir / "terminal",
        running=True,
    )
    limit = orchestration._CODEX_STARTUP_LIVENESS_REFUSED_LIMIT_S
    # The clock reads 0 at the first refused probe and moves this far past it from the next one.
    later = limit if refused_for_limit else limit - 1
    now = 0.0
    refused_probes = 0

    async def refuse_probe(*_args: object, **_kwargs: object) -> object:
        nonlocal now, refused_probes
        refused_probes += 1
        if refused_probes > 1:
            now = later
        raise BlockingIOError(errno.EAGAIN, "resource temporarily unavailable")

    monkeypatch.setattr(terminal_module.asyncio, "create_subprocess_exec", refuse_probe)
    # Replace the module's clock, not time.monotonic itself, so the event loop keeps real time.
    monkeypatch.setattr(
        terminal_module,
        "time",
        SimpleNamespace(monotonic=lambda: now, time=time.time, sleep=time.sleep),
    )

    async def thread_never_starts(*_args: object, **_kwargs: object) -> str:
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr(forwarder, "wait_for_thread_started", thread_never_starts)
    discovery = _discover(startup, terminal_instance=terminal, thread_start_timeout_seconds=120)
    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        if not refused_for_limit:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(discovery, timeout=0.5)
            assert read_bridge_startup_failure(startup.bridge_dir) is None
            return
        await asyncio.wait_for(discovery, timeout=1)

    failure = read_bridge_startup_failure(startup.bridge_dir)
    assert failure is not None
    assert failure.code == "host_process_limit"
    assert failure.title == "The host ran out of processes"
    assert f"refused the runner new processes for {limit:.0f}s" in failure.message
    [record] = _failure_records(caplog)
    assert record.attributes["reason"] == "liveness_refused"
    assert record.attributes["error_code"] == "host_process_limit"


@pytest.mark.parametrize("capture", [None, "1"])
async def test_timeout_captures_tui_exit_when_discovery_misses_it(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
    capture: str | None,
) -> None:
    """A timeout whose TUI actually exited records the exit, not just the app-server.

    The app-server stays healthy while the codex client dies; when the
    discovery wait times out without the exit race catching it, the failure
    event must still carry the TUI's exit status and flag it as undetected.
    """
    if capture is not None:
        monkeypatch.setenv(_STDERR_ENV, capture)
    terminal = _exited_terminal(startup.bridge_dir)

    async def pending_thread(*_args: object, **_kwargs: object) -> str:
        await asyncio.Future()
        raise AssertionError("unreachable")

    async def timeout_without_detecting_exit(
        thread_started: object, _terminal: object, **_kwargs: object
    ) -> str:
        if asyncio.iscoroutine(thread_started):
            thread_started.close()
        raise TimeoutError

    monkeypatch.setattr(forwarder, "wait_for_thread_started", pending_thread)
    monkeypatch.setattr(
        orchestration,
        "_wait_for_codex_thread_or_terminal_exit",
        timeout_without_detecting_exit,
    )
    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await asyncio.wait_for(
            _discover(startup, terminal_instance=terminal, thread_start_timeout_seconds=120),
            timeout=1,
        )

    [record] = _failure_records(caplog)
    assert record.attributes["reason"] == "timeout"
    assert record.attributes["terminal_exit_status"] == 2
    assert record.attributes["terminal_exited_undetected"] is True
    assert record.attributes["terminal_instance_id"] == terminal.diagnostic_id
    assert record.attributes["app_server_state"] == "running"
    if capture == "1":
        assert "unexpected argument '--invalid'" in record.attributes["terminal_last_output"]
        # The captured usage error attributes the dead TUI, not the timeout.
        assert record.attributes["error_category"] == "config"
    else:
        assert "terminal_last_output" not in record.attributes
        assert record.attributes["error_category"] == "runner"


async def test_stale_terminal_exit_does_not_stop_replacement_launch(
    monkeypatch: pytest.MonkeyPatch, startup: _Startup
) -> None:
    terminal = _exited_terminal(startup.bridge_dir)
    replacement = SimpleNamespace(close=AsyncMock())
    monkeypatch.setitem(orchestration._AUTO_CODEX_APP_SERVERS, startup.session_id, replacement)
    write_bridge_startup_error(startup.bridge_dir, "replacement launch marker")

    async def thread_never_starts(*_args: object, **_kwargs: object) -> str:
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr(forwarder, "wait_for_thread_started", thread_never_starts)

    await asyncio.wait_for(_discover(startup, terminal_instance=terminal), timeout=1)

    assert orchestration._AUTO_CODEX_APP_SERVERS[startup.session_id] is replacement
    replacement.close.assert_not_awaited()
    assert startup.close_order == ["client", "app_server", "subagent", "turn"]
    assert read_bridge_startup_error(startup.bridge_dir) == "replacement launch marker"


async def test_thread_creation_wins_simultaneous_terminal_exit(tmp_path: Path) -> None:
    terminal = _exited_terminal(tmp_path)

    async def ready() -> str:
        return "usable-thread"

    assert await orchestration._wait_for_codex_thread_or_terminal_exit(ready(), terminal) == (
        "usable-thread"
    )


@pytest.mark.parametrize("queued_before_decision", [True, False])
async def test_thread_notification_queue_boundary_at_terminal_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    queued_before_decision: bool,
) -> None:
    terminal = _exited_terminal(tmp_path)
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:1")
    loop = asyncio.get_running_loop()
    delivered = asyncio.Event()
    discovery_task: asyncio.Future[object] | None = None

    def deliver_after_turns(remaining: int) -> None:
        if remaining:
            loop.call_soon(deliver_after_turns, remaining - 1)
            return
        client._events.put_nowait(
            {"method": "thread/started", "params": {"thread": {"id": "usable-thread"}}}
        )
        delivered.set()

    async def exited_probe() -> bool:
        deliver_after_turns(2 if queued_before_decision else 3)
        return False

    async def observe_wait(
        tasks: tuple[asyncio.Future[object], ...], *, return_when: str
    ) -> tuple[set[asyncio.Future[object]], set[asyncio.Future[object]]]:
        nonlocal discovery_task
        done, pending = await asyncio.wait(tasks, return_when=return_when)
        discovery_task = tasks[0]
        # Inspect the real scheduling outcome without delaying or injecting events.
        assert tasks[1] in done
        assert discovery_task not in done and not discovery_task.done()
        assert client._events.qsize() == int(queued_before_decision)
        return done, pending

    asyncio_facade = SimpleNamespace(**vars(asyncio))
    asyncio_facade.wait = observe_wait
    monkeypatch.setattr(orchestration, "asyncio", asyncio_facade)
    monkeypatch.setattr(terminal, "is_alive", exited_probe)

    try:
        discovery = orchestration._wait_for_codex_thread_or_terminal_exit(
            forwarder.wait_for_thread_started(client, timeout=None), terminal
        )
        if queued_before_decision:
            assert await discovery == "usable-thread"
            assert client._events.empty()
        else:
            # The handoff serves an already-ready consumer, not later notifications.
            with pytest.raises(orchestration._CodexTerminalExited):
                await discovery
            assert discovery_task is not None and discovery_task.cancelled()
            assert client._events.qsize() == 1
    finally:
        await asyncio.wait_for(delivered.wait(), timeout=1)
        await client.close()


async def test_startup_race_cancellation_at_ready_task_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal = _exited_terminal(tmp_path)
    client = CodexAppServerClient(ws_url="ws://127.0.0.1:1")
    handoff_started = asyncio.Event()
    handoff_cancelled = asyncio.Event()
    discovery_cancelled = asyncio.Event()

    async def waiting_thread() -> str:
        try:
            return await forwarder.wait_for_thread_started(client, timeout=None)
        finally:
            discovery_cancelled.set()

    async def handoff_sleep(delay: float) -> None:
        assert delay == 0
        handoff_started.set()
        try:
            await asyncio.Future()
        finally:
            handoff_cancelled.set()

    asyncio_facade = SimpleNamespace(**vars(asyncio))
    asyncio_facade.sleep = handoff_sleep
    monkeypatch.setattr(orchestration, "asyncio", asyncio_facade)
    task = asyncio.create_task(
        orchestration._wait_for_codex_thread_or_terminal_exit(waiting_thread(), terminal)
    )
    try:
        await asyncio.wait_for(handoff_started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert handoff_cancelled.is_set()
        assert discovery_cancelled.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.close()


@pytest.mark.parametrize(("login_required", "expected_interval"), [(False, 0.15), (True, 1.0)])
async def test_login_wait_uses_slower_terminal_exit_polling(
    monkeypatch: pytest.MonkeyPatch,
    startup: _Startup,
    login_required: bool,
    expected_interval: float,
) -> None:
    terminal = _exited_terminal(startup.bridge_dir)
    thread_waiter = asyncio.Future[str]()
    race = AsyncMock(wraps=orchestration._wait_for_codex_thread_or_terminal_exit)
    monkeypatch.setattr(orchestration, "_wait_for_codex_thread_or_terminal_exit", race)
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", lambda *_args, **_kwargs: thread_waiter
    )

    await _discover(startup, terminal_instance=terminal, login_required=login_required)

    # The pane is watched for a launcher sign-in prompt only while a deadline
    # applies; a login wait already has its cause recorded.
    race.assert_awaited_once_with(
        thread_waiter,
        terminal,
        poll_interval_s=expected_interval,
        watch_sign_in=not login_required,
    )
    assert thread_waiter.cancelled()


@pytest.mark.parametrize("poll_interval", [0.15, 1.0])
async def test_terminal_exit_polling_sleep_is_cancellable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, poll_interval: float
) -> None:
    terminal = _exited_terminal(tmp_path)
    thread_waiter = asyncio.Future[str]()
    sleep_started = asyncio.Event()
    sleep_cancelled = asyncio.Event()
    intervals: list[float] = []

    async def waiting_sleep(interval: float) -> None:
        intervals.append(interval)
        sleep_started.set()
        try:
            await asyncio.Future()
        finally:
            sleep_cancelled.set()

    monkeypatch.setattr(terminal, "is_alive", AsyncMock(return_value=True))
    asyncio_facade = SimpleNamespace(**vars(asyncio))
    asyncio_facade.sleep = waiting_sleep
    monkeypatch.setattr(orchestration, "asyncio", asyncio_facade)
    task = asyncio.create_task(
        orchestration._wait_for_codex_thread_or_terminal_exit(
            thread_waiter, terminal, poll_interval_s=poll_interval
        )
    )
    await asyncio.wait_for(sleep_started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)

    assert intervals == [poll_interval]
    assert thread_waiter.cancelled()
    assert sleep_cancelled.is_set()


async def test_startup_race_propagates_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal = _exited_terminal(tmp_path)
    thread_started = asyncio.Event()
    thread_cancelled = asyncio.Event()

    async def waiting_thread() -> str:
        thread_started.set()
        try:
            await asyncio.Future()
        finally:
            thread_cancelled.set()
        raise AssertionError("unreachable")

    async def failing_probe() -> bool:
        await thread_started.wait()
        raise ValueError("liveness probe failed")

    monkeypatch.setattr(terminal, "is_alive", failing_probe)
    with pytest.raises(ValueError, match="liveness probe failed"):
        await asyncio.wait_for(
            orchestration._wait_for_codex_thread_or_terminal_exit(waiting_thread(), terminal),
            timeout=1,
        )
    assert thread_cancelled.is_set()


async def test_startup_race_cancellation_cancels_both_waiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal = _exited_terminal(tmp_path)
    thread_started = asyncio.Event()
    probe_started = asyncio.Event()
    thread_cancelled = asyncio.Event()
    probe_cancelled = asyncio.Event()

    async def waiting_thread() -> str:
        thread_started.set()
        try:
            await asyncio.Future()
        finally:
            thread_cancelled.set()
        raise AssertionError("unreachable")

    async def waiting_probe() -> bool:
        probe_started.set()
        try:
            await asyncio.Future()
        finally:
            probe_cancelled.set()
        raise AssertionError("unreachable")

    monkeypatch.setattr(terminal, "is_alive", waiting_probe)
    task = asyncio.create_task(
        orchestration._wait_for_codex_thread_or_terminal_exit(waiting_thread(), terminal)
    )
    await asyncio.wait_for(asyncio.gather(thread_started.wait(), probe_started.wait()), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        # Await cancellation so both waiter finalizers have completed.
        await task
    assert thread_cancelled.is_set()
    assert probe_cancelled.is_set()


async def test_failure_emits_bounded_redacted_stderr_at_error_level(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
) -> None:
    monkeypatch.setenv(_STDERR_ENV, "1")
    secret = "private-codex-startup-token"
    diagnostic = (
        "2026-09-21T12:00:00.000Z ERROR MCP connection failed: connection refused"
        + "; retry failed 失敗" * 250
    )
    body_diagnostic = "ERROR request body invalid: model field is missing"
    startup.app_server.recent_stderr = [diagnostic for _ in range(30)] + [
        body_diagnostic,
        f"2026-09-21T12:00:01.000Z ERROR MCP connection failed: Authorization: Bearer {secret}",
    ]
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", AsyncMock(side_effect=TimeoutError())
    )

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await _discover(startup)

    [record] = _failure_records(caplog)
    tail = record.attributes["stderr_tail"]
    assert "MCP connection failed" in tail
    assert body_diagnostic in tail
    assert 4096 < len(tail.encode("utf-8")) <= 64 * 1024
    assert record.attributes["stderr_capture_enabled"] is True
    assert record.attributes["stderr_tail_available"] is True
    assert record.attributes["stderr_tail_truncated"] is True
    assert record.attributes["stderr_lines_omitted"] > 0
    assert record.attributes["stderr_bytes_omitted"] > 0
    assert secret not in str(record.attributes)
    assert secret not in str(record_to_row(record, "runner"))
    local_line = RedactingLogFormatter(use_colors=False).format(record)
    assert "Codex startup stderr:" in local_line
    assert "MCP connection failed" in local_line
    assert body_diagnostic in local_line
    assert secret not in local_line


@pytest.mark.parametrize("setting", [None, "0", "false"])
async def test_failure_omits_stderr_without_capture_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
    setting: str | None,
) -> None:
    if setting is not None:
        monkeypatch.setenv(_STDERR_ENV, setting)
    diagnostic = "ERROR request body invalid: diagnostic disabled for this launch"
    startup.app_server.recent_stderr = [diagnostic]
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", AsyncMock(side_effect=TimeoutError())
    )

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await _discover(startup)

    [record] = _failure_records(caplog)
    assert record.attributes["stderr_capture_enabled"] is False
    assert record.attributes["app_server_state"] == "running"
    assert record.attributes["app_server_pid"] == 4242
    assert record.attributes["stderr_reader_state"] == "not_started"
    capture_fields = {
        "stderr_tail",
        "stderr_tail_available",
        "stderr_tail_truncated",
        "stderr_lines_omitted",
        "stderr_bytes_omitted",
    }
    assert not capture_fields.intersection(record.attributes)
    row = record_to_row(record, "runner")
    assert not capture_fields.intersection(row["attributes"])
    assert diagnostic not in str(row)
    local_line = RedactingLogFormatter(use_colors=False).format(record)
    assert diagnostic not in local_line
    assert "Codex startup stderr:" not in local_line


async def test_diagnostics_error_preserves_original_failure_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
) -> None:
    def broken_diagnostics(_app_server: CodexNativeAppServer | None) -> dict[str, object]:
        raise ValueError("private telemetry error: Authorization: Bearer helper-secret")

    discovery_error = TimeoutError("thread did not start")
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.diagnostics.collect_codex_startup_diagnostics",
        broken_diagnostics,
    )
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", AsyncMock(side_effect=discovery_error)
    )

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await _discover(startup)

    [record] = _failure_records(caplog)
    assert record.attributes["diagnostics_error_type"] == "ValueError"
    assert record.attributes["reason"] == "timeout"
    assert record.exc_info[1] is discovery_error
    row = record_to_row(record, "runner")
    assert "TimeoutError: thread did not start" in row["stack_trace"]
    assert "private telemetry error" not in str(row)
    assert "helper-secret" not in str(row)
    error_text = read_bridge_startup_error(startup.bridge_dir)
    assert error_text is not None
    assert "startup timed out after 30s: TimeoutError" in error_text
    assert startup.close_order == ["client", "app_server", "subagent", "turn"]
    assert startup.session_id not in orchestration._AUTO_CODEX_APP_SERVERS


async def test_cancellation_cleans_up_without_reporting_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
) -> None:
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", AsyncMock(side_effect=asyncio.CancelledError())
    )

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        with pytest.raises(asyncio.CancelledError):
            await _discover(startup)

    assert _failure_records(caplog) == []
    assert read_bridge_startup_error(startup.bridge_dir) is None
    assert read_bridge_state(startup.bridge_dir) is None
    assert startup.close_order == ["client", "app_server", "subagent", "turn"]


async def test_success_starts_forwarder_without_reporting_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup: _Startup,
) -> None:
    @asynccontextmanager
    async def open_server_client(
        *_args: object, **_kwargs: object
    ) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(patch=AsyncMock(return_value=SimpleNamespace(status_code=200)))

    record_at_forwarding: list[str | None] = []
    supervise = AsyncMock(
        side_effect=lambda **_: record_at_forwarding.append(
            read_bridge_startup_error(startup.bridge_dir)
        )
    )
    monkeypatch.setattr(
        forwarder, "wait_for_thread_started", AsyncMock(return_value="thread-ready")
    )
    monkeypatch.setattr(forwarder, "supervise_forwarder", supervise)
    monkeypatch.setattr("omnigent.cli_auth.open_server_client", open_server_client)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:1")

    with caplog.at_level(logging.ERROR, logger="omnigent.runner.app"):
        await _discover(startup)

    assert _failure_records(caplog) == []
    # No startup failure is on record once forwarding begins.
    assert record_at_forwarding == [None]
    state = read_bridge_state(startup.bridge_dir)
    assert state is not None
    assert state.session_id == startup.session_id
    assert state.thread_id == "thread-ready"
    supervise.assert_awaited_once()
    assert supervise.await_args.kwargs["thread_id"] == "thread-ready"
    assert supervise.await_args.kwargs["client"] is startup.event_client
    assert startup.close_order == ["client", "app_server", "subagent", "turn"]


@pytest.mark.parametrize(
    ("registry_present", "has_instance", "launched_socket", "expect_armed", "expect_reason"),
    [
        (True, True, "/tmp/t/tmux.sock", True, None),  # match → armed
        (True, True, None, True, None),  # unknown launched socket must NOT disarm
        (True, True, "/other/tmux.sock", False, "socket_mismatch"),
        (True, False, "/tmp/t/tmux.sock", False, "registry_miss"),
        (False, False, None, False, "no_terminal_registry"),
    ],
)
def test_codex_exit_watch_decision(
    tmp_path: Path,
    registry_present: bool,
    has_instance: bool,
    launched_socket: str | None,
    expect_armed: bool,
    expect_reason: str | None,
) -> None:
    """Only a definitive socket mismatch disarms fast-fail; a missing socket keeps it."""
    instance = _exited_terminal(tmp_path) if has_instance else None
    if instance is not None:
        # Align the instance socket with the "match" fixture path.
        object.__setattr__(instance, "socket_path", Path("/tmp/t/tmux.sock"))
    armed, reason = orchestration._codex_exit_watch_decision(
        terminal_registry_present=registry_present,
        instance=instance,
        launched_socket=launched_socket,
    )
    if expect_armed:
        assert armed is instance
    else:
        assert armed is None
    assert reason == expect_reason


def _live_terminal(tmp_path: Path) -> TerminalInstance:
    """A running codex TUI instance, as the registry holds one after launch."""
    return TerminalInstance(
        name="codex",
        session_key="main",
        socket_path=tmp_path / "terminal.sock",
        private_dir=tmp_path / "terminal",
        keep_alive_after_exit=True,
        running=True,
    )


def test_launch_projection_arms_exit_watch(tmp_path: Path) -> None:
    """The real launch projection + registry lookup arm fast-fail.

    Reproduces the launch-path wiring — the ``terminal_resource_view`` the
    launch returns, the ``terminal_registry.get`` lookup, and
    ``_codex_exit_watch_decision`` — using the production projection instead
    of hand-fed metadata. It establishes that a normally launched TUI is
    armed, so an early exit reaches the exit race rather than exhausting the
    thread-start timeout. Because that projection always supplies
    ``tmux_socket``, the earlier bare ``!=`` guard could only have misfired on
    a launch path that omitted the key.
    """
    from omnigent.entities.session_resources import terminal_resource_view
    from omnigent.terminals.registry import TerminalListEntry, TerminalRegistry

    session_id = "conv_launch"
    instance = _live_terminal(tmp_path)
    registry = TerminalRegistry()
    registry._by_conversation[session_id] = {("codex", "main"): instance}

    terminal_view = terminal_resource_view(
        session_id,
        TerminalListEntry(terminal_name="codex", session_key="main", instance=instance),
    )
    # The normal launch path always projects the live socket into metadata.
    assert terminal_view.metadata["tmux_socket"] == str(instance.socket_path)

    armed, reason = orchestration._codex_exit_watch_decision(
        terminal_registry_present=True,
        instance=registry.get(session_id, "codex", "main"),
        launched_socket=terminal_view.metadata.get("tmux_socket"),
    )
    assert armed is instance
    assert reason is None


def test_launch_projection_without_socket_still_arms(tmp_path: Path) -> None:
    """A launch view missing ``tmux_socket`` keeps fast-fail armed.

    Encodes the defensive change directly against the launch wiring: were a
    launch path to omit the socket from the projected view, the earlier
    ``str(path) != metadata.get("tmux_socket")`` guard would have discarded a
    healthy instance (``str(path) != None`` is always true) and disarmed
    fast-fail. The decision now keeps the instance so an early exit still
    fails fast.
    """
    from omnigent.terminals.registry import TerminalRegistry

    session_id = "conv_launch_nosocket"
    instance = _live_terminal(tmp_path)
    registry = TerminalRegistry()
    registry._by_conversation[session_id] = {("codex", "main"): instance}

    armed, reason = orchestration._codex_exit_watch_decision(
        terminal_registry_present=True,
        instance=registry.get(session_id, "codex", "main"),
        launched_socket=None,  # a launch view that omitted the socket
    )
    assert armed is instance
    assert reason is None
