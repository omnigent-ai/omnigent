"""Exact-generation teardown evidence survives acknowledgements and normal exits."""

import logging
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.host.session_stop_tracking import SessionStopTracking


@pytest.mark.parametrize("intentional", [False, True])
def test_stop_evidence_survives_exit_and_replacement(intentional: bool) -> None:
    tracking = SessionStopTracking()
    tracking.started("session", "first")
    assert tracking.status("session", "first") == "running"
    assert tracking.status("other", "first") == "unknown"
    assert tracking.status("session", "unseen") == "unknown"
    if intentional:
        tracking.stopping("session", "first")
        tracking.started("session", "replacement")
        assert tracking.status("session", "first") == "teardown_in_progress"
    tracking.completed("session", "first")
    assert tracking.status("session", "first") == "stopped"
    if intentional:
        assert tracking.status("session", "replacement") == "running"
    tracking.completed("session", "never-started")
    assert tracking.status("session", "never-started") == "unknown"


def test_completed_evidence_expires_and_evicts_by_count() -> None:
    now = [0.0]
    tracking = SessionStopTracking(timer=lambda: now[0])
    for index in range(1025):
        runner = str(index)
        tracking.started("session", runner)
        tracking.completed("session", runner)
    assert tracking.status("session", "0") == "unknown"
    assert tracking.status("session", "1") == "stopped"
    now[0] = 3601
    assert tracking.status("session", "1") == "unknown"
    tracking.started("session", "current")
    tracking.stopping("session", "current")
    now[0] += 3601
    assert tracking.status("session", "current") == "teardown_in_progress"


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
async def test_failed_teardown_clears_active_entry_without_stop_evidence(raises: bool) -> None:
    tracking = SessionStopTracking()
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
    assert tracking.status("session", "replacement") == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_kind", ["ordinary", "superseded"])
@pytest.mark.parametrize("timed_out", [False, True], ids=["reaped", "timeout"])
async def test_stop_outcomes_preserve_main_with_only_confirmed_evidence(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stop_kind: str, timed_out: bool
) -> None:
    import asyncio

    from omnigent.host.connect import HostProcess, _RunnerHandle
    from omnigent.host.frames import HostStopRunnerFrame, HostStopRunnerResultFrame

    process = Mock(spec=subprocess.Popen)
    process.poll.return_value = None
    process.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0),
        subprocess.TimeoutExpired(cmd="runner stop", timeout=5.0) if timed_out else 0,
    ]
    handle = _RunnerHandle(process, tmp_path / "runner.log", session_id="session")
    host = HostProcess.__new__(HostProcess)
    host._runners = {"runner": handle}
    host._session_stops = SessionStopTracking()
    host._session_stops.started("session", "runner")
    host._maintenance_janitor = None
    host._chrome_browser = None
    host._runner_stop_tasks = set()

    if stop_kind == "ordinary":
        result = await host._handle_stop(
            HostStopRunnerFrame(request_id="stop", runner_id="runner")
        )
        assert result == HostStopRunnerResultFrame(request_id="stop", status="stopped")
    else:
        handle.stop_requested = handle.stop_in_progress = True
        host._session_stops.stopping("session", "runner")
        with caplog.at_level(logging.INFO, logger="omnigent.host.connect"):
            host._spawn_superseded_stop("runner", handle, "session")
            await asyncio.gather(*host._runner_stop_tasks)
        assert "Stopped superseded runner runner for session session" in caplog.text

    assert "runner" not in host._runners
    assert not handle.stop_in_progress
    assert host._session_stops.status("session", "runner") == (
        "unknown" if timed_out else "stopped"
    )
