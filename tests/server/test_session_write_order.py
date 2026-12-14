"""Unit tests for the per-session write FIFO used by the single and bulk session PATCH routes."""

from __future__ import annotations

import asyncio

import pytest

from omnigent.server import session_write_order
from omnigent.server.session_write_order import enqueue_session_writes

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
