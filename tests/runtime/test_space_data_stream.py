"""The space update hub: per-space and per-viewer logs, cursors, notices, caps and the ring."""

from __future__ import annotations

import asyncio
import threading

import pytest

from omnigent.runtime import space_data_stream as hub_module
from omnigent.runtime.space_data_stream import CLOSE_MOVED, SpaceUpdateHub

SPACE = "a" * 32
OTHER_SPACE = "b" * 32
CHANGE = {"collection": "cards", "id": "r1", "version": "v1", "deleted": False}


def _from_thread(function, *args) -> None:  # type: ignore[no-untyped-def]
    thread = threading.Thread(target=function, args=args)
    thread.start()
    thread.join()


async def _settle() -> None:
    # Loop callbacks scheduled from threads run in order; a few turns drain them.
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.mark.parametrize("scope", ["shared", "viewer"])
async def test_a_change_from_another_thread_reaches_the_space_log_in_order(scope: str) -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    hub.subscribe(SPACE, "bob")
    cursor = hub.cursor(SPACE, "alice")
    bob = hub.cursor(SPACE, "bob")

    _from_thread(hub.publish, SPACE, scope, CHANGE, "alice")
    await _settle()

    assert cursor.space.head == 1
    log = cursor.space if scope == "shared" else cursor.viewer
    [event] = log.entries
    assert event["seq"] == 1 and event["scope"] == scope
    assert event["incarnation"] == cursor.space.incarnation
    if scope == "shared":
        # Every cursor of the scope sees it: another viewer's cursor reads the same log.
        assert bob.space.entries == cursor.space.entries
        assert not bob.viewer.entries
    else:
        # A viewer change reaches its own log only, and never the shared log; the space's
        # head still advances, so every socket on it is woken to look.
        assert not bob.viewer.entries and not cursor.space.entries
        assert not bob.space.entries
    # The space's head still advances, so every socket on it is woken to look.
    assert bob.space.head == 1


async def test_sequences_are_per_space_and_increase_at_each_commit() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    hub.subscribe(OTHER_SPACE, "alice")
    first = hub.cursor(SPACE, "alice")
    other = hub.cursor(OTHER_SPACE, "alice")

    hub.publish(SPACE, "shared", CHANGE, "alice")
    hub.publish(SPACE, "shared", CHANGE, "alice")
    await _settle()

    assert [event["seq"] for event in first.space.entries] == [1, 2]
    assert not other.space.entries
    assert other.space.head == 0


async def test_a_commit_wakes_a_popular_space_in_chunks_not_in_one_callback() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1000)
    cursors = []
    for index in range(200):
        assert hub.subscribe(SPACE, f"user-{index}") is not None
        cursors.append(hub.cursor(SPACE, f"user-{index}"))
    waiters = [asyncio.get_running_loop().create_future() for _ in range(200)]
    cursors[0].space.waiters.extend(waiters)

    hub.publish(SPACE, "shared", CHANGE, "user-0")
    woken_per_turn = []
    for _ in range(10):
        before = sum(waiter.done() for waiter in waiters)
        await asyncio.sleep(0)
        woken_per_turn.append(sum(waiter.done() for waiter in waiters) - before)

    # One pass per turn, and no turn wakes more than one chunk.
    assert max(woken_per_turn) <= hub_module.WAKE_CHUNK
    assert woken_per_turn[0] == 0 or woken_per_turn[0] <= hub_module.WAKE_CHUNK
    assert sum(woken_per_turn) == 200
    assert cursors[0].space.wake_pending is False


async def test_a_burst_of_commits_schedules_one_pending_wake_pass() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    cursor = hub.cursor(SPACE, "alice")
    waiters = [asyncio.get_running_loop().create_future() for _ in range(3)]
    cursor.space.waiters.extend(waiters)
    scheduled: list[object] = []
    loop = asyncio.get_running_loop()
    original = loop.call_soon

    def counting(callback, *arguments, **keywords):  # type: ignore[no-untyped-def]
        if callback == hub._wake_chunk:
            scheduled.append(callback)
        return original(callback, *arguments, **keywords)

    loop.call_soon = counting  # type: ignore[method-assign]
    try:
        for _ in range(20):
            hub.publish(SPACE, "shared", CHANGE, "alice")
        await _settle()
    finally:
        loop.call_soon = original  # type: ignore[method-assign]

    assert len(scheduled) == 1
    assert all(waiter.done() for waiter in waiters)


