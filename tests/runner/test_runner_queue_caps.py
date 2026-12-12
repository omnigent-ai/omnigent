"""Guards the runner's event queue and sub-agent inbox caps: at capacity the oldest item drops.

Drives the real runner sites (sub-agent completion delivery and the event publish
route) with a small cap patched in, so the drop path runs as production calls it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

import pytest

from omnigent.runner import app as runner_app
from omnigent.runner import bounded_queue, create_runner_app, subagent_work, tool_dispatch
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


async def test_evicted_subagent_completions_release_their_work_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completions pushed out of a full inbox unregister their work, as draining them does."""
    monkeypatch.setattr(subagent_work, "INBOX_CAP", 2)
    parent_session_id = f"conv_{uuid.uuid4().hex}"
    child_session_ids = [f"conv_child_{uuid.uuid4().hex}" for _ in range(4)]
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    subagent_work._session_inboxes_ref[parent_session_id] = inbox
    try:
        for index, child_session_id in enumerate(child_session_ids):
            subagent_work.register_subagent_work(
                parent_session_id=parent_session_id,
                child_session_id=child_session_id,
                agent="researcher",
                title=f"task {index}",
            )
            subagent_work.mark_subagent_work_terminal(
                child_session_id,
                status="completed",
                output=f"result {index}",
                confirmed_completion=True,
            )
        # The two oldest completions were evicted, so their dispatches no longer hold output.
        assert [subagent_work.get_subagent_work(child) is None for child in child_session_ids] == [
            True,
            True,
            False,
            False,
        ]

        # Without a server client the drain fails closed and re-queues what it read.
        drained = await tool_dispatch._drain_inbox(inbox, conversation_id=parent_session_id)
        assert child_session_ids[2] in drained
        assert child_session_ids[3] in drained
        assert child_session_ids[0] not in drained
        assert inbox.qsize() == 2
        assert [subagent_work.get_subagent_work(child) is None for child in child_session_ids] == [
            True,
            True,
            False,
            False,
        ]

        # Correcting child 2's completion at capacity evicts its own queued result. The
        # replacement must keep the dispatch registered, and a repeat report must not requeue.
        corrected = subagent_work.mark_subagent_work_terminal(
            child_session_ids[2], status="failed", output="late failure"
        )
        assert corrected.delivered_now
        assert inbox.qsize() == 2
        assert subagent_work.get_subagent_work(child_session_ids[2]) is not None
        repeated = subagent_work.mark_subagent_work_terminal(
            child_session_ids[2], status="failed", output="late failure"
        )
        assert not repeated.delivered_now
        assert inbox.qsize() == 2
        queued = [inbox.get_nowait() for _ in range(2)]
        assert [(item["conversation_id"], item["status"]) for item in queued] == [
            (child_session_ids[3], "completed"),
            (child_session_ids[2], "failed"),
        ]
    finally:
        subagent_work._session_inboxes_ref.pop(parent_session_id, None)
        for child_session_id in child_session_ids:
            subagent_work.unregister_subagent_work(child_session_id)


async def test_late_async_cancellation_after_delete_does_not_recount_drops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending async tool cancelled by delete reports into a full, torn-down inbox uncounted."""
    monkeypatch.setattr(tool_dispatch, "INBOX_CAP", 1)

    async def _never_finishes(**_kwargs: Any) -> str:
        await asyncio.Event().wait()
        return "unreachable"

    monkeypatch.setattr(tool_dispatch, "execute_tool", _never_finishes)
    session_id = f"conv_{uuid.uuid4().hex}"
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    inbox.put_nowait({"type": "test.marker"})
    subagent_work._session_inboxes_ref[session_id] = inbox
    session_async_tasks = app.state.session_async_tasks.setdefault(session_id, {})
    handle = json.loads(
        tool_dispatch._spawn_async_tool(
            {"tool": "slow", "args": "{}"},
            session_inbox=inbox,
            session_async_tasks=session_async_tasks,
            server_client=None,
            terminal_registry=None,
            resource_registry=None,
            agent_spec=None,
            conversation_id=session_id,
            task_id=None,
            agent_id=None,
            agent_name=None,
            runner_workspace=None,
            mcp_manager=None,
            filesystem_registry=None,
        )
    )
    background_task, _cancel_event = session_async_tasks[handle["handle_id"]]
    await asyncio.sleep(0)  # let the background task reach its cancellation wait
    try:
        async with _runner_client(app) as client:
            resp = await client.delete(f"/v1/sessions/{session_id}")
            assert resp.status_code == 200, resp.text
        await background_task
    finally:
        subagent_work._session_inboxes_ref.pop(session_id, None)

    assert [key for key in bounded_queue._dropped_counts if key[1] == session_id] == []
