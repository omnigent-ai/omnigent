"""Hand a session's cost deltas and turn ends to registered feature hooks, off the request path.

A feature that reacts to these events registers :class:`SessionHooks`. Until one
has its live gate open, the ``notify_*`` call sites return without starting a worker
or capturing a transcript. Eligible events carry a transcript boundary onto a
bounded queue that one worker thread drains before exiting, so a
hook can never block or fail the session path: a full queue drops the event, and
a hook's errors and slow calls are logged, never raised. Each event carries a copy
of its submitter's context variables, such as the workspace and the acting
identity, and its hooks run inside that copy.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from omnigent.db import utils as db_utils

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

#: Events waiting for the worker; more are dropped.
QUEUE_MAX = 1_000
#: A hook call slower than this is logged.
SLOW_HOOK_SECONDS = 1.0
#: Least time between two dropped-event warnings.
DROP_LOG_INTERVAL_SECONDS = 60.0


class SessionHooks(Protocol):
    """A feature's reactions to session events. Called on the worker thread, one at a time."""

    def session_hooks_enabled(self, *, cost: bool = False) -> bool:
        """Check the live, query-free gate before capturing or queuing an event."""
        ...

    def cost_delta(
        self, conversation: Conversation, owner_id: str | None, delta_usd: float
    ) -> None:
        """A priced turn added *delta_usd* to the session's cost; *owner_id* pays for it."""
        ...

    def turn_end(self, conversation: Conversation, owner_id: str | None, status: str) -> None:
        """A turn ended, as ``completed``, ``failed``, ``cancelled`` or ``incomplete``."""
        ...

    def capture_turn_end(
        self,
        session_id: str,
        owner_id: str | None,
        store: ConversationStore,
        *,
        before_position: int | None,
        last_item_id: str | None,
        capture_current: bool = False,
    ) -> Conversation | None:
        """Capture the transcript boundary, after checking the owner's feature gate."""
        ...

    def stored_turn_end(
        self,
        conversation: Conversation,
        owner_id: str | None,
        status: str,
        store: ConversationStore,
    ) -> None:
        """Resolve the owner and dispatch a captured turn end on the hook worker."""
        ...


_lock = threading.Lock()
_hooks: list[SessionHooks] = []
_Event = tuple[contextvars.Context, Callable[["SessionHooks"], None]]
_queue: queue.Queue[_Event] = queue.Queue(QUEUE_MAX)
_worker: tuple[threading.Thread, threading.Event] | None = None
_drops = 0
_last_drop_log = 0.0


def register_session_hooks(hooks: SessionHooks) -> Callable[[], None]:
    """Register passive *hooks*; returns a function that unregisters them.

    The first eligible event starts the worker, which exits when its queue empties.
    Unregistering the last hooks stops it; events still queued are dropped.
    """
    with _lock:
        _hooks.append(hooks)

    def unregister() -> None:
        global _worker
        with _lock:
            if hooks in _hooks:
                _hooks.remove(hooks)
            worker = None
            if not _hooks:
                worker, _worker = _worker, None
        if worker is not None:
            worker[1].set()
            worker[0].join(timeout=5)
            with _lock:
                if not _hooks:
                    while True:
                        try:
                            _queue.get_nowait()
                        except queue.Empty:
                            break
                        _queue.task_done()

    return unregister


def _eligible_hooks(*, cost: bool = False) -> tuple[SessionHooks, ...]:
    eligible = []
    for hooks in tuple(_hooks):
        try:
            if hooks.session_hooks_enabled(cost=cost):
                eligible.append(hooks)
        except Exception:
            _logger.exception("Could not check session hook availability")
    return tuple(eligible)


def notify_cost_delta(conversation: Conversation, owner_id: str | None, delta_usd: float) -> None:
    """Queue a session's cost delta for the hooks; a no-op when none are registered."""
    if conversation.project_id is not None and _eligible_hooks(cost=True):
        _submit(lambda hooks: hooks.cost_delta(conversation, owner_id, delta_usd))