async def test_a_commit_to_an_unwatched_space_creates_no_log() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(OTHER_SPACE, "alice")  # so the loop is known
    hub.publish(SPACE, "shared", CHANGE, "alice")
    await _settle()

    assert SPACE not in hub._logs
    cursor = hub.cursor(SPACE, "alice")
    assert cursor.seq == 0 and not cursor.space.entries


async def test_a_watched_log_is_never_evicted_and_a_new_space_is_refused_at_capacity() -> None:
    hub = SpaceUpdateHub(max_spaces=1)
    watched = hub.subscribe(SPACE, "alice")
    assert watched is not None
    first = hub.cursor(SPACE, "alice")

    with pytest.raises(hub_module.HubBusy):
        hub.cursor(OTHER_SPACE, "alice")
    await _settle()
    assert not first.space.evicted
    assert hub._logs[SPACE] is first.space


async def test_an_unwatched_log_is_evicted_for_capacity_and_its_cursor_resyncs() -> None:
    hub = SpaceUpdateHub(max_spaces=1)
    first_socket = hub.subscribe(SPACE, "alice")
    assert first_socket is not None
    first = hub.cursor(SPACE, "alice")
    hub.unsubscribe(first_socket)
    other_socket = hub.subscribe(OTHER_SPACE, "alice")
    assert other_socket is not None
    hub.cursor(OTHER_SPACE, "alice")
    await _settle()

    assert first.space.evicted


async def test_a_slow_cursor_is_behind_once_the_ring_passes_it() -> None:
    hub = SpaceUpdateHub(ring_size=4)
    hub.subscribe(SPACE, "alice")
    slow = hub.cursor(SPACE, "alice")

    for _ in range(6):
        hub.publish(SPACE, "shared", CHANGE, "alice")
    await _settle()

    assert len(slow.space.entries) == 4
    # The ring retains the newest entries, exactly: the ring's size bounds the tail.
    assert [event["seq"] for event in slow.space.entries] == [3, 4, 5, 6]
    assert slow.space.dropped_through == 2
    assert slow.space.dropped_through > slow.seq
    # A cursor taken after the ring moved reads from the current head and is not behind.
    fresh = hub.cursor(SPACE, "alice")
    assert fresh.seq == 6 and fresh.space.dropped_through == 2


async def test_a_closed_space_marks_the_cursor_evicted_and_a_new_log_has_a_new_incarnation() -> (
    None
):
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    before = hub.cursor(SPACE, "alice")

    hub.close_space(SPACE, CLOSE_MOVED)
    await _settle()
    after = hub.cursor(SPACE, "alice")

    assert before.space.evicted and before.space.closed == CLOSE_MOVED
    assert before.viewer.evicted
    assert after.space is not before.space
    assert after.space.incarnation != before.space.incarnation
    assert not after.space.evicted


async def test_closing_a_space_notifies_a_socket_registered_before_its_log_existed() -> None:
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe(SPACE, "alice")
    assert subscriber is not None

    hub.close_space(SPACE, CLOSE_MOVED)
    await _settle()

    assert subscriber.closed == CLOSE_MOVED
    assert subscriber.notice.is_set()


async def test_closing_a_space_reaches_only_that_space_s_sockets() -> None:
    hub = SpaceUpdateHub()
    closed = hub.subscribe(SPACE, "alice")
    other = hub.subscribe(OTHER_SPACE, "alice")
    assert closed is not None and other is not None

    hub.close_space(SPACE, CLOSE_MOVED)
    await _settle()

    assert closed.closed == CLOSE_MOVED
    assert other.closed is None and not other.notice.is_set()


async def test_revoking_a_user_reaches_only_that_user_on_that_space() -> None:
    hub = SpaceUpdateHub()
    alice = hub.subscribe(SPACE, "alice")
    bob = hub.subscribe(SPACE, "bob")
    alice_elsewhere = hub.subscribe(OTHER_SPACE, "alice")
    assert alice is not None and bob is not None and alice_elsewhere is not None

    hub.revoke_user(SPACE, "alice")
    await _settle()

    assert alice.revoked and alice.notice.is_set()
    assert not bob.revoked and not bob.notice.is_set()
    assert not alice_elsewhere.revoked


