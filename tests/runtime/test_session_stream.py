"""
Unit tests for :mod:`omnigent.runtime.session_stream`.

The session stream is a pure pub-sub fan-out:

* :func:`publish` is a no-op when no subscriber is connected for the
  conversation_id.
* Every active :func:`subscribe` call gets its own queue and sees
  every event published after it subscribed.
* :func:`close` broadcasts an end-of-stream sentinel to every
  subscriber.
* Subscriber slots are torn down in the generator's ``finally``
  block so leaks cannot accumulate.

These tests pin those invariants directly. They are sibling to the
workflow-integration drift tests in
:mod:`tests.server.test_stream_events`, which exercise the
end-to-end publish pipeline.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any, Literal

import pytest

from omnigent.runtime import session_stream


# Each test resets the global subscriber registry so cross-test leak
# of a hung subscriber from another test can't mask a real failure.
@pytest.fixture(autouse=True)
def _clean_session_stream_registry() -> None:
    """
    Reset the module-global subscriber map before and after each test.

    The pub-sub registry is process-global; without this fixture, a
    test that leaks a subscriber would silently change the behavior
    of every later test by retaining the leak's slot.
    """
    session_stream._subscribers.clear()
    yield
    session_stream._subscribers.clear()


async def _collect(conv_id: str, expected: int) -> list[dict[str, Any]]:
    """
    Subscribe and collect exactly ``expected`` events, then stop.

    :param conv_id: Conversation id to subscribe to,
        e.g. ``"conv_abc"``.
    :param expected: Exact number of events to collect before the
        async iterator is broken out of. The caller pre-knows the
        count so the test cannot hang.
    :returns: The collected event dicts in arrival order.
    """
    out: list[dict[str, Any]] = []
    # Bind the generator explicitly and ``aclose`` it on the way
    # out so the slot-cleanup ``finally`` in ``subscribe`` runs
    # deterministically — Python 3.13 no longer auto-closes async
    # generators when ``async for`` breaks/returns (cleanup is
    # garbage-collection-timed). Real consumers (FastAPI
    # ``StreamingResponse``) ``aclose`` the wrapping generator on
    # disconnect, so prod doesn't leak; this is purely a test
    # determinism fix.
    gen = session_stream.subscribe(conv_id)
    try:
        async for event in gen:
            out.append(event)
            if len(out) >= expected:
                return out
        return out
    finally:
        await gen.aclose()


@pytest.mark.asyncio
async def test_publish_without_subscriber_is_silent_noop() -> None:
    """
    ``publish`` with no subscriber connected drops events silently.

    Production breakage that causes this test to fail: somebody adds
    a side effect (e.g. a print, a log line, an exception) to the
    no-subscriber path. The pub-sub design contract is that events
    fired before any client connects are LOST and the producer pays
    no cost — turn-emit sites publish unconditionally.
    """
    # Should not raise, should not log, should leave the registry empty.
    session_stream.publish("conv_unknown", {"type": "x", "i": 1})
    # If publish were silently creating a slot, the registry would
    # have grown. The contract: only ``subscribe`` adds slots.
    assert session_stream._subscribers.all_values() == [], (
        f"publish must NOT create subscriber slots. "
        f"State: {session_stream._subscribers.all_values()!r}"
    )


@pytest.mark.asyncio
async def test_single_subscriber_receives_events_in_order() -> None:
    """
    A single subscriber gets every event published after it subscribed.

    Production breakage that causes this test to fail: ``publish``
    fails to deliver to a registered subscriber, OR delivery
    reorders the events (impossible with ``call_soon_threadsafe`` +
    a single queue, but pinning the invariant guards future refactors).
    """
    task = asyncio.create_task(_collect("conv_a", expected=3))
    # Yield once so the subscriber registers its slot before publish.
    # Without this yield the event would land before the subscriber
    # connected and be dropped — that's the design, but this test
    # is about the post-subscribe path.
    await asyncio.sleep(0)
    session_stream.publish("conv_a", {"type": "e", "i": 1})
    session_stream.publish("conv_a", {"type": "e", "i": 2})
    session_stream.publish("conv_a", {"type": "e", "i": 3})
    received = await asyncio.wait_for(task, timeout=2.0)
    # Exact ordering of i=1,2,3 — anything else means publish
    # reordered or the queue isn't FIFO.
    assert received == [
        {"type": "e", "i": 1},
        {"type": "e", "i": 2},
        {"type": "e", "i": 3},
    ], (
        f"Subscriber saw {received!r}; expected i=1,2,3 in order. "
        f"A mismatch indicates either reordering inside publish or "
        f"a missed event during fan-out."
    )


def _add_stale_subscriber(conversation_id: str) -> Any:
    """Register a mailbox whose event loop has already closed, as a dead consumer leaves one."""
    topic = session_stream._Topic()
    session_stream._subscribers[conversation_id] = topic
    stale_loop = asyncio.new_event_loop()
    stale_subscriber = session_stream._Subscriber(stale_loop, topic)
    stale_loop.close()
    topic.subscribers.add(stale_subscriber)
    return stale_subscriber


@pytest.mark.asyncio
async def test_publish_drops_closed_loop_without_disturbing_healthy_subscriber() -> None:
    """A closed subscriber loop is removed while healthy peers still receive events."""
    conversation_id = "conv_closed_loop"
    stale_subscriber = _add_stale_subscriber(conversation_id)

    task = asyncio.create_task(_collect(conversation_id, expected=1))
    await asyncio.sleep(0)

    assert session_stream.publish(conversation_id, {"type": "event"}) == 1
    assert stale_subscriber not in session_stream._subscribers[conversation_id].subscribers
    assert await asyncio.wait_for(task, timeout=2.0) == [{"type": "event"}]


@pytest.mark.asyncio
async def test_close_drops_closed_loop_and_terminates_healthy_subscriber() -> None:
    """Closing ignores a stale loop and still terminates healthy subscribers."""
    conversation_id = "conv_close_closed_loop"
    _add_stale_subscriber(conversation_id)

    task = asyncio.create_task(_collect(conversation_id, expected=0))
    await asyncio.sleep(0)

    session_stream.close(conversation_id)

    assert await asyncio.wait_for(task, timeout=2.0) == []
    assert conversation_id not in session_stream._subscribers


def test_publish_to_only_a_closed_loop_retires_the_topic() -> None:
    """A conversation whose only mailbox belongs to a closed loop ends up unsubscribed."""
    conversation_id = "conv_only_stale"
    _add_stale_subscriber(conversation_id)

    assert session_stream.publish(conversation_id, {"type": "event"}) == 0
    assert conversation_id not in session_stream._subscribers
    assert not session_stream.has_subscribers(conversation_id)


def test_schedule_delivery_does_not_count_already_removed_subscriber() -> None:
    """A slot removed after a publisher took the subscriber set is no longer deliverable."""
    loop = asyncio.new_event_loop()
    topic = session_stream._Topic()
    subscriber = session_stream._Subscriber(loop, topic)
    topic.subscribers.add(subscriber)
    try:
        claimed = session_stream._claim(topic, positioned=True)
        assert claimed is not None
        ticket, seq, subscribers = claimed
        session_stream._discard(topic, subscriber)
        assert session_stream._deliver(topic, subscribers, ticket, (seq, {"type": "event"})) == 0
        assert not subscriber.pending
        assert not subscriber.notified
    finally:
        loop.close()


@pytest.mark.asyncio
async def test_pre_subscribe_events_are_lost() -> None:
    """
    Events published before any subscriber connected are dropped.

    Production breakage that causes this test to fail: someone
    adds a buffer / replay queue to the pub-sub module, which would
    silently change the contract clients reconcile against
    (``GET /v1/sessions/{id}`` for history, live stream from
    connect forward). Buffering would mean the snapshot+live combo
    double-delivers items, breaking client dedup.
    """
    # Publish first, with no subscriber.
    session_stream.publish("conv_lost", {"type": "early", "i": 0})

    # Now subscribe and publish another event. The subscriber must
    # see ONLY the second event — the first one is gone.
    task = asyncio.create_task(_collect("conv_lost", expected=1))
    await asyncio.sleep(0)
    session_stream.publish("conv_lost", {"type": "live", "i": 1})
    received = await asyncio.wait_for(task, timeout=2.0)
    assert received == [{"type": "live", "i": 1}], (
        f"Subscriber received {received!r}; expected only the "
        f"post-subscribe event. A buffered/replayed early event "
        f"would have appeared first."
    )


@pytest.mark.asyncio
async def test_multi_subscriber_fan_out_independently_delivers() -> None:
    """
    Two subscribers to the same conv_id each see every event.

    Production breakage that causes this test to fail: the registry
    regresses to a single-queue-per-conversation design where
    subscribers race on ``queue.get()`` and each event goes to
    exactly one (whichever asyncio scheduled first). Multi-subscriber
    works naturally under fan-out; the test catches a regression to
    the old broken model.
    """
    t1 = asyncio.create_task(_collect("conv_fan", expected=2))
    t2 = asyncio.create_task(_collect("conv_fan", expected=2))
    # Yield until both subscribers are registered. Two cycles
    # because each task needs a turn to enter its async generator.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    session_stream.publish("conv_fan", {"type": "x", "i": 1})
    session_stream.publish("conv_fan", {"type": "x", "i": 2})
    r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
    # Both subscribers see ALL events — that's the fan-out contract.
    expected = [{"type": "x", "i": 1}, {"type": "x", "i": 2}]
    assert r1 == expected, (
        f"Subscriber 1 received {r1!r}, expected {expected!r}. "
        f"Missing events indicate a single-consumer queue regression "
        f"(events being stolen by subscriber 2)."
    )
    assert r2 == expected, (
        f"Subscriber 2 received {r2!r}, expected {expected!r}. "
        f"Missing events indicate a single-consumer queue regression "
        f"(events being stolen by subscriber 1)."
    )


@pytest.mark.asyncio
async def test_close_broadcasts_done_to_all_subscribers() -> None:
    """
    ``close`` signals end-of-stream to every connected subscriber.

    Production breakage that causes this test to fail: ``close``
    delivers to only one subscriber (off-by-one bug in the iter-and-
    fan-out logic), OR ``close`` fails to terminate a subscriber's
    async generator (regression to a polling loop). The
    session-lifecycle path uses ``close`` to clean-disconnect all
    SSE consumers at session-end; missing terminations leak
    sockets.
    """
    out1: list[dict[str, Any]] = []
    out2: list[dict[str, Any]] = []

    async def drain(buf: list[dict[str, Any]]) -> None:
        async for event in session_stream.subscribe("conv_close"):
            buf.append(event)

    t1 = asyncio.create_task(drain(out1))
    t2 = asyncio.create_task(drain(out2))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    session_stream.publish("conv_close", {"type": "a", "i": 1})
    session_stream.close("conv_close")
    # Both subscribers terminate cleanly under the close sentinel.
    await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
    assert out1 == [{"type": "a", "i": 1}], (
        f"Subscriber 1 saw {out1!r}; close should have delivered the event before terminating."
    )
    assert out2 == [{"type": "a", "i": 1}], (
        f"Subscriber 2 saw {out2!r}; close should have delivered the event before terminating."
    )


@pytest.mark.asyncio
async def test_subscriber_slot_cleaned_up_on_exit() -> None:
    """
    Exiting the subscribe iterator removes the slot from the registry.

    Production breakage that causes this test to fail: the
    ``finally`` block in ``subscribe`` doesn't tear down the slot,
    leaking a queue per disconnect. Over many client reconnects,
    leaked queues accumulate ``call_soon_threadsafe`` callbacks that
    never get drained, eventually causing memory pressure.
    """
    task = asyncio.create_task(_collect("conv_clean", expected=1))
    await asyncio.sleep(0)
    # Verify the slot exists during the subscribe.
    assert "conv_clean" in session_stream._subscribers, (
        f"Expected a slot for conv_clean during active subscribe. "
        f"State: {session_stream._subscribers!r}"
    )
    session_stream.publish("conv_clean", {"type": "a"})
    await asyncio.wait_for(task, timeout=2.0)
    # After the subscriber exits, the slot must be gone (the last
    # subscriber-out pops the conv_id key entirely).
    assert "conv_clean" not in session_stream._subscribers, (
        f"Slot leak after subscriber exit. State: {session_stream._subscribers!r}"
    )


@pytest.mark.asyncio
async def test_has_subscribers_tracks_live_subscription() -> None:
    """
    ``has_subscribers`` is False with no subscriber, True while one is
    registered, and False again after it exits.

    Production breakage that causes this test to fail: the helper reads
    the wrong registry (or a stale snapshot), so fail-fast callers (the
    browser action bridge) either always fail fast — breaking the desktop
    flow — or never do, restoring the 30 s headless stall.
    """
    assert session_stream.has_subscribers("conv_probe") is False
    task = asyncio.create_task(_collect("conv_probe", expected=1))
    await asyncio.sleep(0)
    assert session_stream.has_subscribers("conv_probe") is True
    session_stream.publish("conv_probe", {"type": "a"})
    await asyncio.wait_for(task, timeout=2.0)
    assert session_stream.has_subscribers("conv_probe") is False


@pytest.mark.asyncio
async def test_subscribers_are_isolated_across_workspaces() -> None:
    """The same conversation id in two workspaces has independent subscribers.

    Regression for OMNI-7361: conversation ids collide across workspaces
    (imported sessions), so a subscriber registered in one tenant's workspace
    must not be seen — or fed — by a publish in another's, even for the same id.
    """
    from omnigent.db.db_models import workspace_scope

    conv = "conv_shared"
    with workspace_scope(1):
        task = asyncio.create_task(_collect(conv, expected=1))
        await asyncio.sleep(0)  # let the subscriber register under workspace 1
        assert session_stream.has_subscribers(conv) is True
    with workspace_scope(2):
        # Same id, other workspace: no subscriber, and a publish reaches nobody.
        assert session_stream.has_subscribers(conv) is False
        assert session_stream.publish(conv, {"type": "ws2-only"}) == 0
    with workspace_scope(1):
        assert session_stream.publish(conv, {"type": "ws1-only"}) == 1
    events = await asyncio.wait_for(task, timeout=2.0)
    assert events == [{"type": "ws1-only"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("producer_thread", [False, True], ids=["same-loop", "thread"])
async def test_slow_subscriber_overflow_is_bounded_and_disconnects(
    monkeypatch: pytest.MonkeyPatch,
    producer_thread: bool,
) -> None:
    """
    A subscriber that falls behind is disconnected instead of growing forever.

    The ready event suspends the consumer while keeping its slot registered,
    reproducing a backpressured SSE response. Once more events arrive than the
    configured queue bound, the stale backlog is replaced by one overflow
    signal. Consuming that signal raises and unregisters the slot so the route
    can close the transport and let the client reconnect from its snapshot.
    """
    monkeypatch.setattr(session_stream, "_SUBSCRIBER_QUEUE_MAX_EVENTS", 2)
    conv_id = "conv_slow"
    gen = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"})

    ready = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
    assert ready == {"type": "test.ready"}

    loop = asyncio.get_running_loop()
    wakeups = 0
    call_soon_threadsafe = loop.call_soon_threadsafe

    def record_wakeup(*args: Any, **kwargs: Any) -> asyncio.Handle:
        nonlocal wakeups
        wakeups += 1
        return call_soon_threadsafe(*args, **kwargs)

    monkeypatch.setattr(loop, "call_soon_threadsafe", record_wakeup)

    def publish_burst() -> None:
        for index in range(1000):
            session_stream.publish(conv_id, {"type": "test.event", "i": index})

    if producer_thread:
        thread = threading.Thread(target=publish_burst)
        thread.start()
        # Keep the consumer loop parked until every producer event has arrived.
        thread.join(timeout=2.0)
        assert not thread.is_alive()
    else:
        publish_burst()

    (subscriber,) = session_stream._subscribers[conv_id].subscribers
    assert len(subscriber.pending) == 1, "overflow must replace the entire stale backlog"
    assert subscriber.overflowed
    assert wakeups == 1, "pending loop callbacks must be bounded along with the mailbox"

    with pytest.raises(session_stream.SubscriberOverflowError, match=conv_id):
        await asyncio.wait_for(gen.__anext__(), timeout=1.0)
    assert conv_id not in session_stream._subscribers


@pytest.mark.asyncio
async def test_overflowed_subscriber_does_not_disturb_healthy_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_stream, "_SUBSCRIBER_QUEUE_MAX_EVENTS", 2)
    conv_id = "conv_independent_overflow"
    slow = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"})
    fast = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"})
    try:
        await anext(slow)
        await anext(fast)
        for index in range(5):
            event = {"type": "test.event", "i": index}
            await asyncio.to_thread(session_stream.publish, conv_id, event)
            assert await asyncio.wait_for(anext(fast), timeout=1.0) == event
        with pytest.raises(session_stream.SubscriberOverflowError):
            await anext(slow)
        session_stream.close(conv_id)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(fast), timeout=1.0)
    finally:
        await slow.aclose()
        await fast.aclose()


# ── Stream positions ─────────────────────────────────────────────────


def _token_and_seq(position: session_stream.StreamPosition) -> tuple[str, int]:
    """Split a position into its token and sequence number."""
    wire = position.wire()
    assert wire is not None, "expected a stream position"
    token, _, seq = wire.rpartition("-")
    assert (token, int(seq)) == (position.token, position.seq)
    return token, int(seq)


@pytest.mark.asyncio
async def test_positions_start_at_the_joining_position_and_number_each_event() -> None:
    """The ready event and pre-ready snapshot carry the joining position; events the next ones."""
    conv_id = "conv_positions"
    snapshot = {"type": "test.snapshot"}

    async def on_subscribed() -> list[dict[str, Any]]:
        return [snapshot]

    position = session_stream.StreamPosition()
    sub = session_stream.subscribe(
        conv_id,
        ready_event={"type": "test.ready"},
        pre_ready_snapshot=lambda: [{"type": "test.replay"}],
        on_subscribed=on_subscribed,
        position=position,
    )
    try:
        assert await anext(sub) == {"type": "test.ready"}
        token, joined = _token_and_seq(position)
        assert joined == 0
        assert await anext(sub) == {"type": "test.replay"}
        assert position.wire() == f"{token}-0"
        assert await anext(sub) == snapshot
        assert position.wire() is None, "a snapshot gathered after joining has no single position"
        for index in range(3):
            session_stream.publish(conv_id, {"type": "test.event", "i": index})
        for index in range(3):
            event = await asyncio.wait_for(anext(sub), timeout=1.0)
            assert event == {"type": "test.event", "i": index}
            assert position.wire() == f"{token}-{index + 1}"
    finally:
        await sub.aclose()


@pytest.mark.asyncio
async def test_heartbeats_carry_no_position() -> None:
    """An interval heartbeat is local to one subscriber, so it takes no position."""
    position = session_stream.StreamPosition()
    sub = session_stream.subscribe(
        "conv_heartbeat_position", heartbeat_interval_s=0.01, position=position
    )
    try:
        assert await asyncio.wait_for(anext(sub), timeout=1.0) == {"type": "session.heartbeat"}
        assert position.token is not None
        assert position.wire() is None
    finally:
        await sub.aclose()


@pytest.mark.asyncio
async def test_a_subscriber_joins_an_open_topic_at_its_current_position() -> None:
    """A second subscriber shares the first's token and starts after the events already sent."""
    conv_id = "conv_join"
    first_at, second_at = session_stream.StreamPosition(), session_stream.StreamPosition()
    first = session_stream.subscribe(
        conv_id, ready_event={"type": "test.ready"}, position=first_at
    )
    second = session_stream.subscribe(
        conv_id, ready_event={"type": "test.ready"}, position=second_at
    )
    try:
        await anext(first)
        token, _ = _token_and_seq(first_at)
        session_stream.publish(conv_id, {"type": "test.event", "i": 1})
        session_stream.publish(conv_id, {"type": "test.event", "i": 2})
        await anext(second)
        assert second_at.wire() == f"{token}-2"
        session_stream.publish(conv_id, {"type": "test.event", "i": 3})
        assert await asyncio.wait_for(anext(second), timeout=1.0) == {"type": "test.event", "i": 3}
        assert second_at.wire() == f"{token}-3"
        seen = [await asyncio.wait_for(anext(first), timeout=1.0) for _ in range(3)]
        assert [event["i"] for event in seen] == [1, 2, 3]
        assert first_at.wire() == f"{token}-3"
    finally:
        await first.aclose()
        await second.aclose()


