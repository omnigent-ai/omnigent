"""Supervision tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    record_hook_event,
)
from omnigent.util.http_retry import RateLimitGate
from tests.harnesses.claude_native.forwarder._support import (
    _get_recorded_item_request,
    _start_recording_server,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_observer_stderr", [False, True])
async def test_forwarder_survives_unhandled_loop_exceptions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    slow_observer_stderr: bool,
) -> None:
    """
    A non-HTTP loop exception is logged and the next poll continues.

    This fails if a disk or parsing exception tears down the
    background forwarder task, which leaves the browser mirror frozen
    without surfacing a session event.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "survives-loop-error",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "after loop error"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    original_forward = forwarder._forward_available_items
    fail_once = True

    async def _fail_once_forward_available_items(
        **kwargs: Any,
    ) -> forwarder.TranscriptForwardState:
        """
        Raise once, then delegate to the real forwarder.

        :param kwargs: Keyword arguments passed by
            :func:`forward_claude_transcript_to_session`.
        :returns: Updated transcript forward state.
        """
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise PermissionError("state write failed")
        return await original_forward(**kwargs)

    monkeypatch.setattr(
        forwarder,
        "_forward_available_items",
        _fail_once_forward_available_items,
    )
    caplog.set_level(logging.ERROR, logger="omnigent.harnesses.claude_native.forwarder")

    observer_entered = asyncio.Event()
    release_observer = threading.Event()
    observer_finished = threading.Event()
    original_stat = Path.stat
    loop = asyncio.get_running_loop()

    def slow_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == bridge_dir / forwarder.OBSERVER_HOOK_STDERR_FILE:
            if slow_observer_stderr and not observer_finished.is_set():
                loop.call_soon_threadsafe(observer_entered.set)
                release_observer.wait(timeout=5.0)
                observer_finished.set()
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", slow_stat)

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        if slow_observer_stderr:
            await asyncio.wait_for(observer_entered.wait(), timeout=10.0)
            assert not observer_finished.is_set(), "observer file I/O blocked the event loop"
            release_observer.set()
        request = await _get_recorded_item_request(server)
    finally:
        release_observer.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert "Claude transcript forwarder loop failed" in caplog.text
    assert "session=conv_abc" in caplog.text
    assert str(bridge_dir) not in caplog.text
    assert request["body"]["type"] == "external_conversation_item"
    assert request["body"]["data"]["item_data"] == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "after loop error"}],
    }


@pytest.mark.asyncio
async def test_forwarder_logs_a_repeating_loop_failure_once_until_it_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A poll failing the same way over and over logs one traceback, not one per poll.

    This fails if every retry while host credentials are unavailable writes
    another ERROR traceback, which floods the runner log.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "after-repeated-loop-errors",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "after repeated loop errors"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )
    original_forward = forwarder._forward_available_items
    failures_left = 5

    async def _failing_forward_available_items(
        **kwargs: Any,
    ) -> forwarder.TranscriptForwardState:
        """
        Raise the same error a few times, then delegate to the real forwarder.

        :param kwargs: Keyword arguments passed by
            :func:`forward_claude_transcript_to_session`.
        :returns: Updated transcript forward state.
        """
        nonlocal failures_left
        if failures_left:
            failures_left -= 1
            raise RuntimeError("workspace credentials unavailable")
        return await original_forward(**kwargs)

    monkeypatch.setattr(
        forwarder,
        "_forward_available_items",
        _failing_forward_available_items,
    )
    caplog.set_level(logging.INFO, logger="omnigent.harnesses.claude_native.forwarder")

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        request = await _get_recorded_item_request(server)
        # The streak ends once the delivering poll finishes.
        async with asyncio.timeout(5.0):
            # Match the loop's own line: the item POST can also log a
            # "forward sync recovered after" line first.
            while "forwarder loop recovered after" not in caplog.text:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    failure_records = [
        record for record in caplog.records if "forwarder loop failed" in record.getMessage()
    ]
    assert len(failure_records) == 1
    assert failure_records[0].exc_info is not None
    assert "recovered after 5 failures; session=conv_abc" in caplog.text
    assert request["body"]["data"]["item_data"]["content"] == [
        {"type": "output_text", "text": "after repeated loop errors"}
    ]


def test_loop_retry_delay_doubles_per_failure_up_to_a_bound() -> None:
    """Consecutive loop failures back off from the poll interval to a fixed cap."""
    assert forwarder._loop_retry_delay_s(0.25, 0) == 0.25
    assert forwarder._loop_retry_delay_s(0.25, 1) == 0.5
    assert forwarder._loop_retry_delay_s(0.25, 3) == 2.0
    assert forwarder._loop_retry_delay_s(0.25, 1000) == forwarder._LOOP_FAILURE_MAX_BACKOFF_S


