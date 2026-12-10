"""Unit tests for the ticket order that keeps one session's inputs in arrival order.

Inputs wait for the session's runner together, then take turns to be stored and
dispatched. A request that ends without dispatching, by an error, a refusal or a
cancellation, must not hold up the inputs accepted after it.
"""

from __future__ import annotations

import asyncio

import pytest

from omnigent.server.routes.sessions.routes_events import _DispatchOrder


async def _has_turn(order: _DispatchOrder, ticket: int) -> bool:
    """Whether *ticket*'s turn comes within 50 ms."""
    try:
        await asyncio.wait_for(order.wait_for_turn(ticket), timeout=0.05)
    except TimeoutError:
        return False
    return True


async def test_tickets_take_turns_in_arrival_order() -> None:
    order = _DispatchOrder()
    first, second, third = order.take(), order.take(), order.take()

    assert await _has_turn(order, first)
    assert not await _has_turn(order, second)

    order.finish(first)
    assert await _has_turn(order, second)
    assert not await _has_turn(order, third)

    order.finish(second)
    assert await _has_turn(order, third)


async def test_a_request_cancelled_before_its_turn_does_not_hold_up_later_ones() -> None:
    order = _DispatchOrder()
    first, middle, last = order.take(), order.take(), order.take()
    middle_wait = asyncio.create_task(order.wait_for_turn(middle))
    await asyncio.sleep(0)

    # A cancelled request releases its ticket from its exit stack.
    middle_wait.cancel()
    with pytest.raises(asyncio.CancelledError):
        await middle_wait
    order.finish(middle)
    assert not await _has_turn(order, last)

    order.finish(first)
    assert await _has_turn(order, last)

    order.finish(last)
    assert await _has_turn(order, order.take())