@pytest.mark.asyncio
async def test_a_token_lasts_while_any_subscriber_stays_and_is_new_after_the_last_leaves() -> None:
    """Positions compare within one topic; a conversation nobody watched gets a new token."""
    conv_id = "conv_token_lifetime"
    a_at, b_at, c_at, d_at = (session_stream.StreamPosition() for _ in range(4))
    a = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=a_at)
    b = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=b_at)
    await anext(a)
    token, _ = _token_and_seq(a_at)
    await anext(b)
    session_stream.publish(conv_id, {"type": "test.event"})
    await asyncio.wait_for(anext(a), timeout=1.0)
    await a.aclose()

    c = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=c_at)
    await anext(c)
    assert c_at.wire() == f"{token}-1", "b kept the topic open, so c joins it"
    await b.aclose()
    await c.aclose()
    assert conv_id not in session_stream._subscribers

    d = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=d_at)
    try:
        await anext(d)
        new_token, joined = _token_and_seq(d_at)
        assert new_token != token
        assert joined == 0
    finally:
        await d.aclose()


@pytest.mark.asyncio
async def test_viewer_scoped_events_take_no_position() -> None:
    """A child-session summary, which the route may withhold, leaves no hole in the sequence."""
    conv_id = "conv_viewer_scoped"
    child_update = {"type": "session.child_session.updated", "child_session_id": "conv_child"}
    position = session_stream.StreamPosition()
    sub = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=position)
    try:
        await anext(sub)
        token, _ = _token_and_seq(position)
        assert "session.child_session.updated" in session_stream.VIEWER_SCOPED_EVENT_TYPES
        session_stream.publish(conv_id, child_update)
        session_stream.publish(conv_id, {"type": "test.event"})
        assert await asyncio.wait_for(anext(sub), timeout=1.0) == child_update
        assert position.wire() is None
        assert await asyncio.wait_for(anext(sub), timeout=1.0) == {"type": "test.event"}
        assert position.wire() == f"{token}-1"
    finally:
        await sub.aclose()


