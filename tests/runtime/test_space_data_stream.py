"""The space update hub: per-space and per-viewer logs, cursors, notices, caps and the ring."""

from __future__ import annotations

import asyncio
import threading

import pytest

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


async def test_a_shared_change_from_another_thread_reaches_the_space_log_in_order() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    cursor = hub.cursor(SPACE, "alice")

    _from_thread(hub.publish, SPACE, "shared", CHANGE, "alice")
    await _settle()

    assert cursor.space.head == 1
    [event] = cursor.space.entries
    assert event["seq"] == 1 and event["scope"] == "shared"
    assert event["incarnation"] == cursor.space.incarnation


async def test_a_viewer_change_stays_in_its_viewers_log_and_out_of_the_shared_log() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    hub.subscribe(SPACE, "bob")
    alice = hub.cursor(SPACE, "alice")
    bob = hub.cursor(SPACE, "bob")

    hub.publish(SPACE, "viewer", CHANGE, "alice")
    await _settle()

    assert [event["seq"] for event in alice.viewer.entries] == [1]
    assert not bob.viewer.entries
    assert not alice.space.entries and not bob.space.entries
    # The space's head still advances, so every socket on it is woken to look.
    assert alice.space.head == bob.space.head == 1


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


async def test_one_commit_schedules_one_loop_callback_however_many_sockets_watch() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1000)
    for index in range(500):
        assert hub.subscribe(SPACE, f"user-{index}") is not None
    scheduled: list[object] = []
    original = hub._to_loop

    def spy(function, *arguments):  # type: ignore[no-untyped-def]
        scheduled.append(function)
        original(function, *arguments)

    hub._to_loop = spy  # type: ignore[method-assign]
    hub.publish(SPACE, "shared", CHANGE, "user-0")
    await _settle()

    # The commit touches the space's log once; no per-socket work runs on the committing thread.
    assert len(scheduled) == 1


async def test_a_slow_cursor_is_behind_once_the_ring_passes_it() -> None:
    hub = SpaceUpdateHub(ring_size=4)
    hub.subscribe(SPACE, "alice")
    slow = hub.cursor(SPACE, "alice")

    for _ in range(6):
        hub.publish(SPACE, "shared", CHANGE, "alice")
    await _settle()

    assert len(slow.space.entries) == 4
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
    after = hub.cursor(SPACE, "alice")
    await _settle()

    assert before.space.evicted and before.space.closed == CLOSE_MOVED
    assert before.viewer.evicted
    assert after.space is not before.space
    assert after.space.incarnation != before.space.incarnation
    assert not after.space.evicted


async def test_a_log_dropped_for_the_space_cap_is_evicted_so_its_cursor_resyncs() -> None:
    hub = SpaceUpdateHub(max_spaces=1)
    hub.subscribe(SPACE, "alice")
    hub.subscribe(OTHER_SPACE, "alice")
    first = hub.cursor(SPACE, "alice")
    hub.cursor(OTHER_SPACE, "alice")
    await _settle()

    assert first.space.evicted


async def test_a_viewer_log_is_dropped_with_its_space() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    alice = hub.cursor(SPACE, "alice")

    hub.close_space(SPACE, CLOSE_MOVED)
    await _settle()

    assert alice.viewer.evicted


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


async def test_a_user_past_the_cap_is_refused_until_a_socket_leaves() -> None:
    hub = SpaceUpdateHub(max_per_viewer=2)
    first = hub.subscribe(SPACE, "alice")
    assert hub.subscribe(SPACE, "alice") is not None
    assert hub.subscribe(SPACE, "alice") is None

    hub.unsubscribe(first)  # type: ignore[arg-type]

    assert hub.subscribe(SPACE, "alice") is not None


async def test_the_last_socket_of_a_space_reports_it_is_idle() -> None:
    hub = SpaceUpdateHub()
    first = hub.subscribe(SPACE, "alice")
    second = hub.subscribe(SPACE, "bob")
    assert first is not None and second is not None

    assert hub.unsubscribe(first) is False
    assert hub.unsubscribe(second) is True


async def test_the_ring_bounds_each_log() -> None:
    hub = SpaceUpdateHub(ring_size=3)
    hub.subscribe(SPACE, "alice")
    cursor = hub.cursor(SPACE, "alice")

    for _ in range(10):
        hub.publish(SPACE, "shared", CHANGE, "alice")
    await _settle()

    assert len(cursor.space.entries) == 3
    assert [event["seq"] for event in cursor.space.entries] == [8, 9, 10]


def test_publishing_after_the_loop_closed_is_ignored() -> None:
    hub = SpaceUpdateHub()

    async def subscribe() -> None:
        assert hub.subscribe(SPACE, "alice") is not None

    asyncio.run(subscribe())
    # The loop is gone and its sockets with it; the commit must still succeed.
    hub.publish(SPACE, "shared", CHANGE, "alice")


@pytest.mark.parametrize("scope", ["shared", "viewer"])
async def test_a_change_from_a_thread_is_visible_through_every_cursor_of_its_scope(
    scope: str,
) -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice")
    cursor = hub.cursor(SPACE, "alice")

    _from_thread(hub.publish, SPACE, scope, CHANGE, "alice")
    await _settle()

    log = cursor.space if scope == "shared" else cursor.viewer
    assert [event["seq"] for event in log.entries] == [1]
