"""Detached work retains ownership and logs failures without cancellation noise."""

import asyncio
import logging

import pytest

from omnigent.inner.async_utils import _background_tasks, track_background_task


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failure", "cancelled"])
async def test_track_background_task(outcome: str, caplog: pytest.LogCaptureFixture) -> None:
    async def work() -> None:
        if outcome == "failure":
            raise RuntimeError("Background work failed")

    task = asyncio.create_task(work())
    track_background_task(
        task, logger=logging.getLogger(__name__), failure_message="Detached work failed"
    )
    assert task in _background_tasks
    if outcome == "cancelled":
        task.cancel()
    await asyncio.wait({task})
    assert task not in _background_tasks
    assert ("Detached work failed" in caplog.text) is (outcome == "failure")
    if outcome == "failure":
        assert caplog.records[-1].exc_info is not None
        assert caplog.records[-1].exc_info[1] is task.exception()
    else:
        assert not [
            record
            for record in caplog.records
            if record.exc_info is not None
            or record.levelno >= logging.ERROR
            or "Exception in callback" in record.getMessage()
        ]
