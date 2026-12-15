"""The ownership inbox: changes posted from any thread, applied on the event loop in batches."""

from __future__ import annotations

from omnigent.server.spaces import _OwnershipInbox


def test_queued_ownership_changes_are_handed_out_in_bounded_batches_oldest_first() -> None:
    inbox = _OwnershipInbox()
    # Only the first change asks for a drain; the rest join it, however many arrive.
    scheduled = [inbox.post(("acquired", f"space-{index}", float(index))) for index in range(200)]
    assert scheduled == [True] + [False] * 199
    # A rebalance notifies one space many times: only its last change counts, so its grace
    # period runs from the last acquisition's time, and a request for it takes it alone.
    for _ in range(1000):
        inbox.post(("lost", "space-a"))
        inbox.post(("acquired", "space-a", 1.0))
    inbox.post(("acquired", "space-a", 3.0))
    assert inbox.take("space-a") == ("acquired", "space-a", 3.0)
    assert inbox.take("space-a") is None
    inbox.post(("caught_up", "space-0", 1, None, None))

    first = inbox.take_batch(64)

    assert [change[1] for change in first] == [f"space-{index}" for index in range(64)]
    # A drain has started, so the next change asks for the next drain.
    assert inbox.post(("lost", "space-x")) is True
    remaining = []
    while inbox.pending():
        remaining.extend(inbox.take_batch(64))
    assert [change[1] for change in remaining if change[0] == "acquired"] == [
        f"space-{i}" for i in range(64, 200)
    ]
    assert remaining[-2] == ("lost", "space-x")
    assert remaining[-1][0] == "caught_up"  # reports follow the ownership changes


async def test_waiting_sockets_are_woken_a_bounded_chunk_per_loop_turn() -> None:
    # A whole-cache reset wakes every socket waiting for its space to be ready, and one space's
    # change wakes all of that space's: past the log capacity, and many on one space, the loop
    # wakes at most WAKE_CHUNK of them per turn, and each of them in the end. A socket that
    # stopped waiting meanwhile is skipped.
    import asyncio
    import contextlib
    import itertools

    from omnigent.runtime.space_data_stream import MAX_LOGGED_SPACES, WAKE_CHUNK
    from omnigent.server.spaces import _SpaceSignals

    signals = _SpaceSignals()
    with contextlib.ExitStack() as waits:
        spread = [
            waits.enter_context(signals.waiting(f"{index:032x}"))
            for index in range(MAX_LOGGED_SPACES + 100)
        ]
        crowded = [waits.enter_context(signals.waiting("f" * 32)) for _ in range(3 * WAKE_CHUNK)]
        with signals.waiting("e" * 32) as left:
            pass  # stopped waiting before any wake
        woken: list[int] = []

        signals.signal("f" * 32)
        signals.signal_all()
        for _ in range(len(spread) + len(crowded)):  # one turn each at most
            await asyncio.sleep(0)  # one loop turn: one chunk
            woken.append(sum(future.done() for future in spread + crowded))

    assert woken[0] == WAKE_CHUNK
    assert all(later - earlier <= WAKE_CHUNK for earlier, later in itertools.pairwise([0, *woken]))
    assert woken[-1] == len(spread) + len(crowded)
    assert left.cancelled()