async def test_revoking_a_user_s_sockets_reaches_their_spaces_and_no_other_user() -> None:
    hub = SpaceUpdateHub()
    alice = hub.subscribe(SPACE, "alice")
    alice_elsewhere = hub.subscribe(OTHER_SPACE, "alice")
    bob = hub.subscribe(SPACE, "bob")
    assert alice is not None and alice_elsewhere is not None and bob is not None

    hub.revoke_user_sockets("alice")
    await _settle()

    assert alice.revoked and alice.notice.is_set()
    assert alice_elsewhere.revoked and alice_elsewhere.notice.is_set()
    assert not bob.revoked and not bob.notice.is_set()


async def test_a_user_past_the_cap_is_refused_until_a_socket_leaves_and_ends_the_space() -> None:
    hub = SpaceUpdateHub(max_per_viewer=2)
    first = hub.subscribe(SPACE, "alice")
    second = hub.subscribe(SPACE, "bob")
    third = hub.subscribe(SPACE, "alice")
    assert first is not None and second is not None and third is not None
    assert hub.subscribe(SPACE, "alice") is None

    # A departure releases the user's cap; the last socket of the space reports it idle.
    assert hub.unsubscribe(third) is False
    returning = hub.subscribe(SPACE, "alice")
    assert returning is not None
    assert hub.unsubscribe(returning) is False
    assert hub.unsubscribe(first) is False
    assert hub.unsubscribe(second) is True


def test_publishing_after_the_loop_closed_is_ignored() -> None:
    hub = SpaceUpdateHub()

    async def subscribe() -> None:
        assert hub.subscribe(SPACE, "alice") is not None

    asyncio.run(subscribe())
    # The loop is gone and its sockets with it; the commit must still succeed.
    hub.publish(SPACE, "shared", CHANGE, "alice")


async def test_a_departed_viewers_log_does_not_hold_capacity_for_the_space() -> None:
    # A viewer log is keyed by the viewer's registration-aware key, not the username, as the
    # socket route registers them: a departing viewer's log is released by that key.
    hub = SpaceUpdateHub(max_spaces=2)
    hub.subscribe(SPACE, "alice", "alice-key")
    bob = hub.subscribe(SPACE, "bob", "bob-key")
    assert bob is not None
    hub.cursor(SPACE, "alice-key")
    bob_cursor = hub.cursor(SPACE, "bob-key")

    hub.unsubscribe(bob)
    await _settle()

    assert bob_cursor.viewer.evicted
    # Alice's socket keeps the space watched; a newcomer still gets a log, here and elsewhere.
    assert hub.subscribe(SPACE, "carol", "carol-key") is not None
    hub.cursor(SPACE, "carol-key")  # must not raise HubBusy: bob's log is gone


async def test_a_viewer_log_stays_while_another_socket_of_that_viewer_remains() -> None:
    hub = SpaceUpdateHub(max_spaces=4)
    first = hub.subscribe(SPACE, "bob", "bob-key")
    second = hub.subscribe(SPACE, "bob", "bob-key")
    assert first is not None and second is not None
    cursor = hub.cursor(SPACE, "bob-key")

    hub.unsubscribe(first)
    await _settle()
    assert not cursor.viewer.evicted  # the second socket still reads it

    hub.unsubscribe(second)
    await _settle()
    assert cursor.viewer.evicted


async def test_closing_a_popular_space_closes_its_sockets_in_chunks() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1000)
    subscribers = [hub.subscribe(SPACE, f"user-{index}") for index in range(200)]
    assert all(subscriber is not None for subscriber in subscribers)

    hub.reconnect_space(SPACE)
    closed_per_turn = []
    for _ in range(10):
        before = sum(subscriber.closed is not None for subscriber in subscribers)  # type: ignore[union-attr]
        await asyncio.sleep(0)
        closed_per_turn.append(
            sum(subscriber.closed is not None for subscriber in subscribers) - before  # type: ignore[union-attr]
        )

    assert max(closed_per_turn) <= hub_module.WAKE_CHUNK
    assert sum(closed_per_turn) == 200


async def test_a_space_refuses_subscribers_past_its_bound() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1000)
    hub_module_cap = hub_module.MAX_SUBSCRIBERS_PER_SPACE
    for index in range(hub_module_cap):
        assert hub.subscribe(SPACE, f"user-{index}") is not None
    assert hub.subscribe(SPACE, "one-more") is None
    assert hub.subscribe(OTHER_SPACE, "one-more") is not None
