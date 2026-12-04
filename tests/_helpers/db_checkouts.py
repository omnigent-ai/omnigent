"""Count the pooled database connections that one piece of code takes.

A route's store calls each check out a pooled connection unless they share one, and on
Postgres every checkout costs a transaction start and end. Only checkouts made in the
metered code's own context count, including its worker threads, so the app's background
loops don't make the count flaky.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event
from sqlalchemy.pool import Pool

from omnigent.db.query_context import current_query_name


class CheckoutMeter:
    """Pool checkouts seen inside :func:`meter_checkouts`, and the query each was for."""

    def __init__(self) -> None:
        self.checkouts = 0
        self.names: list[str] = []


_active_meter: contextvars.ContextVar[CheckoutMeter | None] = contextvars.ContextVar(
    "test_checkout_meter", default=None
)


@contextmanager
def meter_checkouts() -> Iterator[CheckoutMeter]:
    """Count every pool's checkouts made by code running in this context.

    An ASGI test client runs the app in the caller's task, and ``asyncio.to_thread``
    copies its context, so a request's own checkouts count and other tasks' don't.
    """
    meter = CheckoutMeter()

    def on_checkout(_dbapi: object, _record: object, _proxy: object) -> None:
        if _active_meter.get() is meter:
            meter.checkouts += 1
            meter.names.append(current_query_name() or "unnamed")

    token = _active_meter.set(meter)
    event.listen(Pool, "checkout", on_checkout)
    try:
        yield meter
    finally:
        event.remove(Pool, "checkout", on_checkout)
        _active_meter.reset(token)
