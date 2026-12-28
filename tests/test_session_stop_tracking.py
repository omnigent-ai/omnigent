"""Exact-generation teardown evidence survives acknowledgements and normal exits."""

import asyncio
import logging
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.host.frames import (
    CAP_SESSION_STOP_STATUS,
    HOST_CAPABILITIES,
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostStopRunnerFrame,
    HostStopRunnerResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.session_stop_tracking import SessionStopTracking


@pytest.mark.parametrize(
    ("frame", "main_encoding"),
    [
        (
            HostLaunchRunnerFrame(request_id="launch", binding_token="token", workspace="/tmp/x"),
            '{"kind": "host.launch_runner", "request_id": "launch", "binding_token": "token", '
            '"workspace": "/tmp/x", "session_id": null, "harness": null, '
            '"inference_config": null, "session_env_handoff_id": null}',
        ),
        (
            HostStopRunnerFrame(request_id="stop", runner_id="runner"),
            '{"kind": "host.stop_runner", "request_id": "stop", "runner_id": "runner"}',
        ),
        (
            HostStopRunnerResultFrame(request_id="stop", status="stopped"),
            '{"kind": "host.stop_runner_result", "request_id": "stop", "status": "stopped", '
            '"error": null}',
        ),
    ],
    ids=["launch", "stop", "stop_result"],
)
def test_frames_without_evidence_keep_mains_encoding(frame: Any, main_encoding: str) -> None:
    assert encode_host_frame(frame) == main_encoding
    assert decode_host_frame(main_encoding) == frame


def test_host_hello_advertises_session_stop_status() -> None:
    hello = HostHelloFrame(
        version="test", frame_protocol_version=1, name="example", capabilities=HOST_CAPABILITIES
    )
    decoded = decode_host_frame(encode_host_frame(hello))
    assert isinstance(decoded, HostHelloFrame)
    assert CAP_SESSION_STOP_STATUS in decoded.capabilities


@pytest.mark.parametrize("intentional", [False, True])
def test_stop_evidence_survives_exit_and_replacement(intentional: bool) -> None:
    tracking = SessionStopTracking()
    tracking.started("session", "first")
    assert not tracking.has_confirmed_exit("session", "first")
    assert tracking.status("session", "first") == "running"
    assert tracking.status("other", "first") == "unknown"
    assert tracking.status("session", "unseen") == "unknown"
    if intentional:
        tracking.stopping("session", "first")
        tracking.started("session", "replacement")
        assert tracking.status("session", "first") == "teardown_in_progress"
    tracking.completed("session", "first")
    assert tracking.status("session", "first") == "stopped"
    assert tracking.has_confirmed_exit("session", "first")
    if intentional:
        assert tracking.status("session", "replacement") == "running"
    tracking.completed("session", "never-started")
    assert tracking.status("session", "never-started") == "unknown"
    assert not tracking.has_confirmed_exit("session", "never-started")
    tracking.started("session", "first")
    assert not tracking.has_confirmed_exit("session", "first")
    assert tracking.status("session", "first") == "running"


@pytest.mark.asyncio
async def test_completed_evidence_expires_and_evicts_by_count() -> None:
    from omnigent.host.connect import HostProcess

    now = [0.0]
    tracking = SessionStopTracking(timer=lambda: now[0])
    host = HostProcess.__new__(HostProcess)
    host._session_stops = tracking
    host._runners = {}
    host._pending_runner_launches = {}
    host._runner_stop_tasks = set()
    for index in range(1025):
        runner = str(index)
        tracking.started("session", runner)
        tracking.completed("session", runner)
    assert tracking.status("session", "0") == "unknown"
    assert await host._session_stop_status("session", "0") == "unknown"
    assert tracking.status("session", "1") == "stopped"
    now[0] = 3601
    assert tracking.status("session", "1") == "unknown"
    assert await host._session_stop_status("other", "1") == "unknown"
    assert await host._session_stop_status("session", "1") == "stopped"
    assert not tracking.runner_may_be_running("1")
    host._pending_runner_launches["1"] = set()
    assert await host._session_stop_status("session", "1") == "unknown"
    host._pending_runner_launches.clear()
    tracking.started("session", "current")
    tracking.stopping("session", "current")
    now[0] += 3601
    assert tracking.status("session", "current") == "teardown_in_progress"
    assert tracking.runner_may_be_running("current")
    assert await host._session_stop_status("other", "current") == "unknown"
    host._session_stops = SessionStopTracking(timer=lambda: now[0])
    assert await host._session_stop_status("session", "1") == "unknown"


@pytest.mark.asyncio
async def test_cancelled_request_retains_stop_completion() -> None:
    import asyncio

    tracking = SessionStopTracking()
    tracking.started("session", "runner")
    tracking.stopping("session", "runner")
    entered, release = asyncio.Event(), asyncio.Event()

    async def teardown() -> None:
        entered.set()
        await release.wait()

    task = asyncio.create_task(tracking.finish("session", "runner", teardown()))
    await entered.wait()
    task.cancel()
    assert tracking.status("session", "runner") == "teardown_in_progress"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert tracking.status("session", "runner") == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [True, False], ids=["exception", "unconfirmed"])
