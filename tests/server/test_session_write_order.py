"""Unit tests for the per-session write FIFO used by the single and bulk session PATCH routes."""

from __future__ import annotations

import asyncio
import threading

import pytest

from omnigent.server import session_write_order
from omnigent.server.session_write_order import (
    enqueue_session_writes,
    run_in_session_write_order,
)

pytestmark = pytest.mark.asyncio


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def _run(ticket, order: list[str], name: str) -> None:
    """Wait for *ticket*, record *name*, and hold it until the test releases it."""
    try:
        await ticket.wait()
        order.append(name)
    finally:
        ticket.release()


async def test_later_arrival_waits_for_an_earlier_one_on_a_shared_id() -> None:
    order: list[str] = []
    first = enqueue_session_writes(["s1"])
    second = enqueue_session_writes(["s1"])
    later = asyncio.create_task(_run(second, order, "second"))
    await _settle()
    assert order == [], "a later arrival must not run before the earlier one releases"
    first.release()
    await later
    assert order == ["second"]


async def test_multi_id_tickets_run_in_arrival_order_without_deadlock() -> None:
    """Three overlapping tickets: each waits only on earlier arrivals, so all finish."""
    order: list[str] = []
    a = enqueue_session_writes(["x", "y"])
    b = enqueue_session_writes(["y", "z"])
    c = enqueue_session_writes(["z", "x"])
    tasks = [
        asyncio.create_task(_run(a, order, "a")),
        asyncio.create_task(_run(b, order, "b")),
        asyncio.create_task(_run(c, order, "c")),
    ]
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    assert order == ["a", "b", "c"]
    assert session_write_order._queues == {}


async def test_duplicate_ids_in_one_ticket_do_not_wait_behind_themselves() -> None:
    order: list[str] = []
    ticket = enqueue_session_writes(["s1", "s1"])
    await asyncio.wait_for(_run(ticket, order, "only"), timeout=5)
    assert order == ["only"]
    assert session_write_order._queues == {}


async def test_a_cancelled_waiter_does_not_block_the_ones_behind_it() -> None:
    order: list[str] = []
    first = enqueue_session_writes(["s1"])
    cancelled = enqueue_session_writes(["s1"])
    behind = enqueue_session_writes(["s1"])
    waiting = asyncio.create_task(cancelled.wait())
    later = asyncio.create_task(_run(behind, order, "behind"))
    await _settle()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    cancelled.release()
    first.release()
    await asyncio.wait_for(later, timeout=5)
    assert order == ["behind"]
    assert session_write_order._queues == {}


async def test_release_hands_the_queue_to_the_next_arrival() -> None:
    order: list[str] = []
    holder = enqueue_session_writes(["s1"])
    await holder.wait()
    follower = asyncio.create_task(_run(enqueue_session_writes(["s1"]), order, "follower"))
    await _settle()
    holder.release()
    await asyncio.wait_for(follower, timeout=5)
    assert order == ["follower"]
    assert session_write_order._queues == {}


async def test_a_cancelled_writer_keeps_its_place_until_its_thread_write_finishes() -> None:
    """Cancelling a caller mid-write must not let the next arrival start before the write ends."""
    in_write = threading.Event()
    finish_write = threading.Event()
    order: list[str] = []

    def thread_write() -> None:
        in_write.set()
        finish_write.wait(timeout=10)
        order.append("first write done")

    async def first_write() -> None:
        await asyncio.to_thread(thread_write)

    async def second_write() -> None:
        order.append("second write started")

    first = asyncio.create_task(run_in_session_write_order(["s1"], first_write))
    await asyncio.to_thread(in_write.wait, 5)
    first.cancel()
    second = asyncio.create_task(run_in_session_write_order(["s1"], second_write))
    await _settle()
    assert order == [], "the next arrival started while the cancelled caller's write still ran"
    assert not first.done(), "a cancelled caller must wait for its in-flight write"
    finish_write.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, timeout=5)
    await asyncio.wait_for(second, timeout=5)
    assert order == ["first write done", "second write started"]
    assert session_write_order._queues == {}


async def test_equal_ids_in_different_workspaces_do_not_share_a_queue() -> None:
    from omnigent.db.db_models import workspace_scope

    with workspace_scope(1):
        holder = enqueue_session_writes(["s1"])
    with workspace_scope(2):
        other = enqueue_session_writes(["s1"])
    await asyncio.wait_for(other.wait(), timeout=5)
    other.release()
    holder.release()
    assert session_write_order._queues == {}


async def test_a_bulk_ticket_gives_each_place_back_once_its_item_is_done() -> None:
    """A later writer on the first id runs while the bulk ticket still holds the second."""
    order: list[str] = []
    second_item = asyncio.Event()
    bulk = enqueue_session_writes(["a", "b"])

    async def write_a() -> None:
        order.append("bulk a")

    await bulk.run("a", write_a)
    later_on_a = asyncio.create_task(_run(enqueue_session_writes(["a"]), order, "later a"))
    later_on_b = asyncio.create_task(_run(enqueue_session_writes(["b"]), order, "later b"))
    await asyncio.wait_for(later_on_a, timeout=5)
    assert order == ["bulk a", "later a"]
    assert not later_on_b.done(), "b is still the bulk ticket's"

    async def write_b() -> None:
        await second_item.wait()
        order.append("bulk b")

    running_b = asyncio.create_task(bulk.run("b", write_b))
    second_item.set()
    await asyncio.wait_for(running_b, timeout=5)
    bulk.release()
    await asyncio.wait_for(later_on_b, timeout=5)
    assert order == ["bulk a", "later a", "bulk b", "later b"]
    assert session_write_order._queues == {}