@pytest.mark.asyncio
async def test_publisher_threads_racing_a_join_leave_no_gap_between_subscribers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The proof a planned stream handoff relies on, under concurrent publishers.

    Several threads publish to one conversation while a second subscriber joins.
    Every subscriber receives events in position order; the one subscribed
    throughout receives every event; the one that joined receives exactly the
    events after its joining position, the same ones. So a stream that has
    delivered through the joining position leaves nothing for the other to miss.
    """
    monkeypatch.setattr(session_stream, "_SUBSCRIBER_QUEUE_MAX_EVENTS", 100_000)
    conv_id = "conv_publisher_race"
    threads, per_thread = 6, 2000
    old_at, new_at = session_stream.StreamPosition(), session_stream.StreamPosition()
    old = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=old_at)
    new = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=new_at)
    await anext(old)
    token, start_seq = _token_and_seq(old_at)
    gate = threading.Barrier(threads + 1)
    # Each publisher holds its second half until the new subscriber has joined, so the join
    # lands mid-burst however the threads are scheduled.
    joined = threading.Event()

    def publish_burst(thread_index: int) -> None:
        gate.wait()
        for index in range(per_thread):
            if index == per_thread // 2:
                joined.wait(timeout=30.0)
            session_stream.publish(conv_id, {"type": "test.event", "t": thread_index, "i": index})

    async def drain(
        sub: AsyncIterator[dict[str, Any]], at: session_stream.StreamPosition, count: int
    ) -> list[tuple[int, Any]]:
        out = []
        for _ in range(count):
            event = await asyncio.wait_for(anext(sub), timeout=10.0)
            out.append((_token_and_seq(at)[1], event))
        return out

    workers = [threading.Thread(target=publish_burst, args=(t,)) for t in range(threads)]
    total = threads * per_thread
    try:
        for worker in workers:
            worker.start()
        gate.wait()
        # Join while the threads publish: after the burst has started.
        head = await drain(old, old_at, 10)
        await anext(new)
        joined.set()
        new_token, joined_seq = _token_and_seq(new_at)
        assert new_token == token
        from_old = head + await drain(old, old_at, total - len(head))
        from_new = await drain(new, new_at, start_seq + total - joined_seq)
    finally:
        joined.set()
        for worker in workers:
            worker.join(timeout=10.0)
        await old.aclose()
        await new.aclose()

    assert start_seq < joined_seq < start_seq + total, "the join must land mid-burst"
    assert [seq for seq, _ in from_old] == list(range(start_seq + 1, start_seq + total + 1))
    assert [seq for seq, _ in from_new] == list(range(joined_seq + 1, start_seq + total + 1))
    assert [event for seq, event in from_old if seq > joined_seq] == [e for _, e in from_new]
    for thread_index in range(threads):
        published_order = [e["i"] for _, e in from_old if e["t"] == thread_index]
        assert published_order == list(range(per_thread)), "a publisher's events stay in order"


@pytest.mark.asyncio
async def test_publishes_wait_only_on_their_own_conversations_lock() -> None:
    """A publisher holding one conversation's lock never delays a publish to another."""
    busy = session_stream.subscribe("conv_busy", ready_event={"type": "test.ready"})
    quiet = session_stream.subscribe("conv_quiet", ready_event={"type": "test.ready"})
    await anext(busy)
    await anext(quiet)
    busy_lock = session_stream._subscribers["conv_busy"].lock
    blocked = threading.Thread(
        target=session_stream.publish, args=("conv_busy", {"type": "test.event"})
    )
    try:
        with busy_lock:
            published = await asyncio.wait_for(
                asyncio.to_thread(session_stream.publish, "conv_quiet", {"type": "test.event"}),
                timeout=2.0,
            )
            assert published == 1
            blocked.start()
            # A fixed window: the publish must still be blocked when it ends.
            await asyncio.sleep(0.2)  # custom-lint: disable=sleep-then-assert -- a held window
            assert blocked.is_alive(), "a publish to the held conversation must wait for its lock"
        blocked.join(timeout=2.0)
        assert not blocked.is_alive()
        assert await asyncio.wait_for(anext(busy), timeout=1.0) == {"type": "test.event"}
        assert await asyncio.wait_for(anext(quiet), timeout=1.0) == {"type": "test.event"}
    finally:
        await busy.aclose()
        await quiet.aclose()


@pytest.mark.asyncio
async def test_joining_and_leaving_change_the_subscriber_set_in_place() -> None:
    """Joins and leaves add or discard one slot; neither copies the subscriber set."""
    conv_id = "conv_in_place_membership"
    first = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"})
    await anext(first)
    topic = session_stream._subscribers[conv_id]
    members = topic.subscribers
    second = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"})
    await anext(second)
    assert topic.subscribers is members and len(members) == 2
    await second.aclose()
    assert topic.subscribers is members and len(members) == 1
    await first.aclose()
    assert topic.subscribers is members and not members
    assert conv_id not in session_stream._subscribers