async def test_failed_teardown_retains_uncertainty_without_stop_evidence(raises: bool) -> None:
    from omnigent.host.connect import HostProcess

    now = [0.0]
    tracking = SessionStopTracking(timer=lambda: now[0])
    tracking.started("session", "runner")
    tracking.stopping("session", "runner")
    tracking.started("session", "replacement")

    async def teardown() -> bool:
        if raises:
            raise subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0)
        return False

    if raises:
        with pytest.raises(subprocess.TimeoutExpired):
            await tracking.finish("session", "runner", teardown(), confirmed=bool)
    else:
        assert not await tracking.finish("session", "runner", teardown(), confirmed=bool)
    assert tracking.status("session", "runner") == "unknown"
    assert tracking.runner_may_be_running("runner")
    assert tracking.status("session", "replacement") == "running"
    host = HostProcess.__new__(HostProcess)
    host._session_stops = tracking
    host._runners = {}
    host._pending_runner_launches = {}
    host._runner_stop_tasks = set()
    for index in range(1024):
        candidate = str(index)
        tracking.started("session", candidate)
        await tracking.finish("session", candidate, _unconfirmed_teardown(), confirmed=bool)
    assert len(tracking._unconfirmed) == 1024
    assert tracking._active == {("session", "replacement"): "running"}
    assert tracking._active_sessions_by_runner == {"replacement": {"session"}}
    assert not tracking.runner_may_be_running("runner")
    assert await host._session_stop_status("session", "runner") == "unknown"
    assert tracking.runner_may_be_running("0")
    now[0] = 3601
    assert not tracking.runner_may_be_running("0")
    assert not tracking._unconfirmed
    assert await host._session_stop_status("session", "0") == "unknown"
    assert tracking.status("session", "replacement") == "running"
    assert await host._session_stop_status("session", "replacement") == "unknown"


async def _unconfirmed_teardown() -> bool:
    return False


