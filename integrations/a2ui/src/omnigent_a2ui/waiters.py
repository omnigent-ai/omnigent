"""Long-poll a waiter until the user's first action claims it.

The action ledger is the source of truth; an accepted action wakes this
process's ``/wait`` at once through :class:`WaiterSignals`, and every wait also
re-reads the ledger every :data:`POLL_INTERVAL_S`, so a click accepted by
another server process is seen too.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Iterator

from omnigent_a2ui.stores.action_store import A2uiActionStore, ActionRow

POLL_INTERVAL_S = 2.0


class WaiterSignals:
    """In-process wakeups for waiters being long-polled."""

    def __init__(self) -> None:
        # Each running /wait's event; a retried wait can overlap the one it replaces.
        self._events: dict[str, set[asyncio.Event]] = {}

    def notify(self, waiter_id: str) -> None:
        """Wake every ``/wait`` on ``waiter_id`` in this process."""
        for event in self._events.get(waiter_id, ()):
            event.set()

    @contextlib.contextmanager
    def listening(self, waiter_id: str) -> Iterator[asyncio.Event]:
        """An event set by :meth:`notify` while the block runs."""
        event = asyncio.Event()
        listeners = self._events.setdefault(waiter_id, set())
        listeners.add(event)
        try:
            yield event
        finally:
            listeners.discard(event)
            if not listeners:
                self._events.pop(waiter_id, None)


async def wait_for_action(
    actions: A2uiActionStore,
    signals: WaiterSignals,
    session_id: str,
    waiter_id: str,
    *,
    timeout_s: float,
    disconnected: Callable[[], Awaitable[bool]],
    session_closed: Callable[[], Awaitable[bool]],
) -> ActionRow | None:
    """The action that claims the waiter within ``timeout_s``, or ``None``.

    On timeout the waiter is closed, so later actions become messages; a click
    that claimed it first is still returned. Closure wins over collection: once
    the session is closed, the waiter closes and an action that claimed it is
    withdrawn instead of returned. A caller that went away stops the wait and
    leaves the waiter to the recovery sweep.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s

    async def unless_closed(action: ActionRow | None) -> ActionRow | None:
        if action is None or not await session_closed():
            return action
        await asyncio.to_thread(actions.withdraw_waiter, session_id, waiter_id)
        return None

    # Listen before the first read, so an action accepted in between still wakes us.
    with signals.listening(waiter_id) as woken:
        while True:
            woken.clear()
            if await session_closed():
                await asyncio.to_thread(actions.withdraw_waiter, session_id, waiter_id)
                return None
            status = await asyncio.to_thread(actions.waiter_status, session_id, waiter_id)
            if status == "claimed":
                poll = await asyncio.to_thread(actions.claim_for_waiter, session_id, waiter_id)
                return await unless_closed(poll.action)
            if status == "closed":
                return None
            remaining = deadline - loop.time()
            if remaining <= 0:
                return await unless_closed(
                    await asyncio.to_thread(
                        actions.close_waiter, session_id, waiter_id, keep_claim=True
                    )
                )
            if await disconnected():
                return None
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(woken.wait(), timeout=min(remaining, POLL_INTERVAL_S))
