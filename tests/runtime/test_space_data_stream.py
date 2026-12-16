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
    hub.subscribe(OTHER_SPACE, "alice")
    cursor = hub.cursor(SPACE, "alice")
    bob = hub.cursor(SPACE, "bob")
    other = hub.cursor(OTHER_SPACE, "alice")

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

    # Sequences are per space and increase at each commit; another space's log is untouched.
    _from_thread(hub.publish, SPACE, scope, CHANGE, "alice")
    await _settle()
    assert [event["seq"] for event in log.entries] == [1, 2]
    assert not other.space.entries and not other.viewer.entries
    assert other.space.head == 0


async def test_a_commit_wakes_a_popular_space_in_chunks_not_in_one_callback() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1000)
    cursors = []
    for index in range(200):
        assert hub.subscribe(SPACE, f"user-{index}") is not None
        cursors.append(hub.cursor(SPACE, f"user-{index}"))
    waiters = [asyncio.get_running_loop().create_future() for _ in range(200)]
    cursors[0].space.waiters.extend(waiters)

    for _ in range(20):  # a burst: one wake pass covers every commit in it
        hub.publish(SPACE, "shared", CHANGE, "user-0")
    woken_per_turn = []
    for _ in range(10):
        before = sum(waiter.done() for waiter in waiters)
        await asyncio.sleep(0)
        woken_per_turn.append(sum(waiter.done() for waiter in waiters) - before)

    # One pass per turn for the whole burst, and no turn wakes more than one chunk.
    assert max(woken_per_turn) <= hub_module.WAKE_CHUNK
    assert sum(woken_per_turn) == 200
    assert cursors[0].space.wake_pending is False


async def test_a_watched_log_is_never_evicted_and_an_unwatched_one_gives_way() -> None:
    hub = SpaceUpdateHub(max_spaces=1)
    watched = hub.subscribe(SPACE, "alice")
    assert watched is not None
    first = hub.cursor(SPACE, "alice")

    with pytest.raises(hub_module.HubBusy):
        hub.cursor(OTHER_SPACE, "alice")
    await _settle()
    assert not first.space.evicted
    assert hub._logs[SPACE] is first.space
    # A commit to a space no socket watches makes no log (so it cannot take the watched one's
    # place either), and a later cursor there starts empty.
    hub.publish(OTHER_SPACE, "shared", CHANGE, "alice")
    await _settle()
    assert OTHER_SPACE not in hub._logs

    # Once its socket leaves, the log gives way to another space's: its cursor is evicted, so
    # a reader of it resyncs.
    hub.unsubscribe(watched)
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


@pytest.mark.parametrize(
    ("operation", "reached", "closed_with"),
    [
        pytest.param(
            lambda hub: hub.close_space(SPACE, CLOSE_MOVED),
            {"alice", "bob"},
            CLOSE_MOVED,
            id="close-space",
        ),
        # A revoke on one space reaches neither another user there nor the same user elsewhere.
        pytest.param(
            lambda hub: hub.revoke_user(SPACE, "alice"), {"alice"}, None, id="revoke-on-space"
        ),
        pytest.param(
            lambda hub: hub.revoke_user_sockets("alice"),
            {"alice", "alice-elsewhere"},
            None,
            id="revoke-everywhere",
        ),
    ],
)
async def test_a_close_or_revoke_reaches_only_its_target_sockets(
    operation, reached, closed_with
) -> None:
    # Only a close's alice takes a cursor, so the other sockets have no log of their own: each
    # is reached by the hub's own index of sockets. A close also ends the logs, marking a cursor
    # on them evicted, and a later cursor reads a new log with a new incarnation.
    hub = SpaceUpdateHub()
    sockets = {
        "alice": hub.subscribe(SPACE, "alice"),
        "bob": hub.subscribe(SPACE, "bob"),
        "alice-elsewhere": hub.subscribe(OTHER_SPACE, "alice"),
    }
    assert all(socket is not None for socket in sockets.values())
    before = hub.cursor(SPACE, "alice") if closed_with is not None else None

    operation(hub)
    await _settle()

    if before is not None:
        after = hub.cursor(SPACE, "alice")
        assert before.space.evicted and before.space.closed == closed_with
        assert before.viewer.evicted
        assert after.space is not before.space
        assert after.space.incarnation != before.space.incarnation
        assert not after.space.evicted

    told = {name for name, socket in sockets.items() if socket.notice.is_set()}
    assert told == reached
    for name, socket in sockets.items():
        ended = socket.closed is not None or socket.revoked
        assert ended is (name in reached), name
        if name in reached:
            assert socket.closed == closed_with, name  # a revoke closes nothing itself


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

    # A space also refuses sockets past its own bound, whoever opens them; another space does not.
    for index in range(hub_module.MAX_SUBSCRIBERS_PER_SPACE):
        assert hub.subscribe(OTHER_SPACE, f"user-{index}") is not None
    assert hub.subscribe(OTHER_SPACE, "one-more") is None
    assert hub.subscribe(SPACE, "one-more") is not None


def test_publishing_or_asking_after_the_loop_closed_is_ignored() -> None:
    hub = SpaceUpdateHub()

    async def subscribe() -> None:
        assert hub.subscribe(SPACE, "alice") is not None

    asyncio.run(subscribe())
    # The loop is gone and its sockets with it; the commit must still succeed, and a question
    # about the sockets is answered at once, with none.
    hub.publish(SPACE, "shared", CHANGE, "alice")
    assert hub.watching_users(SPACE) == []


async def test_a_question_the_loop_cannot_answer_in_time_reconnects_the_space(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hub_module, "LOOP_ANSWER_TIMEOUT_SECONDS", 0.1)
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe(SPACE, "alice")
    assert subscriber is not None
    answers: list[list[str]] = []
    answered = threading.Event()

    def ask() -> None:
        answers.append(hub.watching_users(SPACE))
        answered.set()

    threading.Thread(target=ask).start()
    # Waiting here holds the loop, so it runs no callback until the question has given up.
    assert answered.wait(5)
    await _settle()

    assert answers == [[]]
    # Nothing was skipped: the space's sockets reconnect, to be checked again.
    assert subscriber.closed == CLOSE_MOVED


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
    carol = hub.subscribe(SPACE, "carol", "carol-key")
    assert carol is not None
    carol_cursor = hub.cursor(SPACE, "carol-key")  # must not raise HubBusy: bob's log is gone

    # A viewer's log stays while another of that viewer's sockets remains, as a second tab.
    second_tab = hub.subscribe(SPACE, "carol", "carol-key")
    assert second_tab is not None
    hub.unsubscribe(carol)
    await _settle()
    assert not carol_cursor.viewer.evicted  # the second tab still reads it
    hub.unsubscribe(second_tab)
    await _settle()
    assert carol_cursor.viewer.evicted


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