# ── supervise_forwarder ────────────────────────────────────────────


def _supervisor_kwargs(tmp_path: Path) -> dict[str, Any]:
    """
    Build the kwargs used to invoke :func:`supervise_forwarder` in tests.

    The supervisor passes these through to the (stubbed) forwarder
    coroutine; nothing here has to be a real running service since
    every test patches the forwarder.

    :param tmp_path: Pytest-provided temp directory used as the
        bridge dir argument.
    :returns: Dict of keyword arguments suitable for
        ``supervise_forwarder(**kwargs)``.
    """
    return {
        "base_url": "http://localhost:0",
        "headers": {},
        "session_id": "conv_abc",
        "bridge_dir": tmp_path,
        "agent_name": "claude",
        "start_at_end": False,
    }


@pytest.mark.asyncio
async def test_supervise_forwarder_restarts_after_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A non-cancellation exception in the forwarder restarts it.

    This is the case that left the chat view permanently desynced
    overnight: the forwarder task died inside its own
    ``async with httpx.AsyncClient`` block, the parent's
    ``await _attach_with_reconnect`` kept running, and no one
    restarted the forwarder. With the supervisor we expect a second
    call after the first one raises.
    """
    call_count = 0

    async def fake_forwarder(**_: Any) -> None:
        """Fake forwarder: crash on call 1, signal stop on call 2."""
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # RuntimeError stands in for the kinds of errors that can
            # escape the forwarder's inner ``except Exception`` (e.g.
            # something raised during the ``async with`` setup before
            # the per-iteration try block). The supervisor catches
            # Exception and restarts.
            raise RuntimeError("simulated unrecoverable crash")
        # CancelledError is the ONLY thing the supervisor re-raises,
        # so use it as the test's exit signal once we've verified
        # the restart happened.
        raise asyncio.CancelledError()

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        """Record sleeps without waiting."""
        sleeps.append(seconds)

    monkeypatch.setattr(forwarder, "forward_claude_transcript_to_session", fake_forwarder)
    monkeypatch.setattr(forwarder, "_supervisor_sleep", fake_sleep)

    with caplog.at_level(logging.WARNING, logger=forwarder.__name__):
        with pytest.raises(asyncio.CancelledError):
            await forwarder.supervise_forwarder(**_supervisor_kwargs(tmp_path))

    # 2 = first crash + restart. If the supervisor exited after the
    # first crash (the pre-fix behavior), call_count would be 1.
    assert call_count == 2, (
        f"Forwarder should have been called twice (initial + restart), "
        f"got {call_count}. If 1, the supervisor exited on crash "
        f"instead of restarting."
    )
    # One sleep ran — between the crash and the restart. The second
    # call raised CancelledError, which propagates immediately and
    # skips the post-iteration sleep.
    assert sleeps == [forwarder._SUPERVISOR_INITIAL_BACKOFF_S]
    assert "Claude transcript forwarder crashed" in caplog.text
    assert "session=conv_abc" in caplog.text
    assert str(tmp_path) not in caplog.text


@pytest.mark.asyncio
async def test_supervise_forwarder_propagates_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    :class:`asyncio.CancelledError` exits the supervisor without restarting.

    The parent's ``finally`` block relies on this: ``forwarder.cancel()``
    followed by ``await forwarder`` must complete promptly with a
    single CancelledError, not loop forever on restart.
    """
    call_count = 0
    forwarder_running = asyncio.Event()

    async def fake_forwarder(**_: Any) -> None:
        """Fake forwarder that announces it's running and then blocks."""
        nonlocal call_count
        call_count += 1
        forwarder_running.set()
        # Wait forever — let the test cancel us.
        await asyncio.Event().wait()

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        """Record sleeps; cancellation must NOT route through here."""
        sleeps.append(seconds)

    monkeypatch.setattr(forwarder, "forward_claude_transcript_to_session", fake_forwarder)
    monkeypatch.setattr(forwarder, "_supervisor_sleep", fake_sleep)

    supervisor_task = asyncio.create_task(
        forwarder.supervise_forwarder(**_supervisor_kwargs(tmp_path)),
    )
    # Wait until the fake forwarder is actually executing before
    # cancelling, so the cancellation hits inside the forwarder
    # call (the realistic path), not before it even starts.
    await asyncio.wait_for(forwarder_running.wait(), timeout=1.0)
    supervisor_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await supervisor_task

    # Forwarder ran exactly once and no backoff sleep happened —
    # cancellation skipped the restart path entirely.
    assert call_count == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_supervise_forwarder_backoff_grows_on_repeated_crashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Consecutive crashes use exponentially growing backoff, capped at the max.

    Prevents a fast-failing forwarder from POST-storming the Omnigent server
    or burning CPU on tight-loop restarts.
    """
    # 6 crashes is enough to walk past the cap: 1, 2, 4, 8, 16, 30
    # (the 6th would naively be 32 but the cap clamps it to 30).
    crash_budget = 6
    call_count = 0

    async def fake_forwarder(**_: Any) -> None:
        """Crash ``crash_budget`` times, then signal stop."""
        nonlocal call_count
        call_count += 1
        if call_count <= crash_budget:
            raise RuntimeError(f"simulated crash {call_count}")
        raise asyncio.CancelledError()

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        """Record sleep durations without waiting."""
        sleeps.append(seconds)

    # Pin monotonic so every run looks instantaneous and the
    # healthy-uptime reset branch never fires.
    monkeypatch.setattr(forwarder, "_supervisor_monotonic", lambda: 1000.0)
    monkeypatch.setattr(forwarder, "forward_claude_transcript_to_session", fake_forwarder)
    monkeypatch.setattr(forwarder, "_supervisor_sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await forwarder.supervise_forwarder(**_supervisor_kwargs(tmp_path))

    # 6 crashes → 6 sleeps with doubling backoff, last clamped to max.
    # If the cap isn't being applied, the 6th entry would be 32.0
    # instead of _SUPERVISOR_MAX_BACKOFF_S (30.0).
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, forwarder._SUPERVISOR_MAX_BACKOFF_S], (
        f"Backoff should double up to the {forwarder._SUPERVISOR_MAX_BACKOFF_S}s "
        f"cap; got {sleeps}."
    )


@pytest.mark.asyncio
async def test_supervise_forwarder_resets_backoff_after_healthy_uptime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A long-running forwarder that eventually crashes resets backoff.

    Without this, a forwarder that ran healthy for hours and then
    hit a transient blip would still wait the full 30s before
    restarting — penalizing successful long runs as if they were
    a crash-loop.
    """
    healthy_threshold = forwarder._SUPERVISOR_HEALTHY_UPTIME_S
    call_count = 0
    # The supervisor calls _supervisor_monotonic() twice per
    # iteration: once at run_started_at, once at run_duration_s.
    # We feed 4 iterations × 2 readings = 8 values, with run 3
    # crossing the healthy threshold.
    monotonic_values = iter(
        [
            # Run 1: short-lived (1s uptime). Backoff stays at initial.
            0.0,
            1.0,
            # Run 2: short-lived (1s uptime). Backoff doubles.
            10.0,
            11.0,
            # Run 3: long-lived (>= threshold). Backoff resets after
            # this iteration completes.
            20.0,
            20.0 + healthy_threshold + 1.0,
            # Run 4: short-lived. Should sleep the post-reset initial
            # value, not the doubled-from-run-3 value.
            200.0,
            201.0,
        ],
    )

    async def fake_forwarder(**_: Any) -> None:
        """Crash 3 times to drive the reset, then signal stop on call 4."""
        nonlocal call_count
        call_count += 1
        if call_count >= 4:
            raise asyncio.CancelledError()
        raise RuntimeError(f"simulated crash {call_count}")

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        """Record backoff durations."""
        sleeps.append(seconds)

    monkeypatch.setattr(forwarder, "_supervisor_monotonic", lambda: next(monotonic_values))
    monkeypatch.setattr(forwarder, "forward_claude_transcript_to_session", fake_forwarder)
    monkeypatch.setattr(forwarder, "_supervisor_sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await forwarder.supervise_forwarder(**_supervisor_kwargs(tmp_path))

    # Run 1 → sleep 1 (initial). Backoff grows to 2.
    # Run 2 → sleep 2. Backoff grows to 4.
    # Run 3 → healthy, backoff resets to initial BEFORE sleep, then
    #         doubles to 2 after sleep — so sleep value is the initial.
    # Run 4 (CancelledError) → propagates, no further sleep.
    # If the reset branch didn't fire, run 3's sleep would be 4.0
    # instead of 1.0.
    assert sleeps == [
        1.0,
        2.0,
        forwarder._SUPERVISOR_INITIAL_BACKOFF_S,
    ], (
        f"Healthy uptime should reset backoff before the post-iteration sleep; "
        f"got {sleeps}. If the third entry is 4.0, the reset branch is not firing."
    )


@pytest.mark.parametrize(
    "raised_exc",
    [SystemExit("shutdown"), KeyboardInterrupt()],
    ids=["SystemExit", "KeyboardInterrupt"],
)
@pytest.mark.asyncio
async def test_supervise_forwarder_propagates_process_shutdown_signals(
    raised_exc: BaseException,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    :class:`BaseException` subclasses used for shutdown are not swallowed.

    The supervisor only restarts on :class:`Exception`. Process-level
    signals (``KeyboardInterrupt`` from Ctrl-C, ``SystemExit`` from
    ``sys.exit()``) must propagate so the wrapper CLI shuts down
    promptly instead of looping inside an "unkillable" supervisor.
    """
    call_count = 0

    async def fake_forwarder(**_: Any) -> None:
        """Raise the shutdown signal under test on the first call."""
        nonlocal call_count
        call_count += 1
        raise raised_exc

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        """Record sleeps; this path should never be reached."""
        sleeps.append(seconds)

    monkeypatch.setattr(forwarder, "forward_claude_transcript_to_session", fake_forwarder)
    monkeypatch.setattr(forwarder, "_supervisor_sleep", fake_sleep)

    with pytest.raises(type(raised_exc)):
        await forwarder.supervise_forwarder(**_supervisor_kwargs(tmp_path))

    # Forwarder ran exactly once and no backoff sleep happened — the
    # shutdown signal propagated through the supervisor without a
    # restart attempt. If call_count is 2+, the supervisor swallowed
    # the signal (the regression).
    assert call_count == 1
    assert sleeps == []


# _PostRetryTracker: bounded subagent_delivery_not_confirmed retries (L2)
# ---------------------------------------------------------------------------


def _http_status_error(status_code: int, body: object) -> httpx.HTTPStatusError:
    """Build an httpx.HTTPStatusError whose response.json() returns `body`."""
    request = httpx.Request("POST", "http://omnigent/v1/sessions/conv_x/events")
    content = json.dumps(body).encode() if body is not None else b""
    response = httpx.Response(status_code, request=request, content=content)
    return httpx.HTTPStatusError("rejected", request=request, response=response)


def test_subagent_delivery_not_confirmed_503_exhausts_after_budget() -> None:
    tracker = forwarder._PostRetryTracker(max_not_confirmed_attempts=3)
    exc = _http_status_error(
        503, {"error": "subagent_delivery_not_confirmed", "reason": "missing_work_entry"}
    )
    # Attempts 1 and 2 keep retrying...
    assert tracker.record_failure("k", exc, session_id="conv_retry").exhausted is False
    assert tracker.record_failure("k", exc, session_id="conv_retry").exhausted is False
    # ...attempt 3 hits the not-confirmed budget and gives up.
    assert tracker.record_failure("k", exc, session_id="conv_retry").exhausted is True


@pytest.mark.parametrize(
    "body",
    [
        {"error": "internal_error"},
        {"error": {"code": "runner_unavailable", "message": "Could not reach runner"}},
    ],
)
def test_generic_503_without_not_confirmed_body_never_exhausts(body: object) -> None:
    tracker = forwarder._PostRetryTracker(max_not_confirmed_attempts=3)
    exc = _http_status_error(503, body)
    for _ in range(10):
        assert tracker.record_failure("k", exc, session_id="conv_retry").exhausted is False


def test_unbounded_transient_retries_keep_delay_capped_without_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A transport-level failure is neither permanent nor not-confirmed, so it
    # retries with no give-up budget and `attempts` grows without bound. The
    # backoff exponent must be clamped before `2 ** n` is evaluated: min()
    # computes both operands, so an unclamped exponent overflows float at
    # attempt ~1025 and raises OverflowError out of record_failure.
    # The top of the jitter range is the unjittered schedule.
    monkeypatch.setattr("omnigent.util.http_retry.random.random", lambda: 1.0)
    tracker = forwarder._PostRetryTracker(base_delay_s=1.0, max_delay_s=30.0)
    exc = httpx.RequestError("Databricks token refresh returned no token")
    for _ in range(2000):
        decision = tracker.record_failure("k", exc, session_id="conv_retry")
        assert decision.exhausted is False
        assert decision.delay_s <= 30.0
    # The schedule still saturates at the cap instead of decaying.
    assert decision.delay_s == 30.0


def test_backoff_schedule_unchanged_below_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("omnigent.util.http_retry.random.random", lambda: 1.0)
    tracker = forwarder._PostRetryTracker(base_delay_s=1.0, max_delay_s=30.0)
    exc = httpx.RequestError("boom")
    delays = [tracker.record_failure("k", exc, session_id="conv_retry").delay_s for _ in range(6)]
    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


def test_rate_limited_posts_wait_for_retry_after_and_spread_out() -> None:
    """A 429's Retry-After sets the wait; every wait is jittered so sessions don't sync."""
    request = httpx.Request("POST", "http://omnigent/v1/sessions/conv_x/events")
    limited = httpx.HTTPStatusError(
        "rate limited",
        request=request,
        response=httpx.Response(429, request=request, headers={"Retry-After": "6"}),
    )
    waits = [
        forwarder._PostRetryTracker().record_failure("k", limited, session_id="conv_retry").delay_s
        for _ in range(20)
    ]
    assert all(6.0 <= wait_s <= 7.2 for wait_s in waits)
    assert len(set(waits)) > 1
    transport = [
        forwarder._PostRetryTracker(base_delay_s=1.0)
        .record_failure("k", httpx.ConnectError("boom"), session_id="conv_retry")
        .delay_s
        for _ in range(20)
    ]
    assert all(0.5 <= wait_s <= 1.0 for wait_s in transport)
    assert len(set(transport)) > 1


def test_a_repeated_short_retry_after_still_backs_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """A short Retry-After is a floor: repeated 429s keep backing off past it."""
    monkeypatch.setattr("omnigent.util.http_retry.random.random", lambda: 0.0)
    request = httpx.Request("POST", "http://omnigent/v1/sessions/conv_x/events")
    limited = httpx.HTTPStatusError(
        "rate limited",
        request=request,
        response=httpx.Response(429, request=request, headers={"Retry-After": "1"}),
    )
    tracker = forwarder._PostRetryTracker(base_delay_s=1.0, max_delay_s=30.0)
    delays = [
        tracker.record_failure("k", limited, session_id="conv_retry").delay_s for _ in range(6)
    ]
    # The larger of the 1 s hint and half the doubling step (1, 2, 4, 8, 16, 30 s).
    assert delays == [1.0, 1.0, 2.0, 4.0, 8.0, 15.0]


def test_trackers_sharing_a_rate_limit_gate_back_off_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 on one lane holds the others, keeps doubling to 60 s, and a success resets it."""
    monkeypatch.setattr("omnigent.util.http_retry.random.random", lambda: 1.0)
    request = httpx.Request("POST", "http://omnigent/v1/sessions/conv_x/events")
    limited = httpx.HTTPStatusError(
        "rate limited", request=request, response=httpx.Response(429, request=request)
    )
    gate = RateLimitGate()
    items = forwarder._PostRetryTracker(rate_limit_gate=gate)
    statuses = forwarder._PostRetryTracker(rate_limit_gate=gate)

    assert statuses.retry_delay_s("status:idle") is None
    assert items.record_failure("item:a", limited, session_id="conv_retry").delay_s == 1.0
    # The status lane hasn't failed itself, but waits out the item lane's rate limit.
    held = statuses.retry_delay_s("status:idle")
    assert held is not None and 0.9 < held <= 1.0
    # Its own 429 continues the shared backoff instead of starting over at 1 s, and the
    # backoff grows past the 30 s per-lane cap to 60 s.
    delays = [
        statuses.record_failure("status:idle", limited, session_id="conv_retry").delay_s
        for _ in range(7)
    ]
    assert delays == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
    items.clear("item:a")
    assert items.record_failure("item:b", limited, session_id="conv_retry").delay_s == 1.0


def test_a_rate_limit_that_exhausts_a_key_still_closes_the_shared_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch's last allowed attempt hitting a 429 still holds back the session's other posts."""
    monkeypatch.setattr("omnigent.util.http_retry.random.random", lambda: 1.0)
    request = httpx.Request("POST", "http://omnigent/v1/sessions/conv_x/events")
    limited = httpx.HTTPStatusError(
        "rate limited", request=request, response=httpx.Response(429, request=request)
    )
    gate = RateLimitGate()
    batches = forwarder._PostRetryTracker(rate_limit_gate=gate)

    decision = batches.record_failure(
        "subagent-batch:a", limited, session_id="conv_retry", max_transient_attempts=1
    )

    assert decision.exhausted is True
    assert 0.9 < gate.remaining_s() <= 1.0


def test_permanent_4xx_still_exhausts_at_three() -> None:
    tracker = forwarder._PostRetryTracker(max_permanent_attempts=3)
    exc = _http_status_error(400, {"error": "bad_request"})
    assert tracker.record_failure("k", exc, session_id="conv_retry").exhausted is False
    assert tracker.record_failure("k", exc, session_id="conv_retry").exhausted is False
    assert tracker.record_failure("k", exc, session_id="conv_retry").exhausted is True


def _budget_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[float], forwarder._PostRetryTracker]:
    """A tracker with a 60 s retry budget, on a clock the test moves by hand from 100 s."""
    now = [100.0]
    monkeypatch.setattr(forwarder.time, "monotonic", lambda: now[0])
    forwarder._reset_forward_health()
    return now, forwarder._PostRetryTracker(transient_budget_s=60.0)


_FAILED = _http_status_error(500, {"detail": "Internal Server Error"})
_LIMITED = _http_status_error(429, {"error": {"code": "rate_limited"}})
_UNAVAILABLE = _http_status_error(503, {"detail": "Service Unavailable"})
_REJECTED = _http_status_error(400, {"detail": "Bad Request"})


def _fail(tracker: forwarder._PostRetryTracker, exc: httpx.HTTPStatusError = _FAILED) -> bool:
    return tracker.record_failure("line", exc, session_id="conv_retry").exhausted


def _posts_get_through(
    tracker: forwarder._PostRetryTracker, now: list[float], seconds: int
) -> None:
    """Other posts are confirmed once a second for *seconds*: healthy for seconds - 1."""
    for _ in range(seconds):
        now[0] += 1.0
        tracker.clear("other")


def test_a_stuck_event_is_given_up_after_its_budget_while_other_posts_get_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One event that keeps failing while other posts get through stops after the budget."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    _posts_get_through(tracker, now, 61)
    now[0] += 1.0
    decision = tracker.record_failure("line", _FAILED, session_id="conv_retry")
    assert decision.exhausted is True
    assert decision.permanent is False
    assert forwarder._exhausted_cause(decision) == (
        "transient HTTP failures that outlasted the retry budget"
    )


def test_an_outage_never_counts_toward_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through an outage longer than the budget, and one failure right after it, the event
    is never given up."""
    now, tracker = _budget_tracker(monkeypatch)
    for _ in range(10):  # a 300 s outage: nothing gets through
        assert _fail(tracker) is False
        now[0] += 30.0
    tracker.clear("other")  # the server is back
    now[0] += 1.0
    assert _fail(tracker) is False


def test_a_nearly_used_up_budget_is_not_finished_by_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edges of an outage don't count: not the stretch after the last post that got
    through before it, nor the one before the first post after it."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    _posts_get_through(tracker, now, 59)
    now[0] += 1.0
    assert _fail(tracker) is False  # 58 s of the 60 s budget used
    now[0] += 1.0
    tracker.clear("other")  # one more post gets through, then the outage starts
    for _ in range(10):
        now[0] += 30.0
        assert _fail(tracker) is False
    now[0] += 10.0
    tracker.clear("other")  # the server is back, and the event fails once more
    now[0] += 1.0
    assert _fail(tracker) is False


def test_an_outage_between_two_confirmed_posts_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Posts that fail between two confirmed ones break the healthy stretch, so a short outage
    inside one of the event's retry gaps doesn't count either."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    _posts_get_through(tracker, now, 53)
    now[0] += 1.0
    assert _fail(tracker) is False  # 52 s of the 60 s budget used
    now[0] += 1.0
    tracker.clear("other")
    for _ in range(3):  # then other posts fail for a few seconds
        now[0] += 2.0
        tracker.record_failure("other", _UNAVAILABLE, session_id="conv_retry")
    now[0] += 2.0
    tracker.clear("other")  # the server is back
    now[0] += 1.0
    assert _fail(tracker) is False


def test_an_outage_no_post_noticed_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A long gap between two confirmed posts isn't counted as healthy, so an outage that only
    untracked posts saw can't finish a nearly used-up budget."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    _posts_get_through(tracker, now, 59)
    now[0] += 1.0
    assert _fail(tracker) is False  # 58 s used
    now[0] += 1.0
    tracker.clear("other")
    now[0] += 28.0  # nothing tracked is posted for 28 s
    tracker.clear("other")
    now[0] += 1.0
    assert _fail(tracker) is False


def _delay(
    tracker: forwarder._PostRetryTracker,
    exc: httpx.HTTPStatusError = _FAILED,
    *,
    give_up_after_budget: bool = True,
) -> float:
    decision = tracker.record_failure(
        "line", exc, session_id="conv_retry", give_up_after_budget=give_up_after_budget
    )
    assert decision.exhausted is False
    return decision.delay_s


def test_an_event_failing_past_its_budget_retries_in_the_slow_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing else posting, no healthy time accrues, so the event is never given up;
    once it has failed for the budget in wall time it retries every 300 s, give or take 25%."""
    now, tracker = _budget_tracker(monkeypatch)
    delays = []
    for _ in range(12):  # failures 59 s, then 1 s, apart: over the budget from the 3rd on
        delays.append(_delay(tracker))
        now[0] += 59.0 if len(delays) == 1 else 1.0
    assert all(delay <= 30.0 for delay in delays[:2]), delays
    assert all(225.0 <= delay <= 375.0 for delay in delays[2:]), delays
    assert len({round(delay, 3) for delay in delays[2:]}) > 1, "slow-lane waits aren't jittered"
    assert tracker.has_retry_state("line")


def test_a_rate_limit_restarts_the_slow_lane_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 isn't specific to the event, so only failures after it count toward the slow lane."""
    now, tracker = _budget_tracker(monkeypatch)
    _delay(tracker)
    now[0] += 50.0
    _delay(tracker, _LIMITED)
    now[0] += 15.0
    assert _delay(tracker) <= 30.0  # 65 s since the first failure, 0 s since the 429
    now[0] += 61.0
    assert _delay(tracker) >= 225.0


def test_the_slow_lane_skips_permanent_rejections_and_posts_that_must_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post retried until it lands keeps its backoff cap, and a permanent rejection keeps
    its few quick retries."""
    now, tracker = _budget_tracker(monkeypatch)
    _delay(tracker, give_up_after_budget=False)
    now[0] += 61.0
    assert _delay(tracker, give_up_after_budget=False) <= 30.0
    rejected = forwarder._PostRetryTracker(transient_budget_s=60.0, max_permanent_attempts=3)
    rejected.record_failure("line", _REJECTED, session_id="conv_retry")
    now[0] += 61.0
    assert rejected.record_failure("line", _REJECTED, session_id="conv_retry").delay_s <= 30.0


def test_the_slow_lane_interval_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_NATIVE_POST_IDLE_RETRY_S", "40")
    now, tracker = _budget_tracker(monkeypatch)
    _delay(tracker)
    now[0] += 61.0
    assert 30.0 <= _delay(tracker) <= 50.0
    monkeypatch.setenv("OMNIGENT_NATIVE_POST_IDLE_RETRY_S", "soon")
    assert forwarder._post_idle_retry_s() == 300.0


def test_an_event_in_the_slow_lane_is_still_given_up_once_other_posts_get_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slow lane only spaces retries out; the budget of healthy time still applies."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    now[0] += 61.0
    assert _fail(tracker) is False  # in the slow lane, with no healthy time yet
    _posts_get_through(tracker, now, 62)
    assert _fail(tracker) is True


def test_an_event_past_its_budget_keeps_the_backoff_cap_while_other_posts_get_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Healthy time since the last failure means the session isn't idle: the budget of healthy
    time is running, so the event keeps its pace toward being given up."""
    now, tracker = _budget_tracker(monkeypatch)
    _delay(tracker)
    _posts_get_through(tracker, now, 30)
    now[0] += 40.0  # 70 s since the first failure; 29 s of healthy time used
    assert _delay(tracker) <= 30.0
    now[0] += 1.0
    assert _delay(tracker) >= 225.0  # nothing got through since: idle again


def test_an_event_in_the_slow_lane_retries_soon_once_another_post_gets_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an outage lifts, the first confirmed post wakes the event from the slow lane: it
    retries at its plain backoff rather than wait out the lane."""
    now, tracker = _budget_tracker(monkeypatch)
    _delay(tracker)
    now[0] += 61.0
    assert _delay(tracker) >= 225.0
    now[0] += 31.0
    assert tracker.retry_delay_s("line") is not None  # still waiting out the lane
    tracker.clear("other")
    assert tracker.retry_delay_s("line") is None


def test_a_woken_child_retry_no_longer_holds_back_its_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sub-agent's ordered backlog waits on any pending ``subagent_item:`` retry; once a post
    is confirmed, that wait ends at the plain backoff too, not the slow lane's."""
    now, tracker = _budget_tracker(monkeypatch)
    key = "subagent_item:agent-1:line-1"
    tracker.record_failure(key, _FAILED, session_id="conv_retry")
    now[0] += 61.0
    assert tracker.record_failure(key, _FAILED, session_id="conv_retry").delay_s >= 225.0
    now[0] += 31.0
    assert tracker.has_pending_retry_prefix("subagent_item:agent-1:")
    tracker.clear("other")
    assert not tracker.has_pending_retry_prefix("subagent_item:agent-1:")


def test_another_posts_rate_limit_wait_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 on another post holds the session's posts back, and that wait doesn't count
    toward this event's budget."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    _posts_get_through(tracker, now, 54)
    now[0] += 1.0
    assert _fail(tracker) is False  # 53 s used
    now[0] += 1.0
    tracker.clear("other")
    now[0] += 1.0
    tracker.record_failure("other", _LIMITED, session_id="conv_retry")
    now[0] += 5.0
    tracker.clear("other")  # the wait is over
    now[0] += 1.0
    tracker.clear("other")  # and posts are getting through again
    now[0] += 1.0
    assert _fail(tracker) is False  # only the last second counted: 54 s


def test_a_rate_limit_and_its_wait_never_count_toward_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 isn't specific to one event: it's never given up, and neither the stretch up to
    it nor its wait counts, even near the end of the budget."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    _posts_get_through(tracker, now, 51)
    now[0] += 1.0
    assert _fail(tracker) is False  # 50 s used
    for _ in range(10):  # 300 s of 429s while other posts get through
        _posts_get_through(tracker, now, 29)
        now[0] += 1.0
        assert _fail(tracker, _LIMITED) is False
    _posts_get_through(tracker, now, 100)  # other posts get through during the last wait
    now[0] += 1.0
    assert _fail(tracker) is False  # the wait after the 429 didn't count
    # The budget still runs once the event fails on its own again.
    _posts_get_through(tracker, now, 11)
    now[0] += 1.0
    assert _fail(tracker) is True


def test_time_before_a_rejection_does_not_count_toward_the_transient_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Time before a permanent rejection doesn't count toward the transient budget, so a 500
    after two rejections isn't given up for it."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker, _REJECTED) is False
    _posts_get_through(tracker, now, 71)
    now[0] += 1.0
    assert _fail(tracker, _REJECTED) is False  # 2 of 3 rejections
    now[0] += 1.0
    assert _fail(tracker) is False


def test_an_unconfirmed_delivery_does_not_count_as_getting_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a confirmed delivery shows that posts are getting through."""
    now, tracker = _budget_tracker(monkeypatch)
    assert _fail(tracker) is False
    for _ in range(61):
        now[0] += 1.0
        tracker.clear("other", delivered=False)  # sent, but its delivery wasn't confirmed
    now[0] += 1.0
    assert _fail(tracker) is False


def test_the_retry_budget_reads_its_environment_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests and operators can set the budget; an unusable value falls back to 30 min."""
    monkeypatch.setenv("OMNIGENT_NATIVE_POST_RETRY_BUDGET_S", "20")
    assert forwarder._PostRetryTracker()._transient_budget_s == 20.0
    monkeypatch.setenv("OMNIGENT_NATIVE_POST_RETRY_BUDGET_S", "soon")
    assert forwarder._PostRetryTracker()._transient_budget_s == 1800.0


def test_is_subagent_delivery_not_confirmed_classifier() -> None:
    yes = _http_status_error(503, {"error": "subagent_delivery_not_confirmed"})
    no_status = _http_status_error(500, {"error": "subagent_delivery_not_confirmed"})
    no_body = _http_status_error(503, {"error": "something_else"})
    relayed_error = {
        "code": "runner_unavailable",
        "message": "Runner rejected external_session_status 'idle' with status 503: "
        '{"error":"subagent_delivery_not_confirmed","reason":"missing_parent_inbox"}',
    }
    relayed = _http_status_error(503, {"error": relayed_error})
    other_code = _http_status_error(503, {"error": {**relayed_error, "code": "internal_error"}})
    assert forwarder._is_subagent_delivery_not_confirmed(yes) is True
    assert forwarder._is_subagent_delivery_not_confirmed(relayed) is True
    assert forwarder._is_subagent_delivery_not_confirmed(no_status) is False
    assert forwarder._is_subagent_delivery_not_confirmed(no_body) is False
    assert forwarder._is_subagent_delivery_not_confirmed(other_code) is False
    assert forwarder._is_subagent_delivery_not_confirmed(httpx.ConnectError("boom")) is False


@pytest.mark.asyncio
async def test_forward_progress_timeout_resets_after_each_response() -> None:
    """A healthy long drain is not cancelled while responses keep arriving."""

    async def handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.06)
        return httpx.Response(202, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://ap"
    ) as client:
        async with forwarder._forward_progress_timeout(client, 0.1):
            for _ in range(3):
                await client.post("/events", json={})


@pytest.mark.asyncio
async def test_forward_loop_deadline_unsticks_a_stalled_iteration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A stalled await inside one poll iteration is cancelled and the loop resumes.

    A silent stall in any forwarding stage used to stop mirroring, status
    events and the pane busy signal forever — with zero log output — and
    the pane reaper then killed the live session an hour later. The
    iteration deadline converts such a stall into a logged, bounded
    hiccup: the stuck await is cancelled (the warning's traceback names
    it) and the next iteration proceeds.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    monkeypatch.setattr(forwarder, "_FORWARD_LOOP_STALL_DEADLINE_S", 0.2)
    ensure_calls: list[int] = []
    real_ensure = forwarder._ensure_hook_state

    async def _stalls_on_first_call(*args: Any, **kwargs: Any) -> Any:
        ensure_calls.append(len(ensure_calls) + 1)
        if len(ensure_calls) == 1:
            await asyncio.Event().wait()
        return await real_ensure(*args, **kwargs)

    monkeypatch.setattr(forwarder, "_ensure_hook_state", _stalls_on_first_call)
    monkeypatch.setattr(forwarder._logger, "handlers", [caplog.handler])
    monkeypatch.setattr(forwarder._logger, "propagate", False)

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.claude_native.forwarder"):
        task = asyncio.create_task(
            forwarder.forward_claude_transcript_to_session(
                base_url="http://127.0.0.1:9",
                headers={},
                session_id="conv_stall",
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                start_at_end=False,
                poll_interval_s=0.01,
            )
        )
        try:

            async def _second_iteration_ran() -> None:
                while len(ensure_calls) < 2:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(_second_iteration_ran(), timeout=5.0)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    stall_warnings = [r for r in caplog.records if "made no live progress" in r.getMessage()]
    assert stall_warnings, "the deadline trip must be loudly logged, never silent"
    # The warning's traceback names the stalled await for next-time forensics.
    assert stall_warnings[0].exc_info is not None