def notify_turn_end(conversation: Conversation, owner_id: str | None, status: str) -> None:
    """Queue a session's turn end for the hooks; a no-op when none are registered."""
    if conversation.project_id is not None and _eligible_hooks():
        _submit(lambda hooks: hooks.turn_end(conversation, owner_id, status))


async def notify_stored_turn_end(
    session_id: str,
    status: str,
    store: ConversationStore,
    *,
    owner_id: str | None = None,
    before_position: int | None = None,
    last_item_id: str | None = None,
) -> None:
    """Queue a turn end with its transcript boundary fixed before later input arrives."""
    eligible = _eligible_hooks()
    if not eligible:
        return

    captured: dict[int, Conversation | None] | None = None
    if before_position is None and last_item_id is None:
        # Output-free failures have no persisted output boundary. Capture now;
        # the hook worker may run after another input has already been stored.
        captured = {}
        for hooks in eligible:
            try:
                captured[id(hooks)] = await asyncio.to_thread(
                    hooks.capture_turn_end,
                    session_id,
                    owner_id,
                    store,
                    before_position=None,
                    last_item_id=None,
                    capture_current=True,
                )
            except Exception:
                _logger.exception("Could not capture a session turn end")

    def dispatch(hooks: SessionHooks) -> None:
        conversation = (
            captured.get(id(hooks))
            if captured is not None
            else hooks.capture_turn_end(
                session_id,
                owner_id,
                store,
                before_position=before_position,
                last_item_id=last_item_id,
            )
        )
        if conversation is not None:
            hooks.stored_turn_end(conversation, owner_id, status, store)

    _submit(dispatch)


def flush_session_hooks(timeout: float = 5.0) -> bool:
    """Wait until every queued event has been handled; whether that happened in time."""
    with _queue.all_tasks_done:
        return _queue.all_tasks_done.wait_for(lambda: not _queue.unfinished_tasks, timeout)


def _submit(call: Callable[[SessionHooks], None]) -> None:
    global _drops, _last_drop_log, _worker
    try:
        context = contextvars.copy_context()
        # SQLAlchemy sessions are not thread-safe; the worker must open its own.
        context.run(db_utils._shared_read_sessions.set, None)
        with _lock:
            if not _hooks:
                return
            _queue.put_nowait((context, call))
            if _worker is None:
                stop = threading.Event()
                thread = threading.Thread(
                    target=_drain, args=(stop,), name="session-hooks", daemon=True
                )
                _worker = (thread, stop)
                try:
                    thread.start()
                except RuntimeError:
                    _worker = None
                    while True:
                        try:
                            _queue.get_nowait()
                        except queue.Empty:
                            break
                        _queue.task_done()
                    _logger.exception("Could not start the session hook worker; events dropped")
    except queue.Full:
        with _lock:
            _drops += 1
            now = time.monotonic()
            if now - _last_drop_log < DROP_LOG_INTERVAL_SECONDS:
                return
            dropped, _drops, _last_drop_log = _drops, 0, now
        _logger.warning("Dropped %d session hook events: the hook queue is full", dropped)


def _drain(stop: threading.Event) -> None:
    global _worker
    while not stop.is_set():
        with _lock:
            try:
                context, call = _queue.get_nowait()
            except queue.Empty:
                if _worker is not None and _worker[1] is stop:
                    _worker = None
                return
        try:
            for hooks in tuple(_hooks):
                started = time.monotonic()
                try:
                    context.run(call, hooks)
                except Exception:
                    _logger.exception("A session hook failed")
                elapsed = time.monotonic() - started
                if elapsed > SLOW_HOOK_SECONDS:
                    _logger.warning("A session hook took %.1fs", elapsed)
        finally:
            with _lock:
                idle = _queue.empty()
                if idle and _worker is not None and _worker[1] is stop:
                    _worker = None
                _queue.task_done()
        if idle:
            return
