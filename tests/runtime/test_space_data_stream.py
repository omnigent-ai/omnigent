"""The space update hub: sequences, the change ring, per-user indexing, caps and overflow."""

from __future__ import annotations

import asyncio
import threading

import pytest

from omnigent.runtime import space_data_stream as hub_module
from omnigent.runtime.space_data_stream import CLOSE_MOVED, SpaceUpdateHub

SPACE = "a" * 32
CHANGE = {"collection": "cards", "id": "r1", "version": "v1", "deleted": False}


async def _next(subscriber: hub_module.Subscriber) -> tuple[str, object]:
    return await asyncio.wait_for(subscriber.queue.get(), timeout=5)


def _from_thread(function, *args) -> None:  # type: ignore[no-untyped-def]
    thread = threading.Thread(target=function, args=args)
    thread.start()
    thread.join()


async def test_a_shared_change_from_another_thread_reaches_every_socket_of_the_space() -> None:
    hub = SpaceUpdateHub()
    first = hub.subscribe(SPACE, "alice")
    second = hub.subscribe(SPACE, "bob")
    assert first is not None and second is not None

    _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")

    kind, event = await _next(first)
    assert kind == "change" and event["seq"] == 1 and event["scope"] == "shared"
    assert (await _next(second))[1]["seq"] == 1


async def test_a_viewer_change_reaches_only_its_viewers_sockets() -> None:
    hub = SpaceUpdateHub()
    owner = hub.subscribe(SPACE, "alice")
    other = hub.subscribe(SPACE, "bob")

    _from_thread(hub.publish, SPACE, "viewer", CHANGE, "alice")
    await asyncio.sleep(0)

    assert (await _next(owner))[1]["scope"] == "viewer"
    assert other.queue.empty()


async def test_sequences_are_per_space_and_increase_at_each_commit() -> None:
    hub = SpaceUpdateHub()
    assert hub.current_seq(SPACE) == 0
    _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")
    _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")

    assert hub.current_seq(SPACE) == 2
    assert hub.current_seq("b" * 32) == 0


async def test_another_space_gets_nothing() -> None:
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe("b" * 32, "alice")

    _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")
    await asyncio.sleep(0)

    assert subscriber.queue.empty()


async def test_a_user_past_the_cap_is_refused_until_a_socket_leaves() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1)
    first = hub.subscribe(SPACE, "alice")

    assert hub.subscribe(SPACE, "alice") is None
    hub.unsubscribe(first)
    assert hub.subscribe(SPACE, "alice") is not None


async def test_closing_a_space_ends_its_sockets_with_the_code() -> None:
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe(SPACE, "alice")

    _from_thread(hub.close_space, SPACE)

    assert await _next(subscriber) == ("close", CLOSE_MOVED)


async def test_revoking_a_user_reaches_only_that_user_on_that_space() -> None:
    hub = SpaceUpdateHub()
    bob = hub.subscribe(SPACE, "bob")
    alice = hub.subscribe(SPACE, "alice")
    elsewhere = hub.subscribe("b" * 32, "bob")

    _from_thread(hub.revoke_user, SPACE, "bob")

    assert await _next(bob) == ("revoked", None)
    await asyncio.sleep(0)
    assert alice.queue.empty()
    assert elsewhere.queue.empty()


async def test_a_replay_covers_changes_after_a_snapshot_up_to_the_ring_bound() -> None:
    hub = SpaceUpdateHub(ring_size=3)
    hub.subscribe(SPACE, "bob")
    for _ in range(4):
        _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")
    await asyncio.sleep(0)

    replay = hub.replay_since(SPACE, "bob", 2)
    assert [event["seq"] for event in replay] == [3, 4]
    assert hub.replay_since(SPACE, "bob", 0) is None  # the ring no longer reaches back that far
    assert hub.replay_since(SPACE, "bob", 4) == []


async def test_a_replay_leaves_out_another_users_viewer_changes() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "bob")
    _from_thread(hub.publish, SPACE, "viewer", CHANGE, "alice")
    _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")
    await asyncio.sleep(0)

    assert [e["scope"] for e in hub.replay_since(SPACE, "bob", 0)] == ["shared"]
    assert [e["scope"] for e in hub.replay_since(SPACE, "alice", 0)] == ["viewer", "shared"]


async def test_a_full_queue_asks_for_a_resync_then_the_next_overflow_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hub_module, "MAX_QUEUED_EVENTS", 2)
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe(SPACE, "alice")
    assert subscriber is not None
    subscriber.queue = asyncio.Queue(maxsize=2)

    for seq in range(1, 6):
        hub._start_fanout(SPACE, {**CHANGE, "seq": seq, "scope": "shared", "user": None})
        await asyncio.sleep(0)

    assert subscriber.overflowed
    assert await _next(subscriber) == ("overflow", None)
    assert subscriber.queue.empty()


async def test_publishing_after_the_loop_closed_is_ignored() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    closed = asyncio.new_event_loop()
    closed.close()
    hub._loop = closed

    _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")  # must not raise