@pytest.mark.asyncio
async def test_the_loop_joins_consumes_and_publishes_during_a_held_worker_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A worker broadcasting to many populated mailboxes holds no lock the event loop waits on.

    The worker is held after numbering its event, before delivering it to any of
    its subscribers. Meanwhile, on the loop, a populated subscriber consumes, a
    new viewer joins and a loop-side publish goes through, all promptly. Released,
    every subscriber receives the held event, then the loop's, in position order;
    the new viewer receives only the loop's.
    """
    monkeypatch.setattr(session_stream, "_SUBSCRIBER_QUEUE_MAX_EVENTS", 100_000)
    conv_id = "conv_held_broadcast"
    loop = asyncio.get_running_loop()
    viewers, positions = [], []
    for _ in range(20):
        at = session_stream.StreamPosition()
        viewers.append(
            session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=at)
        )
        positions.append(at)
    joiner_at = session_stream.StreamPosition()
    joiner = session_stream.subscribe(
        conv_id, ready_event={"type": "test.ready"}, position=joiner_at
    )
    for viewer in viewers:
        await anext(viewer)
    _, start_seq = _token_and_seq(positions[0])
    backlog = 50
    for index in range(backlog):
        session_stream.publish(conv_id, {"type": "test.backlog", "i": index})

    worker_ids: list[int] = []
    held, release = threading.Event(), threading.Event()
    is_closed = loop.is_closed

    def held_is_closed() -> bool:
        # The first per-subscriber step of the worker's delivery: nothing delivered yet.
        if threading.get_ident() in worker_ids and not held.is_set():
            held.set()
            release.wait(timeout=10.0)
        return is_closed()

    monkeypatch.setattr(loop, "is_closed", held_is_closed)

    def worker_publish() -> None:
        worker_ids.append(threading.get_ident())
        session_stream.publish(conv_id, {"type": "test.held"})

    worker = threading.Thread(target=worker_publish)
    watchdog = threading.Timer(10.0, release.set)
    watchdog.start()
    try:
        worker.start()
        assert await asyncio.to_thread(held.wait, 5.0)
        started = time.monotonic()
        first = await asyncio.wait_for(anext(viewers[0]), timeout=1.0)
        assert first == {"type": "test.backlog", "i": 0}
        assert await asyncio.wait_for(anext(joiner), timeout=1.0) == {"type": "test.ready"}
        assert session_stream.publish(conv_id, {"type": "test.loop"}) == len(viewers) + 1
        elapsed = time.monotonic() - started
        assert not release.is_set() and worker.is_alive(), "the worker must still be held"
        assert elapsed < 1.0, f"loop-side work waited {elapsed:.2f}s on the held broadcast"
        release.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()

        held_seq = start_seq + backlog + 1
        _, joined_seq = _token_and_seq(joiner_at)
        assert joined_seq == held_seq, "the joiner joins after the numbered, undelivered event"
        assert await asyncio.wait_for(anext(joiner), timeout=1.0) == {"type": "test.loop"}
        assert _token_and_seq(joiner_at)[1] == held_seq + 1
        for viewer_index, (viewer, at) in enumerate(zip(viewers, positions, strict=True)):
            remaining = backlog - 1 if viewer_index == 0 else backlog
            received = [
                await asyncio.wait_for(anext(viewer), timeout=1.0) for _ in range(remaining)
            ]
            assert [e["i"] for e in received] == list(range(backlog - remaining, backlog))
            assert await asyncio.wait_for(anext(viewer), timeout=1.0) == {"type": "test.held"}
            assert _token_and_seq(at)[1] == held_seq
            assert await asyncio.wait_for(anext(viewer), timeout=1.0) == {"type": "test.loop"}
            assert _token_and_seq(at)[1] == held_seq + 1
    finally:
        release.set()
        watchdog.cancel()
        worker.join(timeout=5.0)
        for viewer in viewers:
            await viewer.aclose()
        await joiner.aclose()


@pytest.mark.asyncio
async def test_the_loop_keeps_running_while_a_publisher_wakes_a_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A worker's consumer wakeup never holds the lock the event loop takes.

    A worker-thread publish ends by scheduling its consumer's wakeup on the loop.
    While that call is held, the loop still joins the same conversation and runs
    unrelated tasks. The joiner starts after the held event, and both subscribers
    then receive what follows.
    """
    conv_id = "conv_slow_wakeup"
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    in_wakeup, left_wakeup, release = threading.Event(), threading.Event(), threading.Event()
    call_soon_threadsafe = loop.call_soon_threadsafe

    def held_wakeup(*args: Any, **kwargs: Any) -> asyncio.Handle:
        if threading.get_ident() != loop_thread and not in_wakeup.is_set():
            in_wakeup.set()
            # Bounded, so a regression stalls the loop for a while instead of hanging the test.
            release.wait(timeout=2.0)
            left_wakeup.set()
        return call_soon_threadsafe(*args, **kwargs)

    monkeypatch.setattr(loop, "call_soon_threadsafe", held_wakeup)
    old_at, new_at = session_stream.StreamPosition(), session_stream.StreamPosition()
    old = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=old_at)
    new = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=new_at)
    await anext(old)
    token, start_seq = _token_and_seq(old_at)
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    worker = threading.Thread(
        target=session_stream.publish, args=(conv_id, {"type": "test.event", "i": 1})
    )
    try:
        worker.start()
        assert await asyncio.to_thread(in_wakeup.wait, 2.0)
        ticks_before = ticks
        await anext(new)
        # A fixed window: the worker must still be inside its wakeup when it ends.
        await asyncio.sleep(0.1)  # custom-lint: disable=sleep-then-assert -- a held window
        assert not left_wakeup.is_set(), "the loop waited for a worker's wakeup to subscribe"
        assert ticks > ticks_before, "an unrelated loop task must keep running"
        release.set()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert _token_and_seq(new_at) == (token, start_seq + 1)
        assert await asyncio.wait_for(anext(old), timeout=1.0) == {"type": "test.event", "i": 1}
        session_stream.publish(conv_id, {"type": "test.event", "i": 2})
        assert await asyncio.wait_for(anext(old), timeout=1.0) == {"type": "test.event", "i": 2}
        assert await asyncio.wait_for(anext(new), timeout=1.0) == {"type": "test.event", "i": 2}
    finally:
        release.set()
        worker.join(timeout=2.0)
        ticker.cancel()
        await old.aclose()
        await new.aclose()


@pytest.mark.asyncio
async def test_late_wakeups_never_find_an_empty_mailbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Publishers wake a consumer after releasing the lock, so a wakeup can lag its append.

    Threads whose wakeups run late race a consumer that keeps draining its mailbox.
    It never wakes to an empty mailbox, and receives every event once, in order.
    """
    monkeypatch.setattr(session_stream, "_SUBSCRIBER_QUEUE_MAX_EVENTS", 100_000)
    conv_id = "conv_late_wakeups"
    loop = asyncio.get_running_loop()
    call_soon_threadsafe = loop.call_soon_threadsafe

    def late_wakeup(*args: Any, **kwargs: Any) -> asyncio.Handle:
        # Yields the GIL, so other publishers append and the consumer drains meanwhile.
        time.sleep(0.0005)
        return call_soon_threadsafe(*args, **kwargs)

    monkeypatch.setattr(loop, "call_soon_threadsafe", late_wakeup)
    threads, per_thread = 4, 500
    at = session_stream.StreamPosition()
    sub = session_stream.subscribe(conv_id, ready_event={"type": "test.ready"}, position=at)
    await anext(sub)
    _, start_seq = _token_and_seq(at)

    def publish_burst(thread_index: int) -> None:
        for index in range(per_thread):
            session_stream.publish(conv_id, {"type": "test.event", "t": thread_index, "i": index})

    workers = [threading.Thread(target=publish_burst, args=(t,)) for t in range(threads)]
    received: list[tuple[int, Any]] = []
    try:
        for worker in workers:
            worker.start()
        for _ in range(threads * per_thread):
            event = await asyncio.wait_for(anext(sub), timeout=10.0)
            received.append((_token_and_seq(at)[1], event))
    finally:
        for worker in workers:
            worker.join(timeout=10.0)
        await sub.aclose()

    total = threads * per_thread
    assert [seq for seq, _ in received] == list(range(start_seq + 1, start_seq + total + 1))
    for thread_index in range(threads):
        published_order = [e["i"] for _, e in received if e["t"] == thread_index]
        assert published_order == list(range(per_thread)), "a publisher's events stay in order"


# ── Side-channel: pending-elicitations index ─────────────────────────


def test_publishing_elicitation_event_updates_pending_index() -> None:
    """
    Publishing a ``response.elicitation_request`` event registers
    the elicitation in the per-conversation pending index.

    The index is the cross-session signal the sidebar reads to badge
    sessions with outstanding approval prompts. Wiring it to
    ``session_stream.publish`` is what makes the count visible
    regardless of which process emitted the event (server-side
    policy, claude-native hook, or runner-relayed). A regression
    that decouples them would silently break the sidebar for every
    session whose chat isn't currently open.
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    session_stream.publish(
        "conv_p",
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_publish_test",
        },
    )
    # 1 = the publish side-channel ran. If 0, the import or call
    # in ``session_stream.publish`` was removed; the sidebar's
    # cross-session badge becomes a dead feature.
    assert pending_elicitations.count_for("conv_p") == 1
    pending_elicitations.reset_for_tests()


def test_publishing_non_elicitation_event_leaves_pending_index_untouched() -> None:
    """
    A regular SSE event (text delta, status, completion) does NOT
    register anything in the pending index.

    ``record_publish`` filters on event type, but this test pins it
    end-to-end through the publish call — if a future refactor
    inverts the filter or removes it, this catches the over-counting
    immediately. Without this guard, every text delta would inflate
    the sidebar badge.
    """
    from omnigent.runtime import pending_elicitations

    pending_elicitations.reset_for_tests()
    session_stream.publish(
        "conv_q",
        {"type": "response.output_text.delta", "delta": "hello"},
    )
    session_stream.publish("conv_q", {"type": "response.completed"})
    # 0 = type-filter is intact. > 0 here would mean every delta /
    # completion event creates a phantom pending entry.
    assert pending_elicitations.count_for("conv_q") == 0
    pending_elicitations.reset_for_tests()


# ── Idle keepalive: session.heartbeat ────────────────────────────────


