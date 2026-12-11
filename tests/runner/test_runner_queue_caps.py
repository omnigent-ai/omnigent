"""Guards the runner's event queue and sub-agent inbox caps: at capacity the oldest item drops.

Drives the real runner sites (sub-agent completion delivery and the event publish
route) with a small cap patched in, so the drop path runs as production calls it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import pytest

from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, subagent_work
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
)
from tests.runner.helpers import NullServerClient

_BOUNDED_LOGGER = "omnigent.runner.bounded_queue"


def _completed_entry(parent_session_id: str, index: int) -> subagent_work._SubagentWorkEntry:
    return subagent_work._SubagentWorkEntry(
        parent_session_id=parent_session_id,
        child_session_id=f"conv_child_{index}",
        work_id=f"subagent_{index}",
        agent="researcher",
        title=f"task {index}",
        status="completed",
        output=f"result {index}",
        completed_at=0.0,
    )


def _drain_outputs(inbox: asyncio.Queue[dict[str, Any]]) -> list[str]:
    outputs: list[str] = []
    while not inbox.empty():
        outputs.append(inbox.get_nowait()["output"])
    return outputs


def test_full_subagent_inbox_drops_oldest_and_keeps_newest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two silent completions, then three more into a 3-slot inbox keep only the newest three."""
    monkeypatch.setattr(subagent_work, "INBOX_CAP", 3)
    parent_session_id = f"conv_{uuid.uuid4().hex}"
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_session_id] = inbox
    try:
        with caplog.at_level(logging.WARNING, logger=_BOUNDED_LOGGER):
            for index in range(2):
                subagent_work._deliver_subagent_completion(
                    _completed_entry(parent_session_id, index)
                )
            assert caplog.records == []
            for index in range(2, 5):
                subagent_work._deliver_subagent_completion(
                    _completed_entry(parent_session_id, index)
                )
        assert _drain_outputs(inbox) == ["result 2", "result 3", "result 4"]
    finally:
        subagent_work._session_inboxes_ref.pop(parent_session_id, None)

    assert [record.getMessage() for record in caplog.records] == [
        f"Session {parent_session_id}'s sub-agent inbox is full at 3; "
        "dropped its oldest item (1 so far)"
    ]


@pytest.mark.asyncio
async def test_session_event_queue_drops_oldest_event_at_cap(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A child's status updates published to a full parent event queue drop its oldest item."""
    monkeypatch.setattr(runner_app, "EVENT_QUEUE_CAP", 3)
    parent_session_id = f"conv_{uuid.uuid4().hex}"
    child_session_id = f"conv_{uuid.uuid4().hex}"
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    subagent_work._session_inboxes_ref[parent_session_id] = asyncio.Queue()
    subagent_work.register_child_session(
        child_session_id,
        parent_session_id=parent_session_id,
        title="claude:impl",
        tool="claude",
        session_name="impl",
    )
    subagent_work.register_subagent_work(
        parent_session_id=parent_session_id,
        child_session_id=child_session_id,
        agent="claude-native",
        title="impl",
    )
    queue: asyncio.Queue[Any] = asyncio.Queue()
    runner_app._session_event_queues_ref[parent_session_id] = queue
    queue.put_nowait({"type": "test.marker", "index": 0})
    queue.put_nowait({"type": "test.marker", "index": 1})
    try:
        with caplog.at_level(logging.WARNING, logger=_BOUNDED_LOGGER):
            async with _runner_client(app) as client:
                # Each running or idle child status publishes one update to the parent's queue.
                for status in ("running", "idle"):
                    resp = await client.post(
                        f"/v1/sessions/{child_session_id}/events",
                        json={"type": "external_session_status", "data": {"status": status}},
                    )
                    assert resp.status_code == 204, resp.text
        retained = [queue.get_nowait() for _ in range(queue.qsize())]
    finally:
        subagent_work.unregister_subagent_work(child_session_id)
        subagent_work.unregister_child_session(child_session_id)
        subagent_work._session_inboxes_ref.pop(parent_session_id, None)
        runner_app._session_event_queues_ref.pop(parent_session_id, None)

    assert [item["type"] for item in retained] == [
        "test.marker",
        "session.child_session.updated",
        "session.child_session.updated",
    ]
    assert retained[0]["index"] == 1
    assert [record.getMessage() for record in caplog.records] == [
        f"Session {parent_session_id}'s event queue is full at 3; "
        "dropped its oldest item (1 so far)"
    ]


def test_inbox_warns_on_first_and_thousandth_drop_with_running_count(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With 1,003 completions into a 3-slot inbox there are 1,000 drops, warned at 1 and 1,000."""
    monkeypatch.setattr(subagent_work, "INBOX_CAP", 3)
    parent_session_id = f"conv_{uuid.uuid4().hex}"
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_session_id] = inbox
    try:
        with caplog.at_level(logging.WARNING, logger=_BOUNDED_LOGGER):
            for index in range(1003):
                subagent_work._deliver_subagent_completion(
                    _completed_entry(parent_session_id, index)
                )
        assert _drain_outputs(inbox) == ["result 1000", "result 1001", "result 1002"]
    finally:
        subagent_work._session_inboxes_ref.pop(parent_session_id, None)

    prefix = f"Session {parent_session_id}'s sub-agent inbox is full at 3; dropped its oldest item"
    assert [record.getMessage() for record in caplog.records] == [
        f"{prefix} (1 so far)",
        f"{prefix} (1000 so far)",
    ]


def test_forgetting_a_session_restarts_its_drop_count(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """After a session's queues are torn down, its next drop is counted from one again."""
    from omnigent.runner.bounded_queue import forget_bounded_queue_drops

    monkeypatch.setattr(subagent_work, "INBOX_CAP", 1)
    parent_session_id = f"conv_{uuid.uuid4().hex}"
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_session_id] = inbox
    try:
        with caplog.at_level(logging.WARNING, logger=_BOUNDED_LOGGER):
            for index in range(2):
                subagent_work._deliver_subagent_completion(
                    _completed_entry(parent_session_id, index)
                )
            forget_bounded_queue_drops(parent_session_id)
            subagent_work._deliver_subagent_completion(_completed_entry(parent_session_id, 2))
    finally:
        subagent_work._session_inboxes_ref.pop(parent_session_id, None)

    assert [record.getMessage().rsplit("(", 1)[1] for record in caplog.records] == [
        "1 so far)",
        "1 so far)",
    ]
