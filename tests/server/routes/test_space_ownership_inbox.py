"""The ownership inbox: changes posted from any thread, applied on the event loop in batches."""

from __future__ import annotations

from omnigent.server.spaces import _OwnershipInbox


def test_queued_ownership_changes_are_handed_out_in_bounded_batches_oldest_first() -> None:
    inbox = _OwnershipInbox()
    # Only the first change asks for a drain; the rest join it, however many arrive.
    scheduled = [inbox.post(("acquired", f"space-{index}", float(index))) for index in range(200)]
    assert scheduled == [True] + [False] * 199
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


def test_a_spaces_queued_ownership_changes_keep_only_the_latest() -> None:
    # A rebalance notifies a space many times before the next request; only its last change
    # counts, so its grace period runs from the last acquisition's time.
    inbox = _OwnershipInbox()
    inbox.post(("acquired", "space-a", 1.0))
    inbox.post(("acquired", "space-b", 2.0))
    for _ in range(1000):
        inbox.post(("lost", "space-a"))
        inbox.post(("acquired", "space-a", 1.0))
    inbox.post(("lost", "space-a"))
    inbox.post(("acquired", "space-a", 3.0))

    # A request for space-a takes its change alone; space-b stays queued for the drain.
    assert inbox.take("space-a") == ("acquired", "space-a", 3.0)
    assert inbox.take("space-a") is None
    assert inbox.take_batch(64) == [("acquired", "space-b", 2.0)]
    assert not inbox.pending()