@contextmanager
def _held_tab_cleanup(
    host: Any, data_dir: Path, session_id: str, runner_id: str
) -> Iterator[tuple[asyncio.Event, asyncio.Event, asyncio.Event]]:
    import httpx
    import respx

    from omnigent.host.chrome_browser_host import ChromeBrowserHost
    from omnigent.runner.chrome_browser_state import update_state

    chrome = ChromeBrowserHost(data_dir)
    chrome._port = 9222
    host._chrome_browser = chrome
    entered, released, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def tabs(state):
        state.tabs[session_id] = ["tab"]
        state.session_runners[session_id] = runner_id

    update_state(chrome.state_file, tabs)

    async def close_tab(_request):
        entered.set()
        try:
            await released.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(200)

    with respx.mock(assert_all_called=False, assert_all_mocked=False) as transport:
        transport.get("http://127.0.0.1:9222/json/version").respond(503)
        transport.get("http://127.0.0.1:9222/json/close/tab").mock(side_effect=close_tab)
        try:
            yield entered, released, cancelled
        finally:
            released.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_kind", "outcome", "stop_evidence"),
    [
        (stop_kind, outcome, True)
        for stop_kind in ("ordinary", "superseded", "abandoned")
        for outcome in ("reaped", "timeout", "error")
    ]
    + [
        pytest.param("ordinary", "cancelled", False, id="ordinary-evidence-off-cancelled"),
        pytest.param("ordinary", "reaped", False, id="ordinary-stop-after-tracked-launch"),
        *[
            pytest.param(stop_kind, outcome, True, id=f"{stop_kind}-{outcome}")
            for stop_kind in ("ordinary", "superseded")
            for outcome in ("join_exit", "join_replaced_exit")
        ],
    ],
)
async def test_stop_outcomes_preserve_main_with_only_confirmed_evidence(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    stop_kind: str,
    outcome: str,
    stop_evidence: bool,
) -> None:
    import asyncio

    from omnigent.host.connect import HostProcess, _RunnerHandle
    from omnigent.host.frames import (
        HostRunnerStatusFrame,
        HostStopRunnerFrame,
        HostStopRunnerResultFrame,
        decode_host_frame,
        encode_host_frame,
    )

    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def terminate() -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)
        if outcome == "error":
            raise OSError("runner termination failed")

    process = Mock(spec=subprocess.Popen)
    process.pid = 12345
    process.poll.return_value = None
    process.terminate.side_effect = terminate
    joined_exit = outcome in {"join_exit", "join_replaced_exit"}
    process.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0),
        subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0)
        if outcome == "timeout" or joined_exit
        else 0,
    ]
    launch_evidence = not (joined_exit and stop_kind == "superseded") and (
        stop_evidence or outcome == "reaped"
    )
    handle = _RunnerHandle(
        process, tmp_path / "runner.log", session_id="session", stop_evidence=launch_evidence
    )
    host = HostProcess.__new__(HostProcess)
    host._runners = {} if stop_kind == "abandoned" else {"runner": handle}
    require_joined_completion = False
    joined_completion_checks = 0

    def stop_clock() -> float:
        nonlocal joined_completion_checks
        if require_joined_completion:
            stops = host._pending_runner_stops.get("runner", ())
            assert all(stop.done() for stop in stops)
            joined_completion_checks += bool(stops)
        return asyncio.get_running_loop().time()

    host._session_stops = SessionStopTracking(timer=stop_clock)
    if stop_kind != "abandoned" and launch_evidence:
        host._session_stops.started("session", "runner")
    host._maintenance_janitor = None
    host._chrome_browser = None
    host._runner_stop_tasks = set()
    host._pending_runner_launches = {}
    if stop_kind != "abandoned":
        assert await host._session_stop_status("other", "runner") == "unknown"

    if stop_kind == "ordinary" and not stop_evidence and outcome == "reaped":
        with _held_tab_cleanup(host, tmp_path / "chrome", "session", "runner") as (
            tabs_entered,
            tabs_released,
            _,
        ):
            process.returncode = None
            polled = threading.Event()

            def poll():
                polled.set()
                return process.returncode

            process.poll.side_effect = poll
            watcher = asyncio.create_task(host._watch_runner("runner"))
            assert await asyncio.to_thread(polled.wait, 5)
            task = asyncio.create_task(
                host._handle_stop(HostStopRunnerFrame(request_id="stop", runner_id="runner"))
            )
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                release.set()
                await asyncio.wait_for(tabs_entered.wait(), timeout=5)
                process.returncode = 0
                await asyncio.wait_for(watcher, timeout=5)
                assert handle.stop_in_progress
                assert (
                    await host._session_stop_status("another-session", "runner")
                    == "teardown_in_progress"
                )
                assert (
                    await host._session_stop_status("session", "runner") == "teardown_in_progress"
                )
                assert not host._session_stops.has_confirmed_exit("session", "runner")
                assert not task.done()
                tabs_released.set()
                result = await asyncio.wait_for(task, timeout=5)
                assert result == HostStopRunnerResultFrame(request_id="stop", status="stopped")
                assert "exit_confirmed" not in encode_host_frame(result)
                assert await host._session_stop_status("session", "runner") == "stopped"
            finally:
                release.set()
                tabs_released.set()
                process.returncode = 0
                await asyncio.wait_for(asyncio.gather(task, watcher, return_exceptions=True), 10)
        return

    if joined_exit:
        process.returncode = None
        polled = threading.Event()

        def poll():
            polled.set()
            return process.returncode

        process.poll.side_effect = poll
        watcher = asyncio.create_task(host._watch_runner("runner"))
        assert await asyncio.to_thread(polled.wait, 5)
        shield = asyncio.shield

        def observe_before_join(awaitable):
            shielded = shield(awaitable)
            if not isinstance(awaitable, asyncio.Task) or (
                awaitable.get_coro().__qualname__ != "SessionStopTracking.finish.<locals>.complete"
            ):
                return shielded

            async def deliver():
                nonlocal require_joined_completion
                result = await shielded
                # Teardown has returned; hold its join until the real watcher observes exit.
                assert not handle.exit_observed_during_stop
                process.returncode = 0
                await asyncio.wait_for(watcher, timeout=5)
                assert handle.stop_in_progress and handle.exit_observed_during_stop
                assert not host._session_stops.has_confirmed_exit("session", "runner")
                if outcome == "join_replaced_exit":
                    host._runners["runner"] = _RunnerHandle(
                        Mock(spec=subprocess.Popen),
                        tmp_path / "replacement.log",
                        session_id="replacement",
                        stop_evidence=True,
                    )
                    host._session_stops.started("replacement", "runner")
                require_joined_completion = outcome == "join_exit" and stop_kind == "ordinary"
                return result

            return asyncio.create_task(deliver())

        monkeypatch.setattr(asyncio, "shield", observe_before_join)

    if outcome == "cancelled":
        process.poll.return_value = 0
        with _held_tab_cleanup(host, tmp_path / "chrome", "session", "runner") as (
            close_entered,
            close_released,
            close_cancelled,
        ):
            task = asyncio.create_task(
                host._handle_stop(HostStopRunnerFrame(request_id="stop", runner_id="runner"))
            )
            try:
                await asyncio.wait_for(close_entered.wait(), timeout=5)
                assert not handle.stop_in_progress
                task.cancel()
                await asyncio.wait_for(close_cancelled.wait(), timeout=5)
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert not host._session_stops._active
                assert not host._session_stops._active_sessions_by_runner
                assert not host._session_stops._stopped
                assert not host._session_stops._confirmed_exits
                assert not host._session_stops._unconfirmed
            finally:
                close_released.set()
                await asyncio.gather(task, return_exceptions=True)
        return

    with caplog.at_level(logging.INFO, logger="omnigent.host.connect"):
        if stop_kind == "ordinary":
            task = asyncio.create_task(
                host._handle_stop(
                    decode_host_frame(
                        encode_host_frame(
                            HostStopRunnerFrame(
                                request_id="stop", runner_id="runner", stop_evidence=stop_evidence
                            )
                        )
                    )
                )
            )
        elif stop_kind == "superseded":
            handle.stop_requested = handle.stop_in_progress = True
            host._session_stops.started("session", "runner")
            host._session_stops.stopping("session", "runner")
            host._spawn_superseded_stop("runner", handle, "session", stop_evidence=True)
            task = next(iter(host._runner_stop_tasks))
        else:
            spawn = loop.create_future()
            spawn.set_result((process, tmp_path / "runner.log"))
            task = asyncio.create_task(
                host._stop_abandoned_spawn(spawn, "session", "runner", stop_evidence=True)
            )
            host._runner_stop_tasks.add(task)
            task.add_done_callback(host._runner_stop_tasks.discard)
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            status = await host._handle_runner_status(
                HostRunnerStatusFrame(request_id="status", runner_id="runner")
            )
            assert status.status == "unknown"
            assert "runner" not in host._alive_runner_ids()
            assert host._session_stops.status("session", "runner") == (
                "teardown_in_progress" if stop_evidence else "running"
            )
            assert await host._session_stop_status("session", "runner") == (
                "teardown_in_progress" if stop_evidence else "unknown"
            )
            if stop_kind != "ordinary":
                assert await host._session_stop_status("other", "absent") == "unknown"
        finally:
            release.set()
            if stop_kind == "ordinary" and outcome == "error":
                with pytest.raises(OSError, match="runner termination failed"):
                    await task
                result = None
            else:
                result = await task
    if stop_kind == "ordinary" and outcome == "join_exit":
        assert joined_completion_checks > 0
    if stop_kind == "ordinary" and outcome != "error":
        assert result == HostStopRunnerResultFrame(
            request_id="stop",
            status="stopped",
            exit_confirmed=(outcome == "reaped") if stop_evidence else None,
        )
        assert decode_host_frame(encode_host_frame(result)) == result
        legacy = HostStopRunnerResultFrame(request_id="stop", status="stopped")
        assert "exit_confirmed" not in encode_host_frame(legacy)
        assert "stop_evidence" not in encode_host_frame(
            HostStopRunnerFrame(request_id="stop", runner_id="runner")
        )
    elif stop_kind == "superseded":
        assert result is None
        expected_log = (
            "Failed to stop superseded runner runner for session session"
            if outcome == "error"
            else "Stopped superseded runner runner for session session"
        )
        assert expected_log in caplog.text

    if outcome == "join_replaced_exit":
        assert not handle.stop_in_progress
        assert host._session_stops.status("session", "runner") == "unknown"
        assert not host._session_stops.has_confirmed_exit("session", "runner")
        assert host._session_stops.status("replacement", "runner") == "running"
        assert not host._session_stops.has_confirmed_exit("replacement", "runner")
        return
    assert "runner" not in host._runners
    assert not host._runner_stop_tasks
    assert not handle.stop_in_progress
    assert ("session", "runner") not in host._session_stops._active
    assert "runner" not in host._session_stops._active_sessions_by_runner
    confirmed = outcome in {"reaped", "join_exit"}
    assert host._session_stops.runner_may_be_running("runner") is not confirmed
    assert host._session_stops.status("session", "runner") == (
        "stopped" if confirmed else "unknown"
    )
    assert await host._session_stop_status("session", "runner") == (
        "stopped" if confirmed else "unknown"
    )
