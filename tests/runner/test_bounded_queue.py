"""The runner's per-session queues drop their oldest item at the cap, loudly."""

import asyncio
import logging

import pytest

from omnigent.runner.bounded_queue import bounded_put


def test_a_full_queue_drops_its_oldest_item_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    queue: asyncio.Queue[int] = asyncio.Queue()
    with caplog.at_level(logging.WARNING, logger="omnigent.runner.bounded_queue"):
        for item in range(5):
            bounded_put(queue, item, cap=3, what="test queue", session_id="sess-bounded")
    assert [queue.get_nowait() for _ in range(queue.qsize())] == [2, 3, 4]
    # One warning for the first drop; later drops are counted until the next thousand.
    warnings = [record.getMessage() for record in caplog.records]
    assert warnings == [
        "Session sess-bounded's test queue is full at 3; dropped its oldest item (1 so far)"
    ]


def test_drop_counts_stay_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.runner import bounded_queue

    monkeypatch.setattr(bounded_queue, "_MAX_TRACKED", 2)
    monkeypatch.setattr(bounded_queue, "_dropped", {})
    for session in ("a", "b", "c"):
        queue: asyncio.Queue[int] = asyncio.Queue()
        bounded_put(queue, 1, cap=1, what="q", session_id=session)
        bounded_put(queue, 2, cap=1, what="q", session_id=session)
    assert list(bounded_queue._dropped) == [("q", "b"), ("q", "c")]
