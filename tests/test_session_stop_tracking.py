"""Exact-generation teardown evidence survives acknowledgements and normal exits."""

import logging
import subprocess
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.host.session_stop_tracking import SessionStopTracking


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
    ],
)
async def test_stop_outcomes_preserve_main_with_only_confirmed_evidence(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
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
    process.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0),
        subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0) if outcome == "timeout" else 0,
    ]
    launch_evidence = stop_evidence or outcome == "reaped"
    handle = _RunnerHandle(
        process, tmp_path / "runner.log", session_id="session", stop_evidence=launch_evidence
    )
    host = HostProcess.__new__(HostProcess)
    host._runners = {} if stop_kind == "abandoned" else {"runner": handle}
    host._session_stops = SessionStopTracking()
    if stop_kind != "abandoned" and launch_evidence:
        host._session_stops.started("session", "runner")
    host._maintenance_janitor = None
    host._chrome_browser = None
    host._runner_stop_tasks = set()
    host._pending_runner_launches = {}
    if stop_kind != "abandoned":
        assert await host._session_stop_status("other", "runner") == "unknown"

    if outcome == "cancelled":
        from types import SimpleNamespace

        close_released, close_cancelled = asyncio.Event(), asyncio.Event()

        async def close_tabs(*_args: object) -> None:
            entered.set()
            try:
                await close_released.wait()
            except asyncio.CancelledError:
                close_cancelled.set()
                raise

        process.poll.return_value = 0
        host._chrome_browser = SimpleNamespace(close_runner_tabs=close_tabs)
        task = asyncio.create_task(
            host._handle_stop(HostStopRunnerFrame(request_id="stop", runner_id="runner"))
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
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

    assert "runner" not in host._runners
    assert not host._runner_stop_tasks
    assert not handle.stop_in_progress
    assert ("session", "runner") not in host._session_stops._active
    assert "runner" not in host._session_stops._active_sessions_by_runner
    assert host._session_stops.runner_may_be_running("runner") is (outcome != "reaped")
    assert host._session_stops.status("session", "runner") == (
        "stopped" if outcome == "reaped" else "unknown"
    )
    assert await host._session_stop_status("session", "runner") == (
        "stopped" if outcome == "reaped" else "unknown"
    )