@pytest.mark.asyncio
async def test_heartbeat_fires_on_idle_when_interval_set() -> None:
    """
    Idle subscribers emit ``session.heartbeat`` on the configured cadence.

    Production breakage that causes this test to fail: the idle
    keepalive in :func:`subscribe` regresses (wrong timeout handling,
    swallowed cancellation, off-by-one). The session-stream SSE route
    relies on the heartbeat so that a half-open client socket (e.g.
    after a laptop sleep) surfaces via the route's
    ``request.is_disconnected()`` check and the client's SSE
    read-timeout. Without the keepalive, both can lag for minutes.
    """
    # Short interval keeps the test fast. The production cadence
    # (15s) is set at the route layer, not in this module.
    gen = session_stream.subscribe("conv_hb_idle", heartbeat_interval_s=0.05)
    try:
        first = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        second = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
    finally:
        await gen.aclose()
    # Both yields are synthetic heartbeats. The queue was never
    # published to, so anything else means subscribe leaked state
    # from a prior test or mis-typed the keepalive payload.
    assert first == {"type": "session.heartbeat"}, (
        f"First idle yield was {first!r}; expected the synthetic session.heartbeat keepalive."
    )
    assert second == {"type": "session.heartbeat"}, (
        f"Second idle yield was {second!r}; expected another "
        f"session.heartbeat (the keepalive must repeat, not fire once)."
    )


@pytest.mark.asyncio
async def test_ready_event_emits_after_registration_before_snapshot() -> None:
    """
    ``ready_event`` acknowledges subscription before snapshot work runs.

    Production breakage that causes this test to fail: the ready event
    is yielded before registering the subscriber slot, after the
    snapshot hook, or not at all. The SessionsChat one-shot path relies
    on this ordering to know a no-replay SSE stream is subscribed
    before it posts the user message.
    """
    snapshot_started = asyncio.Event()
    release_snapshot = asyncio.Event()

    async def _snapshot() -> list[dict[str, Any]]:
        """
        Block the snapshot hook until the test releases it.

        :returns: A single snapshot event yielded after the ready event.
        """
        snapshot_started.set()
        await release_snapshot.wait()
        return [{"type": "snapshot"}]

    gen = session_stream.subscribe(
        "conv_ready",
        ready_event={"type": "session.heartbeat"},
        on_subscribed=_snapshot,
    )
    try:
        ready = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert ready == {"type": "session.heartbeat"}
        assert "conv_ready" in session_stream._subscribers, (
            "ready_event must be emitted only after the subscriber slot "
            "is registered; otherwise a fast producer can still publish "
            "before the live-tail queue exists."
        )
        assert snapshot_started.is_set() is False, (
            "ready_event must not wait behind snapshot work. The HTTP "
            "client uses the first event as a low-latency stream-ready ack."
        )

        release_snapshot.set()
        snapshot = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert snapshot == {"type": "snapshot"}
    finally:
        await gen.aclose()


@pytest.mark.asyncio
async def test_heartbeat_interleaves_with_published_events() -> None:
    """
    Real events override heartbeats; heartbeats resume when the queue empties.

    Production breakage that causes this test to fail: heartbeat
    bookkeeping eats a real event (e.g. the timeout handler swallows
    a queued item) OR a real arrival fails to reset the keepalive
    deadline. The first kills user-visible deltas; the second
    floods the wire with heartbeats during active turns.
    """
    gen = session_stream.subscribe("conv_hb_mix", heartbeat_interval_s=0.05)
    try:
        # Idle long enough for the first heartbeat to fire.
        first = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert first == {"type": "session.heartbeat"}

        # Publish a real event; the next yield must be that event,
        # NOT a heartbeat (the queue.get fires before the timeout).
        session_stream.publish("conv_hb_mix", {"type": "real", "i": 1})
        # Let the producer's wakeup reach the subscriber before waiting.
        await asyncio.sleep(0)
        second = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert second == {"type": "real", "i": 1}, (
            f"After publishing a real event, the next yield was "
            f"{second!r}; expected the real event. A heartbeat here "
            f"means the timeout path swallowed the queued item."
        )

        # Going idle again restarts the heartbeat cadence.
        third = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert third == {"type": "session.heartbeat"}, (
            f"After draining the real event, the next yield was "
            f"{third!r}; expected a fresh heartbeat. If a real-event "
            f"arrival fails to re-arm the idle timer, the keepalive "
            f"would stall instead of resuming."
        )
    finally:
        await gen.aclose()


@pytest.mark.asyncio
async def test_no_heartbeat_when_interval_unset() -> None:
    """
    Default ``heartbeat_interval_s=None`` preserves the pure
    event-driven shape.

    Production breakage that causes this test to fail: someone
    flips the default to a non-None value, which would add synthetic
    events to every harness-internal consumer that doesn't expect
    keepalives. The opt-in design keeps the new behavior scoped to
    the route layer.
    """
    gen = session_stream.subscribe("conv_hb_off")
    try:
        # No interval means the queue.get is a plain await. Nothing
        # arrives, the wait_for boundary is what raises.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(gen.__anext__(), timeout=0.2)
    finally:
        await gen.aclose()


# ── In-flight assistant-text replay ──────────────────────────


def test_publishing_text_delta_records_inflight_text() -> None:
    """
    A text delta published through ``publish`` lands in the index.

    Wires the in-flight-text side-channel to ``session_stream.publish``
    (the single SSE chokepoint) so the ``/stream`` snapshot-on-connect
    hook can replay the streamed-so-far text. A regression that drops
    the ``inflight_text.record_publish`` call in ``publish`` would make
    every reconnect lose the in-flight bubble again.
    """
    from omnigent.runtime import inflight_text

    inflight_text.reset_for_tests()
    session_stream.publish(
        "conv_ift",
        {
            "type": "response.created",
            "response": {"id": "resp_1", "model": "nessie", "status": "queued", "created_at": 1},
        },
    )
    session_stream.publish(
        "conv_ift",
        {"type": "response.output_text.delta", "delta": "streamed text"},
    )

    snap = inflight_text.snapshot_for("conv_ift")
    # Non-empty replay = the publish side-channel ran. Empty here means
    # the wiring was removed and the cross-reconnect recovery is dead.
    assert snap[-1] == {"type": "response.output_text.delta", "delta": "streamed text"}, (
        f"publish did not record in-flight text; got {snap!r}"
    )
    inflight_text.reset_for_tests()


def test_publishing_unrelated_event_leaves_inflight_index_untouched() -> None:
    """
    A non-text, non-lifecycle event does not create an in-flight entry.

    ``record_publish`` filters on event type; this pins it end-to-end
    through ``publish`` so a future refactor that inverts/removes the
    filter (and starts replaying e.g. tool events as assistant text) is
    caught immediately.
    """
    from omnigent.runtime import inflight_text

    inflight_text.reset_for_tests()
    session_stream.publish(
        "conv_ift2",
        {"type": "response.elicitation_request", "elicitation_id": "elicit_1"},
    )
    # No lifecycle/text event → nothing tracked. A non-empty result
    # would mean unrelated events inflate the replay.
    assert inflight_text.snapshot_for("conv_ift2") == []
    inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_publish_withholds_committed_native_duplicate_from_live_stream() -> None:
    """
    A trailing chunk for an already-committed native message isn't fanned out.

    This is the LIVE half of the claude-native double-render fix:
    ``record_publish`` returns ``None`` for a native delta whose aggregate
    is already covered by a committed message, and
    ``publish`` must WITHHOLD it from connected subscribers. The old order
    (fan out first, record after) could only scrub the reconnect snapshot
    — it could never un-send a delta already on a live subscriber's queue,
    which is exactly the duplicate users saw.

    Reproduces the single-chunk race: the message's ``output_item.done``
    (broadcast as ``response.output_item.done``) arrives before its lone
    ``final`` delta. The subscriber must see the committed item and a later
    sentinel, but NOT the duplicate delta wedged between them.
    """
    from omnigent.runtime import inflight_text

    inflight_text.reset_for_tests()
    cid = "conv_live_gate"
    committed = {
        "type": "response.output_item.done",
        "item": {
            "type": "message",
            "role": "assistant",
            "id": "ci_1",
            "content": [{"type": "output_text", "text": "Hi there"}],
        },
    }
    # Same text as the commit → matches it → suppressed from the live tail.
    duplicate_delta = {
        "type": "response.output_text.delta",
        "delta": "Hi there",
        "message_id": "m1",
        "index": 0,
        "final": True,
    }
    sentinel = {"type": "marker", "i": 1}

    task = asyncio.create_task(_collect(cid, expected=2))
    # Yield so the subscriber registers its slot before we publish.
    await asyncio.sleep(0)
    session_stream.publish(cid, committed)  # broadcast; remembers the text
    session_stream.publish(cid, duplicate_delta)  # matches commit → withheld
    session_stream.publish(cid, sentinel)  # broadcast

    received = await asyncio.wait_for(task, timeout=2.0)
    # The committed item and the sentinel arrive; the duplicate delta does
    # NOT. If the live gate regressed, received would be 3 events with the
    # delta wedged in the middle (and `_collect` would have returned the
    # first two: committed + delta).
    assert received == [committed, sentinel], (
        "the duplicate trailing chunk of an already-committed native "
        f"message must be withheld from the live stream; got {received!r}"
    )
    inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_publish_fans_out_recovered_native_aggregate_on_divergence() -> None:
    """The publish chokepoint broadcasts the reconciler's rewritten event."""
    from omnigent.runtime import inflight_text

    inflight_text.reset_for_tests()
    cid = "conv_live_recovery"
    committed = {
        "type": "response.output_item.done",
        "item": {
            "type": "message",
            "role": "assistant",
            "id": "ci_1",
            "content": [{"type": "output_text", "text": "OK"}],
        },
    }
    hidden = {
        "type": "response.output_text.delta",
        "delta": "OK",
        "message_id": "m2",
        "index": 0,
    }
    divergent = {**hidden, "delta": " then", "index": 1}

    task = asyncio.create_task(_collect(cid, expected=2))
    await asyncio.sleep(0)
    session_stream.publish(cid, committed)
    session_stream.publish(cid, hidden)
    session_stream.publish(cid, divergent)

    received = await asyncio.wait_for(task, timeout=2.0)
    assert received == [committed, {**divergent, "delta": "OK then"}]
    inflight_text.reset_for_tests()


