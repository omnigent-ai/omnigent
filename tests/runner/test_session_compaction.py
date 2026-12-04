"""Deferred self-compaction waits for turn settlement and owns its task lifecycle."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.responses import Response

from omnigent.runner.session_compaction import (
    SessionCompactionBusy,
    SessionCompactionQueue,
    compaction_admission_pending,
    mark_compaction_dispatched,
)
from tests._helpers.polling import poll_until_async

pytestmark = pytest.mark.asyncio

_SUPPORTED_HARNESSES = ("claude-sdk", "codex-native")


async def test_waits_for_turn_end_and_coalesces_requests() -> None:
    busy = True
    checked = asyncio.Event()

    def is_busy(_session_id: str) -> bool:
        checked.set()
        return busy

    compact = AsyncMock(return_value=Response(status_code=200))
    on_error = Mock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=is_busy,
        harness=lambda _session_id: "claude-sdk",
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=on_error,
        poll_interval_s=0.001,
    )
    try:
        result = queue.request("session-one")
        assert result["status"] == "queued"
        assert result["already_queued"] is False
        assert queue.request("session-one")["already_queued"] is True
        assert queue.has_pending
        await asyncio.wait_for(checked.wait(), timeout=1)
        compact.assert_not_awaited()

        busy = False
        await poll_until_async(lambda: not queue.has_pending, timeout_s=1, interval_s=0.001)
        compact.assert_awaited_once_with("session-one")
        on_error.assert_not_called()
    finally:
        await queue.cancel_all()


@pytest.mark.parametrize("harness", [None, "unknown-native"])
async def test_rejects_unsupported_harness_without_queueing(harness: str | None) -> None:
    compact = AsyncMock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=lambda _session_id: False,
        harness=lambda _session_id: harness,
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=Mock(),
    )
    assert "error" in queue.request("session-one")
    assert not queue.has_pending
    compact.assert_not_awaited()


async def test_rechecks_harness_when_the_turn_ends() -> None:
    harness = "claude-sdk"
    busy = True
    compact = AsyncMock()
    on_error = Mock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=lambda _session_id: busy,
        harness=lambda _session_id: harness,
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=on_error,
        poll_interval_s=0.001,
    )
    try:
        queue.request("session-one")
        harness = "openai-agents"
        busy = False
        await poll_until_async(lambda: not queue.has_pending, timeout_s=1, interval_s=0.001)
        compact.assert_not_awaited()
        session_id, error = on_error.call_args.args
        assert session_id == "session-one"
        assert isinstance(error, RuntimeError)
    finally:
        await queue.cancel_all()


@pytest.mark.parametrize("blocked_on", ["missing-idle", "ingest-contention", "ingest-wait"])
async def test_expired_request_releases_its_active_work_hold(blocked_on: str) -> None:
    async def wait_for_ingest(_session_id: str) -> Response:
        await asyncio.Event().wait()
        return Response(status_code=200)

    compact = AsyncMock(
        side_effect=wait_for_ingest if blocked_on == "ingest-wait" else SessionCompactionBusy
    )
    on_error = Mock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=lambda _session_id: blocked_on == "missing-idle",
        harness=lambda _session_id: "codex-native",
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=on_error,
        poll_interval_s=0.001,
        turn_wait_timeout_s=0.01,
    )
    try:
        queue.request("session-one")
        await poll_until_async(lambda: not queue.has_pending, timeout_s=1, interval_s=0.001)
        on_error.assert_called_once()
        session_id, error = on_error.call_args.args
        assert session_id == "session-one"
        assert isinstance(error, TimeoutError)
        if blocked_on == "missing-idle":
            compact.assert_not_awaited()
        else:
            compact.assert_awaited()
    finally:
        await queue.cancel_all()


async def test_retries_if_a_new_turn_wins_the_ingest_gate() -> None:
    busy = False
    attempted = asyncio.Event()
    calls = 0

    async def compact(_session_id: str) -> Response:
        nonlocal busy, calls
        calls += 1
        if calls == 1:
            busy = True
            attempted.set()
            raise SessionCompactionBusy
        return Response(status_code=200)

    on_error = Mock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=lambda _session_id: busy,
        harness=lambda _session_id: "codex-native",
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=on_error,
        poll_interval_s=0.001,
    )
    try:
        queue.request("session-one")
        await asyncio.wait_for(attempted.wait(), timeout=1)
        assert queue.has_pending
        assert calls == 1
        busy = False
        await poll_until_async(lambda: not queue.has_pending, timeout_s=1, interval_s=0.001)
        assert calls == 2
        on_error.assert_not_called()
    finally:
        await queue.cancel_all()


async def test_dispatch_finishes_after_its_admission_deadline() -> None:
    admitted = asyncio.Event()
    checked = asyncio.Event()
    finish = asyncio.Event()

    async def compact(_session_id: str) -> Response:
        assert compaction_admission_pending()
        mark_compaction_dispatched()
        assert not compaction_admission_pending()
        admitted.set()
        # A child must not inherit an expired admission scope on a later turn.
        await asyncio.create_task(asyncio.to_thread(mark_compaction_dispatched))
        await finish.wait()
        return Response(status_code=200)

    on_error = Mock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=lambda _session_id: False,
        harness=lambda _session_id: "codex-native",
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=on_error,
        turn_wait_timeout_s=0.01,
    )
    try:
        queue.request("session-one")
        await asyncio.wait_for(admitted.wait(), timeout=1)
        asyncio.get_running_loop().call_later(0.03, checked.set)
        await asyncio.wait_for(checked.wait(), timeout=1)
        assert queue.has_pending
        on_error.assert_not_called()
        finish.set()
        await poll_until_async(lambda: not queue.has_pending, timeout_s=1)
        on_error.assert_not_called()
    finally:
        finish.set()
        await queue.cancel_all()


@pytest.mark.parametrize(
    "failure", [Response(status_code=204), Response(status_code=503), OSError("failed")]
)
async def test_reports_control_failure_without_retrying(failure: Response | Exception) -> None:
    compact = AsyncMock(
        **(
            {"side_effect": failure}
            if isinstance(failure, Exception)
            else {"return_value": failure}
        )
    )
    on_error = Mock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=lambda _session_id: False,
        harness=lambda _session_id: "codex-native",
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=on_error,
    )
    queue.request("session-one")
    await poll_until_async(lambda: not queue.has_pending, timeout_s=1, interval_s=0.001)
    compact.assert_awaited_once_with("session-one")
    on_error.assert_called_once_with("session-one", failure)


async def test_cancellation_waits_for_dispatch_and_keeps_other_sessions() -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def compact(_session_id: str) -> Response:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return Response(status_code=200)

    on_error = Mock()
    queue = SessionCompactionQueue(
        compact=compact,
        busy=lambda session_id: session_id == "session-two",
        harness=lambda _session_id: "claude-sdk",
        supported_harnesses=_SUPPORTED_HARNESSES,
        on_error=on_error,
    )
    queue.request("session-one")
    queue.request("session-two")
    await asyncio.wait_for(started.wait(), timeout=1)
    await queue.cancel("session-one")
    assert stopped.is_set()
    assert queue.has_pending
    await queue.cancel_all()
    assert not queue.has_pending
    on_error.assert_not_called()
