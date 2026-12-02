"""Hand a session's cost deltas and turn ends to registered feature hooks, off the request path.

A feature that reacts to these events registers :class:`SessionHooks`. Until one
does, the ``notify_*`` call sites return at once and nothing else runs. Once one
does, turn ends first capture a bounded transcript snapshot off the event loop,
then each event goes onto a bounded queue that one worker thread drains, so a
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

from omnigent.db.utils import thread_handoff_context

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

    def cost_delta(
        self, conversation: Conversation, owner_id: str | None, delta_usd: float
    ) -> None:
        """A priced turn added *delta_usd* to the session's cost; *owner_id* pays for it."""
        ...

    def turn_end(self, conversation: Conversation, owner_id: str | None, status: str) -> None:
        """A turn ended, as ``completed``, ``failed``, ``cancelled`` or ``incomplete``."""
        ...

    def capture_turn_end(
        self, session_id: str, owner_id: str | None, store: ConversationStore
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
    """Register *hooks*, starting the worker; returns a function that unregisters them.

    Unregistering the last hooks stops the worker; events still queued are dropped.
    """
    global _worker
    with _lock:
        _hooks.append(hooks)
        if _worker is None:
            stop = threading.Event()
            thread = threading.Thread(
                target=_drain, args=(stop,), name="session-hooks", daemon=True
            )
            _worker = (thread, stop)
            thread.start()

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
            while not _queue.empty():
                _queue.get_nowait()
                _queue.task_done()

    return unregister


def notify_cost_delta(conversation: Conversation, owner_id: str | None, delta_usd: float) -> None:
    """Queue a session's cost delta for the hooks; a no-op when none are registered."""
    if _hooks:
        _submit(lambda hooks: hooks.cost_delta(conversation, owner_id, delta_usd))


def notify_turn_end(conversation: Conversation, owner_id: str | None, status: str) -> None:
    """Queue a session's turn end for the hooks; a no-op when none are registered."""
    if _hooks:
        _submit(lambda hooks: hooks.turn_end(conversation, owner_id, status))


async def notify_stored_turn_end(
    session_id: str, status: str, store: ConversationStore, *, owner_id: str | None = None
) -> None:
    """Capture the transcript boundary before queueing callbacks; skip closed gates."""
    for registered in tuple(_hooks):
        try:
            conversation = await asyncio.wait_for(
                asyncio.to_thread(
                    thread_handoff_context().run,
                    registered.capture_turn_end,
                    session_id,
                    owner_id,
                    store,
                ),
                timeout=1.0,
            )
        except Exception:
            _logger.exception("Unable to capture turn-end boundary for session %s", session_id)
            continue
        if conversation is not None:

            def dispatch(hooks: SessionHooks, target=registered, snapshot=conversation) -> None:
                if hooks is target:
                    hooks.stored_turn_end(snapshot, owner_id, status, store)

            _submit(dispatch)


def flush_session_hooks(timeout: float = 5.0) -> bool:
    """Wait until every queued event has been handled; whether that happened in time."""
    with _queue.all_tasks_done:
        return _queue.all_tasks_done.wait_for(lambda: not _queue.unfinished_tasks, timeout)


def _submit(call: Callable[[SessionHooks], None]) -> None:
    global _drops, _last_drop_log
    try:
        _queue.put_nowait((thread_handoff_context(), call))
    except queue.Full:
        with _lock:
            _drops += 1
            now = time.monotonic()
            if now - _last_drop_log < DROP_LOG_INTERVAL_SECONDS:
                return
            dropped, _drops, _last_drop_log = _drops, 0, now
        _logger.warning("Dropped %d session hook events: the hook queue is full", dropped)


def _drain(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            context, call = _queue.get(timeout=0.2)
        except queue.Empty:
            continue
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
            _queue.task_done()