@pytest.mark.asyncio
async def test_inflight_replay_via_pre_ready_snapshot_does_not_duplicate_window_deltas() -> None:
    """
    A delta streamed in the ready_event gap renders once, not twice.

    Reproduces the real ``/stream`` subscribe shape and the double-render
    regression. The route passes BOTH ``ready_event`` (the subscription
    ack heartbeat, yielded first — which SUSPENDS the generator) and
    ``pre_ready_snapshot`` (the in-flight text replay). The relay
    keeps publishing deltas during the post-``ready_event`` gap. The fix
    captures the replay snapshot synchronously at slot registration —
    before the suspension — so a gap delta lands ONLY on the live tail,
    not in both the replay and the tail.

    1. A turn streams ``response.created`` + two deltas with NO
       subscriber connected — lost to the live stream (no replay
       buffer), recoverable only from the in-flight index.
    2. A client subscribes with ``ready_event`` + ``pre_ready_snapshot``,
       exactly as the route does.
    3. After the ack arrives, the relay publishes one more delta ("!")
       in the gap. The slot is registered, so it joins the live tail;
       the snapshot was already frozen at registration without it.
    4. The bubble renders the recovered prefix once + the gap delta once.

    Breakage that turns this red: moving the snapshot read back behind
    ``yield ready_event`` (into the async ``on_subscribed`` hook). Then
    "!" is in BOTH the replayed snapshot text AND the live tail, and the
    bubble renders "Hello world!!" instead of "Hello world!".
    """
    from omnigent.runtime import inflight_text

    inflight_text.reset_for_tests()
    cid = "conv_window"
    created = {
        "type": "response.created",
        "response": {"id": "resp_1", "model": "nessie", "status": "in_progress", "created_at": 1},
    }
    # (1) Prefix streamed before any subscriber connected — only in the
    # in-flight index, never on a queue.
    session_stream.publish(cid, created)
    session_stream.publish(cid, {"type": "response.output_text.delta", "delta": "Hello "})
    session_stream.publish(cid, {"type": "response.output_text.delta", "delta": "world"})

    # (2) Exactly what the /stream route passes: a sync pre_ready_snapshot
    # reading the real index, plus the ready_event ack. The snapshot is
    # captured synchronously inside this first __anext__, before the
    # ready_event below is yielded.
    gen = session_stream.subscribe(
        cid,
        ready_event={"type": "session.heartbeat"},
        pre_ready_snapshot=lambda: inflight_text.snapshot_for(cid),
    )
    deltas: list[str] = []
    created_replays = 0
    try:
        ev0 = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        # The ack is first; the replay snapshot is already frozen.
        assert ev0 == {"type": "session.heartbeat"}, f"expected ready_event ack first, got {ev0!r}"

        # (3) Gap publish: slot is registered, so "!" lands on the live
        # tail; the frozen snapshot does not contain it.
        session_stream.publish(cid, {"type": "response.output_text.delta", "delta": "!"})

        # Drain the replay (created + joined prefix) then the live tail.
        for _ in range(8):
            try:
                ev = await asyncio.wait_for(gen.__anext__(), timeout=0.3)
            except TimeoutError:
                break
            if ev.get("type") == "response.created":
                created_replays += 1
            elif ev.get("type") == "response.output_text.delta":
                deltas.append(ev["delta"])
    finally:
        await gen.aclose()
        inflight_text.reset_for_tests()

    # (4) Recovered prefix once + gap delta once. "Hello world!!" (or
    # "Hello worldHello world!") would mean the gap delta was counted in
    # both the replay and the live tail — the double-render.
    assert "".join(deltas) == "Hello world!", (
        f"rendered bubble was {''.join(deltas)!r}; expected 'Hello world!' "
        f"(prefix once + gap delta once). A duplicate means the snapshot "
        f"read drifted back behind the ready_event yield."
    )
    # Exactly one replayed response.created opens the bubble once; a
    # second would re-open it and (in append-only clients) duplicate.
    assert created_replays == 1, f"expected 1 replayed response.created, got {created_replays}"
    # The joined prefix is replayed exactly once across all deltas.
    assert deltas.count("Hello world") == 1, (
        f"joined prefix should be replayed exactly once, got deltas={deltas!r}"
    )


# ── SSE-event debug logging ───────────────────────────────────────────────────


def test_sse_retains_nested_delivery_ids_without_consumed_content() -> None:
    assert session_stream._sse_safe_attributes(
        {
            "type": "session.input.consumed",
            "data": {
                "item_id": "item_saved",
                "cleared_pending_id": "pending_" + "a" * 32,
                "data": {"content": [{"text": "private prompt"}]},
                "created_by": "person@example.com",
            },
        }
    ) == {"item_id": "item_saved", "cleared_pending_id": "pending_" + "a" * 32}
    event = {
        "type": "response.output_item.done",
        "item": {"id": "error_saved", "type": "error", "response_id": "resp_nested"},
    }
    assert session_stream._sse_safe_attributes(event)["response_id"] == "resp_nested"
    event["item"]["response_id"] = "x" * 256
    assert session_stream._sse_safe_attributes(event)["response_id"] == "x" * 256
    event["item"]["response_id"] = "x" * 257
    assert "response_id" not in session_stream._sse_safe_attributes(event)
    event["item"]["response_id"] = "resp_nested"
    event["response_id"] = "resp_envelope"
    assert session_stream._sse_safe_attributes(event)["response_id"] == "resp_envelope"
    event["response"] = {"id": "resp_object"}
    assert session_stream._sse_safe_attributes(event)["response_id"] == "resp_object"
    failed = {
        "type": "response.failed",
        "response": {"id": "resp_failed", "error": {"message": "private failure"}},
        "input_stable_id": "a" * 32,
    }
    assert session_stream._sse_safe_attributes(failed) == {
        "response_id": "resp_failed",
        "input_stable_id": "a" * 32,
    }
    failed["input_stable_id"] = "private prompt"
    assert session_stream._sse_safe_attributes(failed) == {"response_id": "resp_failed"}


def test_sse_consumed_id_extraction_is_event_specific_and_type_checked() -> None:
    data = {"item_id": {"text": "private prompt"}, "cleared_pending_id": "x" * 257}
    assert (
        session_stream._sse_safe_attributes({"type": "session.input.consumed", "data": data}) == {}
    )
    assert (
        session_stream._sse_safe_attributes(
            {"type": "response.output_text.delta", "data": {"item_id": "private prompt"}}
        )
        == {}
    )


def test_sse_safe_attributes_whitelists_ids_and_excludes_content() -> None:
    # The whitelist captures identifiers/dimensions and NEVER content — no model
    # text, tool arguments/outputs, message data, error messages, or the
    # human/LLM-authored free text carried in reason / blocked_on.
    event = {
        "type": "response.output_item.done",
        "response": {"id": "resp_123", "output": [{"secret": "assistant text"}]},
        "item": {
            "id": "item_1",
            "type": "function_call",
            "arguments": '{"query": "pii"}',
            "data": "PII payload",
        },
        "call_id": "call_9",
        "message_id": "msg_5",
        "index": 3,
        "final": True,
        "tool_name": "search.web",
        "status": "completed",
        "delta": "streamed model tokens",
        # Free-text fields that must NOT be captured (e.g. an LLM-generated
        # policy deny reason quoting the content it evaluated).
        "reason": "blocked because the prompt asked to exfiltrate secret_pii_value",
        "blocked_on": "waiting on user secret_pii_value confirmation",
        "error": {"code": "timeout", "source": "llm", "message": "raw provider detail"},
    }
    attrs = session_stream._sse_safe_attributes(event)
    assert attrs["response_id"] == "resp_123"
    assert attrs["item_id"] == "item_1"
    assert attrs["item_type"] == "function_call"
    assert attrs["call_id"] == "call_9"
    assert attrs["message_id"] == "msg_5"
    assert attrs["index"] == 3
    assert attrs["final"] is True
    assert attrs["status"] == "completed"
    assert attrs["error_code"] == "timeout"
    assert attrs["error_source"] == "llm"
    # Free-text / author-defined dimensions are excluded outright.
    assert "reason" not in attrs
    assert "blocked_on" not in attrs
    assert "tool_name" not in attrs
    # No content leaks, in any key or value.
    flat = repr(attrs).lower()
    for forbidden in (
        "delta",
        "arguments",
        "data",
        "message",
        "output",
        "reason",
        "blocked_on",
        "tool_name",
    ):
        assert forbidden not in attrs
    for leaked in (
        "streamed model tokens",
        "pii",
        "assistant text",
        "raw provider detail",
        "secret_pii_value",
    ):
        assert leaked.lower() not in flat


