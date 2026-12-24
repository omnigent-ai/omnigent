"""Exact-generation teardown evidence survives acknowledgements and normal exits."""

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
async def test_failed_teardown_stays_pending_until_a_successful_retry() -> None:
    tracking = SessionStopTracking()
    tracking.started("session", "runner")
    tracking.stopping("session", "runner")

    async def teardown(*, fail: bool) -> None:
        if fail:
            raise TimeoutError("termination incomplete")

    with pytest.raises(TimeoutError):
        await tracking.finish("session", "runner", teardown(fail=True))
    assert tracking.status("session", "runner") == "teardown_in_progress"
    await tracking.finish("session", "runner", teardown(fail=False))
    assert tracking.status("session", "runner") == "stopped"
