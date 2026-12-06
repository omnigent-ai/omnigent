"""Bounded delivery across the plane boundary and unchanged local hooks."""

import asyncio
from typing import Any

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.planes.api import CostEvent, SessionEventsRequest, TurnEndedEvent
from omnigent.planes.session_events import SessionEventSender
from tests._helpers.statements import recorded_statements
from tests.factory.test_notifications import _Board


class _Transport:
    """The remote plane boundary, with a switch for a lost request."""

    def __init__(self) -> None:
        self.batches: list[tuple[str, SessionEventsRequest]] = []
        self.received = asyncio.Event()
        self.lost = False

    async def send(self, project_id: str, request: SessionEventsRequest) -> None:
        self.batches.append((project_id, request))
        self.received.set()
        if self.lost:
            raise TimeoutError


def _event(index: int) -> TurnEndedEvent:
    return TurnEndedEvent(session_id=str(index), owner_id=None, status="completed", at=1)


@pytest.mark.asyncio
async def test_overflow_preserves_newest_events_and_workspace_groups() -> None:
    # Overflow and mixed tenants interact across flushes, beyond a single enqueue's diff.
    transport = _Transport()
    sender = SessionEventSender(transport)
    for index in range(1051):
        with workspace_scope(index % 2):
            sender.enqueue(f"project-{index % 3}", _event(index))
    assert sender.dropped == 51
    await sender.flush()
    events = [
        (project, request.workspace_id, event)
        for project, request in transport.batches
        for event in request.events
    ]
    assert sorted(int(event.session_id) for _, _, event in events) == list(range(51, 1051))
    assert all(project == f"project-{int(event.session_id) % 3}" for project, _, event in events)
    assert all(workspace == int(event.session_id) % 2 for _, workspace, event in events)
    assert all(len(request.events) <= 50 for _, request in transport.batches)
    transport.lost = True
    sender.enqueue("project", _event(1051))
    await sender.flush()
    assert sender.lost == 1
    sent = len(transport.batches)
    await sender.flush()
    assert len(transport.batches) == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 50])
async def test_flushes_at_threshold_or_after_one_second(count: int) -> None:
    # A real loop catches missed cross-thread wakes and the timer's low-traffic path.
    transport = _Transport()
    sender = SessionEventSender(transport)
    sender.start()
    try:
        for index in range(count):
            await asyncio.to_thread(sender.enqueue, "project", _event(index))
        await asyncio.wait_for(transport.received.wait(), 2)
        assert sum(len(request.events) for _, request in transport.batches) == count
    finally:
        await sender.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True], ids=["all", "session"])
async def test_gate_and_direct_hook_equivalence(db_uri: str, remote: bool) -> None:
    # The real project gate and SQL budget catch flag-off work and changed local timing.
    board = _Board(db_uri)
    transport = _Transport()
    runtime = board.factory
    project = board.project()
    session_id = board.session(project)
    conversation = board.conversations.get_conversation(session_id)
    assert conversation is not None
    direct: list[Any] = []
    runtime.on_turn_end(direct.append, enabled=lambda: True)
    runtime.on_cost_delta(direct.append, enabled=lambda: True)
    if remote:
        runtime.start_session_events(transport)
    try:
        runtime.turn_end(conversation, None, "completed")
        runtime.cost_delta(conversation, None, 0.00152)
        if remote:
            sender = runtime._session_event_sender
            assert sender is not None
            await sender.flush()
            events = transport.batches[0][1].events
            assert isinstance(events[0], TurnEndedEvent)
            assert isinstance(events[1], CostEvent)
            assert events[0].boundary == conversation.next_position
            assert events[1].micro_usd == 1520
            assert direct == []
        else:
            assert [event.conversation for event in direct] == [conversation, conversation]
            assert runtime._session_event_sender is None
        board.flag_off.add("owner@example.com")
        runtime._may_be_enabled = lambda: False
        before = len(transport.batches), len(direct)
        with recorded_statements(db_uri) as statements:
            runtime.turn_end(conversation, None, "completed")
            runtime.cost_delta(conversation, None, 0.1)
        assert not statements
        assert before == (len(transport.batches), len(direct))
    finally:
        await runtime.stop_session_events()
        runtime.close()


@pytest.mark.asyncio
async def test_receiver_preserves_empty_turn_deduplication_and_original_cost_day(
    db_uri: str,
) -> None:
    # Real beta stores catch midnight drift, replayed turns and lost integer precision.
    import time
    from datetime import UTC, datetime

    from omnigent.factory.beta import cost, usage
    from omnigent.planes.inprocess import InProcessSessionEvents

    board = _Board(db_uri)
    runtime = board.factory
    project = board.project()
    session_id = board.session(project)
    yesterday = int(time.time()) - 86400
    micros = 2**54 + 1
    request = SessionEventsRequest(
        workspace_id=0,
        events=[
            TurnEndedEvent(
                session_id=session_id,
                owner_id=None,
                status="completed",
                at=int(time.time()),
                boundary=0,
                session_created_at=yesterday,
            ),
            CostEvent(
                session_id=session_id,
                root_session_id=session_id,
                owner_id=None,
                day=datetime.fromtimestamp(yesterday, UTC).date(),
                micro_usd=micros,
            ),
        ],
    )
    runtime.start_beta_hooks()
    try:
        receiver = InProcessSessionEvents(runtime)
        await receiver.send(project.id, request)
        await receiver.send(project.id, request)
        buffer = runtime._stores["cost_buffer"]
        assert buffer.flush() == 1
        spend = cost.spend(runtime.beta, project.id, now=yesterday)
        assert spend["total_micros"] == 2 * micros
        counts = usage.telemetry(runtime.beta, project.id, now=yesterday)
        assert counts["counts"] == {"turn.ended": 1}
    finally:
        runtime.close()