@pytest.mark.parametrize("count", [0, 2])
def test_sse_status_preserves_background_task_count_without_details(count: int) -> None:
    attrs = session_stream._sse_safe_attributes(
        {
            "type": "session.status",
            "status": "idle",
            "background_task_count": count,
            "background_tasks": [{"description": "private shell command"}],
            "blocked_on": "private task description",
        }
    )
    assert attrs == {"status": "idle", "background_task_count": count}


@pytest.mark.parametrize("count", [None, -1, True, False, 1.5, "2", "private text", {}, []])
def test_sse_status_omits_invalid_background_task_count(count: object) -> None:
    assert (
        session_stream._sse_safe_attributes(
            {"type": "session.status", "background_task_count": count}
        )
        == {}
    )


def test_sse_background_task_count_is_status_specific() -> None:
    assert session_stream._sse_safe_attributes({"type": "session.status"}) == {}
    assert (
        session_stream._sse_safe_attributes(
            {"type": "response.completed", "background_task_count": 2}
        )
        == {}
    )


def test_sse_child_creation_preserves_relationship_without_content() -> None:
    attrs = session_stream._sse_safe_attributes(
        {
            "type": "session.created",
            "conversation_id": "parent",
            "parent_session_id": "parent",
            "child_session_id": "child",
            "agent_id": "agent",
            "title": "private task description",
            "data": {"prompt": "private prompt"},
        }
    )
    assert attrs == {
        "parent_session_id": "parent",
        "child_session_id": "child",
        "agent_id": "agent",
    }


def test_sse_safe_attributes_captures_level_and_code_for_error_items() -> None:
    # Level and code on an error item must be captured so dashboards can
    # exclude info-level notices from error-rate metrics.
    info_event = {
        "type": "response.output_item.done",
        "item": {
            "id": "item_notice",
            "type": "error",
            "source": "execution",
            "code": "pi_native_effort_ignored",
            "message": "effort ignored for gateway-routed model: thinking disabled",
            "level": "info",
        },
    }
    attrs = session_stream._sse_safe_attributes(info_event)
    assert attrs["item_type"] == "error"
    assert attrs["item_level"] == "info"
    assert attrs["item_code"] == "pi_native_effort_ignored"
    # message text must never reach the debug table
    assert "message" not in attrs
    flat = repr(attrs).lower()
    assert "effort ignored" not in flat
    assert "thinking disabled" not in flat


def test_sse_safe_attributes_omits_level_and_code_for_non_error_items() -> None:
    # level/code are error-item-specific; they must not appear for other types.
    event = {
        "type": "response.output_item.done",
        "item": {"id": "item_msg", "type": "message", "level": "info", "code": "some_code"},
    }
    attrs = session_stream._sse_safe_attributes(event)
    assert attrs["item_type"] == "message"
    assert "item_level" not in attrs
    assert "item_code" not in attrs


def test_sse_safe_attributes_omits_oversized_code() -> None:
    # codes longer than 64 chars are not captured (guard against free-form text).
    long_code = "x" * 65
    event = {
        "type": "response.output_item.done",
        "item": {"id": "item_e", "type": "error", "code": long_code},
    }
    attrs = session_stream._sse_safe_attributes(event)
    assert "item_code" not in attrs


def test_sse_safe_attributes_uses_real_serializer_for_destructive_error() -> None:
    # A destructive error item (no level) built through the real to_api_dict()
    # serializer must have item_code and item_source captured, and item_level
    # must be absent (the dashboard treats missing as "error").
    from omnigent.entities.conversation import ConversationItem, ErrorData
    from omnigent.server.schemas import OutputItemDoneEvent

    persisted = ConversationItem(
        id="item_destruct",
        type="error",
        status="completed",
        response_id="resp_test",
        created_at=1753900000,
        data=ErrorData(
            source="execution",
            code="native_terminal_start_failed",
            message="terminal failed to start; do not log this",
        ),
    )
    event = OutputItemDoneEvent(type="response.output_item.done", item=persisted.to_api_dict())
    attrs = session_stream._sse_safe_attributes(event.model_dump())
    assert attrs["item_type"] == "error"
    assert attrs["item_code"] == "native_terminal_start_failed"
    assert attrs["item_source"] == "execution"
    # No level means the dashboard should count this as a failure.
    assert "item_level" not in attrs
    # message text must never reach the debug table
    assert "message" not in attrs
    flat = repr(attrs).lower()
    assert "terminal failed" not in flat
    assert "do not log" not in flat


def test_sse_safe_attributes_uses_real_serializer_for_info_notice() -> None:
    # An info-level notice built through the real to_api_dict() serializer must
    # have item_level="info", item_code, and item_source captured.
    from omnigent.entities.conversation import ConversationItem, ErrorData
    from omnigent.server.schemas import OutputItemDoneEvent

    persisted = ConversationItem(
        id="item_notice",
        type="error",
        status="completed",
        response_id="resp_test",
        created_at=1753900000,
        data=ErrorData(
            source="execution",
            code="managed_sandbox_workspace_reset",
            message="workspace reset notice; do not log this",
            level="info",
        ),
    )
    event = OutputItemDoneEvent(type="response.output_item.done", item=persisted.to_api_dict())
    attrs = session_stream._sse_safe_attributes(event.model_dump())
    assert attrs["item_type"] == "error"
    assert attrs["item_level"] == "info"
    assert attrs["item_code"] == "managed_sandbox_workspace_reset"
    assert attrs["item_source"] == "execution"
    assert "message" not in attrs


@contextlib.contextmanager
def _capturing_sse_logger() -> Iterator[list[logging.LogRecord]]:
    """Attach a capturing handler to the SSE logger for the duration of the block."""
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = session_stream.sse_event_logger()
    old_level = logger.level
    logger.setLevel(logging.INFO)
    handler = _Capture()
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def test_log_sse_event_logs_kept_and_skips_noise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    with _capturing_sse_logger() as records:
        session_stream._log_sse_event(
            "conv_1", {"type": "response.completed", "response": {"id": "resp_1"}, "delta": "text"}
        )
        session_stream._log_sse_event("conv_1", {"type": "response.heartbeat"})
        session_stream._log_sse_event("conv_1", {"type": "session.terminal.activity"})
        session_stream._log_sse_event(
            "conv_1", {"type": "response.failed", "error": {"code": "timeout", "message": "x"}}
        )

    # Heartbeat + terminal-activity skipped; the two meaningful events logged.
    assert [r.event_name for r in records] == ["response.completed", "response.failed"]
    completed = records[0]
    assert completed.session_id == "conv_1"
    assert completed.levelno == logging.INFO
    assert completed.attributes == {"response_id": "resp_1"}  # no delta text
    failed = records[1]
    assert failed.levelno == logging.WARNING  # failures flagged in the level column
    assert failed.attributes.get("error_code") == "timeout"
    assert "message" not in failed.attributes


def test_log_sse_event_noop_when_sink_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: False)
    with _capturing_sse_logger() as records:
        session_stream._log_sse_event("conv_1", {"type": "response.completed"})
    assert records == []


@pytest.mark.parametrize(
    ("elicitation_id", "expected_digest"),
    [
        (
            "native/custom gate:é",
            "e1b75708558486df88c761b266d879e5ba8fbf17d1ffea6c8693e26522989b37",
        ),
        (
            "x" * 256,
            "85e62acd750c4eb56b7b6a1d66dca5bfaac5f062608a1a893410d0288936c09a",
        ),
        (
            "elicit_" + "a" * 32,
            "f1b249618ab407dc6c4bbc6bb404e7f70248a7b689e4c65bad044ef25a845160",
        ),
    ],
    ids=["custom-unicode", "length-boundary", "generated"],
)
def test_elicitation_lifecycle_reaches_debug_rows_without_capability_or_payload(
    monkeypatch: pytest.MonkeyPatch, elicitation_id: str, expected_digest: str
) -> None:
    from omnigent.debug_logging import record_to_row

    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    events = [
        {
            "type": event_type,
            "elicitation_id": elicitation_id,
            "elicitation_id_sha256": "caller-supplied-digest",
            "params": {"message": "private question", "tool_name": "private tool"},
            "content": {"answer": "private answer"},
            "action": "private action",
        }
        for event_type in ("response.elicitation_request", "response.elicitation_resolved")
    ]
    with _capturing_sse_logger() as records:
        for event in events:
            session_stream.publish("conv_elicitation", event)

    rows = [record_to_row(record, source="server") for record in records]
    assert [row["event_name"] for row in rows] == [event["type"] for event in events]
    assert [row["attributes"] for row in rows] == [
        {"elicitation_id_sha256": expected_digest},
        {"elicitation_id_sha256": expected_digest},
    ]
    assert all(event["elicitation_id"] == elicitation_id for event in events)
    assert all(event["params"]["message"] == "private question" for event in events)


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {},
        {"elicitation_id": None},
        {"elicitation_id": 42},
        {"elicitation_id": True},
        {"elicitation_id": {}},
        {"elicitation_id": []},
        {"elicitation_id": ""},
        {"elicitation_id": "x" * 257},
        {"elicitation_id": "\ud800"},
    ],
    ids=["missing", "null", "integer", "boolean", "mapping", "list", "empty", "long", "surrogate"],
)
def test_malformed_elicitation_identity_keeps_logging_and_neighbor_correlation(
    monkeypatch: pytest.MonkeyPatch, invalid_fields: dict[str, Any]
) -> None:
    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    request = {"type": "response.elicitation_request", "elicitation_id": "native/custom gate:é"}
    resolved = {**request, "type": "response.elicitation_resolved"}
    with _capturing_sse_logger() as records:
        for event in (
            request,
            {"type": request["type"], "response_id": "resp_gate", **invalid_fields},
            {"type": resolved["type"], "response_id": "resp_gate", **invalid_fields},
            resolved,
        ):
            session_stream._log_sse_event("conv_elicitation", event)

    assert len(records) == 4
    expected = {
        "elicitation_id_sha256": "e1b75708558486df88c761b266d879e5ba8fbf17d1ffea6c8693e26522989b37"
    }
    assert records[0].attributes == records[3].attributes == expected
    assert records[1].attributes == records[2].attributes == {"response_id": "resp_gate"}


def test_elicitation_digest_is_event_specific_and_uses_exact_identifier_bytes() -> None:
    canonical = session_stream._sse_safe_attributes(
        {"type": "response.elicitation_request", "elicitation_id": "native/custom gate:é"}
    )
    assert canonical == {
        "elicitation_id_sha256": "e1b75708558486df88c761b266d879e5ba8fbf17d1ffea6c8693e26522989b37"
    }
    for different in (" native/custom gate:é", "native/custom gate:e\u0301"):
        assert (
            session_stream._sse_safe_attributes(
                {"type": "response.elicitation_resolved", "elicitation_id": different}
            )
            != canonical
        )
    assert (
        session_stream._sse_safe_attributes(
            {
                "type": "response.output_text.delta",
                "elicitation_id": "native/custom gate:é",
                "elicitation_id_sha256": "caller-supplied-digest",
            }
        )
        == {}
    )


@pytest.mark.parametrize("event_type", ["session.usage", "response.completed"])
def test_usage_reaches_debug_log_rows(monkeypatch: pytest.MonkeyPatch, event_type: str) -> None:
    from omnigent.debug_logging import current_user_id_scope, record_to_row

    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 135,
        "cache_read_input_tokens": 10,
        "cache_creation_input_tokens": 5,
        "cost_usd": 0.25,
        "prompt": "private prompt",
    }
    if event_type == "session.usage":
        event = {
            "type": event_type,
            "usage_by_model": {
                "private model name": usage,
                "second": {
                    "input_tokens": 50,
                    "output_tokens": 10,
                    "total_tokens": 60,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
            "total_cost_usd": 0.5,
        }
    else:
        event = {
            "type": event_type,
            "response": {"id": "response_1", "usage": usage, "output": "private output"},
        }
    with current_user_id_scope("owner@example.com"), _capturing_sse_logger() as records:
        session_stream.publish("automation_session", event)
        row = record_to_row(records[0], "server")

    assert row["session_id"] == "automation_session"
    assert row["user_id"] == "owner@example.com"
    assert row["event_name"] == event_type
    attrs = row["attributes"]
    assert attrs["input_tokens"] == ("150" if event_type == "session.usage" else "100")
    assert attrs["output_tokens"] == ("30" if event_type == "session.usage" else "20")
    assert attrs["total_tokens"] == ("195" if event_type == "session.usage" else "135")
    assert attrs["cache_read_input_tokens"] == "10"
    assert attrs["cache_creation_input_tokens"] == "5"
    if event_type == "session.usage":
        assert attrs["usage_kind"] == "cumulative"
        assert attrs["usage_scope"] == "session_subtree"
        assert attrs["total_cost_usd"] == "0.5"
        assert "cost_usd" not in attrs
    else:
        assert attrs["usage_kind"] == "delta"
        assert attrs["usage_scope"] == "response"
        assert attrs["cost_usd"] == "0.25"
    assert "private" not in repr(row)


@pytest.mark.parametrize(
    "value", [None, -1, True, "private text", {}, [], float("nan"), float("inf")]
)
def test_sse_usage_omits_invalid_numbers(value: object) -> None:
    usage = {"input_tokens": value, "cost_usd": value}
    for event in (
        {"type": "response.completed", "response": {"usage": usage}},
        {"type": "session.usage", "usage_by_model": {"model": usage}},
    ):
        assert session_stream._sse_safe_attributes(event) == {}


def test_sse_usage_keeps_missing_counts_unknown_and_ignores_other_events() -> None:
    assert session_stream._sse_safe_attributes(
        {"type": "session.usage", "context_tokens": 2000, "total_cost_usd": 0.25}
    ) == {
        "context_tokens": 2000,
        "total_cost_usd": 0.25,
        "usage_kind": "cumulative",
        "usage_scope": "session_subtree",
    }
    for event_type in ("response.in_progress", "response.failed", "response.output_item.done"):
        assert (
            session_stream._sse_safe_attributes(
                {"type": event_type, "response": {"usage": {"input_tokens": 100}}}
            )
            == {}
        )


@pytest.mark.parametrize("partial_bucket", [{"total_cost_usd": 0.5}, {"input_tokens": -1}, None])
def test_sse_usage_does_not_report_partial_model_totals(partial_bucket: object) -> None:
    assert session_stream._sse_safe_attributes(
        {
            "type": "session.usage",
            "usage_by_model": {"reported": {"input_tokens": 100}, "unknown": partial_bucket},
            "total_cost_usd": 1.0,
        }
    ) == {"total_cost_usd": 1.0, "usage_kind": "cumulative", "usage_scope": "session_subtree"}


@contextlib.contextmanager
def _capturing_audit_logger() -> Iterator[list[logging.LogRecord]]:
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = session_stream.audit_event_logger()
    old_level = logger.level
    logger.setLevel(logging.INFO)
    handler = _Capture()
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def test_log_sse_event_emits_turn_finished_on_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    # A terminal SSE event emits one first-class turn_finished audit row carrying
    # the outcome + safe ids; a non-terminal event emits none.
    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    monkeypatch.setattr(session_stream, "debug_sink_enabled", lambda: True)
    with _capturing_audit_logger() as records:
        session_stream._log_sse_event(
            "conv_1", {"type": "response.completed", "response": {"id": "resp_1"}}
        )
        session_stream._log_sse_event(
            "conv_1", {"type": "response.failed", "error": {"code": "timeout", "message": "x"}}
        )
        session_stream._log_sse_event("conv_1", {"type": "response.output_text.delta"})

    assert [r.event_name for r in records] == ["turn_finished", "turn_finished"]
    completed = records[0]
    assert completed.session_id == "conv_1"
    assert completed.levelno == logging.INFO
    assert completed.attributes == {"outcome": "completed", "response_id": "resp_1"}
    failed = records[1]
    assert failed.levelno == logging.WARNING
    # A failed turn is the authoritative blocking signal; error_impact rides the
    # same row so "sessions actually blocked" is a direct query. No message text.
    assert failed.attributes == {
        "outcome": "failed",
        "error_code": "timeout",
        "error_impact": "blocking",
        "error_phase": "turn",
    }


@pytest.mark.parametrize("legacy_error", [False, True])
@pytest.mark.parametrize("source", ["llm", "execution", "tool", "harness"])
def test_failed_event_logs_nested_error_code_without_content(
    monkeypatch: pytest.MonkeyPatch,
    legacy_error: bool,
    source: Literal["llm", "execution", "tool", "harness"],
) -> None:
    """Typed harness failures retain their code in both diagnostic streams."""
    from omnigent.server.schemas import ErrorDetail, FailedEvent, ResponseObject

    event = FailedEvent(
        type="response.failed",
        source=source,
        response=ResponseObject(
            id="resp_failed",
            status="failed",
            model="test-agent",
            created_at=1,
            error=ErrorDetail(code="runner_error", message="private failure detail"),
            output=[{"text": "private assistant output"}],
        ),
    ).model_dump(mode="json", exclude_none=True)
    if legacy_error:
        event["error"] = {
            "code": "legacy_error",
            "source": "execution",
            "message": "private legacy detail",
        }
    expected_code = "legacy_error" if legacy_error else "runner_error"
    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    monkeypatch.setattr(session_stream, "debug_sink_enabled", lambda: True)
    with _capturing_sse_logger() as sse_records, _capturing_audit_logger() as audit_records:
        session_stream._log_sse_event("conv_failed", event)

    assert len(sse_records) == len(audit_records) == 1
    assert sse_records[0].attributes == {
        "response_id": "resp_failed",
        "error_code": expected_code,
        "error_source": source,
    }
    assert audit_records[0].attributes == {
        "outcome": "failed",
        "response_id": "resp_failed",
        "error_code": expected_code,
        "error_source": source,
        "error_impact": "blocking",
        "error_phase": "turn",
    }
    for record in [*sse_records, *audit_records]:
        assert record.session_id == "conv_failed"
        assert record.levelno == logging.WARNING
        assert "private" not in record.getMessage()


@pytest.mark.parametrize("source", [None, "private provider text", {"private": "data"}, []])
def test_failed_event_logs_omit_unrecognized_sources(
    monkeypatch: pytest.MonkeyPatch, source: object
) -> None:
    """Unvalidated source data must not enter diagnostics or suppress the failure log."""
    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    monkeypatch.setattr(session_stream, "debug_sink_enabled", lambda: True)
    with _capturing_sse_logger() as sse_records, _capturing_audit_logger() as audit_records:
        session_stream._log_sse_event(
            "conv_failed",
            {"type": "response.failed", "source": source, "error": {"code": "failed"}},
        )
    assert len(sse_records) == len(audit_records) == 1
    for record in [*sse_records, *audit_records]:
        assert record.attributes["error_code"] == "failed"
        assert "error_source" not in record.attributes
