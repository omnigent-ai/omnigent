"""Record project usage events without ever failing the request that caused them.

Recording is on by default and turned off with ``OMNIGENT_USAGE_EVENTS=off``.
Events older than :data:`RETENTION_DAYS` are pruned at most once a day, by the
first recording after that day passes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from collections.abc import Callable
from typing import Any

from starlette.requests import HTTPConnection

from omnigent.db.utils import now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.telemetry.surface import resolve_client_surface

logger = logging.getLogger(__name__)

RETENTION_DAYS = 180
USAGE_EVENTS_ENV = "OMNIGENT_USAGE_EVENTS"
_PRUNE_EVERY_SECONDS = 86_400
_prune_lock = threading.Lock()
_last_prune: WorkspaceScopedCache[int, int] = WorkspaceScopedCache()


#: One priced turn's cost, so spend can be split by when it happened.
COST_EVENT = "cost.recorded"
_turn_cost_store: Any = None


def set_turn_cost_store(store: Any) -> None:
    """Where :func:`record_turn_cost` writes; the server sets it at startup."""
    global _turn_cost_store
    _turn_cost_store = store


def record_turn_cost(
    conversation_store: Any, session_id: str, root_id: str, project_id: str | None, micros: int
) -> Any:
    """Queue one turn's cost on the background writer; it never blocks or fails the turn.

    :returns: The queued write's future, or ``None`` when nothing was queued.
    """
    store = _turn_cost_store
    if store is None or micros <= 0 or not usage_events_enabled():
        return None
    created_at = now_epoch()

    def write() -> None:
        project = project_id
        if project is None and root_id != session_id:
            root = conversation_store.get_conversation(root_id)
            project = getattr(root, "project_id", None)
        if project is None:
            return
        store.record(
            COST_EVENT,
            project_id=project,
            session_id=session_id,
            props={"micros": micros},
            created_at=created_at,
        )

    try:
        from omnigent.server import session_live_state

        return session_live_state.submit("usage_event_turn_cost", write)
    except Exception:
        logger.warning("Couldn't queue the turn's cost event", exc_info=True)
        return None


def usage_events_enabled() -> bool:
    return os.environ.get(USAGE_EVENTS_ENV, "").strip().lower() not in ("0", "off", "false", "no")


def usage_event_store(app: Any) -> Any:
    """The app's usage-event store, or ``None`` when recording is off or unavailable."""
    if not usage_events_enabled():
        return None
    return getattr(getattr(app, "state", None), "usage_events", None)


def record_usage_event_sync(app: Any, name: str, **fields: Any) -> None:
    """Record one event; any failure is logged and swallowed."""
    store = usage_event_store(app)
    if store is None:
        return
    try:
        store.record(name, **fields)
        _maybe_prune(store)
    except Exception:
        logger.warning("Couldn't record usage event %s", name, exc_info=True)


async def record_usage_event(app: Any, name: str, **fields: Any) -> None:
    """Record one event off the event loop; never raises."""
    if usage_event_store(app) is None:
        return
    await asyncio.to_thread(record_usage_event_sync, app, name, **fields)


def _maybe_prune(store: Any) -> None:
    now = now_epoch()
    with _prune_lock:
        if now - _last_prune.get(id(store), 0) < _PRUNE_EVERY_SECONDS:
            return
        _last_prune[id(store)] = now
    store.prune(now - RETENTION_DAYS * 86_400)


#: Usage events that count a person active in a project; its ticket events are read directly.
PROJECT_ACTIVITY_EVENTS = ("message.sent", "terminal.input", "prompt.answered")
#: What a person did by hand anywhere on the server, for the admin's daily active people.
ACTIVITY_EVENTS = (*PROJECT_ACTIVITY_EVENTS, "ticket.acted")
#: Request surfaces that are a person in the app: the web board and the desktop and mobile apps.
APP_SURFACES = frozenset({"web", "desktop", "ios", "android", "mobile"})
_DAY_SECONDS = 86_400
_HOUR_SECONDS = 3_600
# Replies a terminal sends by itself: device attributes, status and cursor reports, focus
# changes and OSC colour answers. Keystrokes, pastes and mouse clicks are what remain.
_TERMINAL_REPLY = re.compile(rb"\x1b(?:\[[?>]?[\d;]*[cnRIO]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


class OncePerPeriod:
    """Remembers the keys already recorded in the current UTC period, so each is written once.

    Kept per server copy in memory: a restart or another replica may write one more.
    """

    def __init__(self, seconds: int) -> None:
        self._seconds = seconds
        self._period = -1
        self._keys: set[tuple[Any, ...]] = set()
        self._lock = threading.Lock()

    def first(self, key: tuple[Any, ...], now: int) -> bool:
        """Whether *key* is new this period; it counts as recorded from now on."""
        period = now // self._seconds
        with self._lock:
            if period != self._period:
                self._period = period
                self._keys.clear()
            if key in self._keys:
                return False
            self._keys.add(key)
            return True

    def forget(self, key: tuple[Any, ...]) -> None:
        """Let *key* record again, after its write failed."""
        with self._lock:
            self._keys.discard(key)


class RecordedRecently:
    """What this app's once-per-period events already recorded; the server sets one up."""

    def __init__(self) -> None:
        self.person_seen = OncePerPeriod(_DAY_SECONDS)
        self.ticket_acted = OncePerPeriod(_DAY_SECONDS)
        self.slack_sender = OncePerPeriod(_DAY_SECONDS)
        self.terminal_input = OncePerPeriod(_HOUR_SECONDS)


def _record_once(
    app: Any,
    pick: Callable[[RecordedRecently], OncePerPeriod],
    key: tuple[Any, ...],
    name: str,
    resolve: Callable[[], dict[str, Any] | None] | None = None,
    **fields: Any,
) -> None:
    """Queue *name* on the background writer unless *key* was recorded this period.

    *resolve*, run on the writer, adds fields that need a read (or returns ``None`` to skip).
    Never raises and never blocks the caller.
    """
    store = usage_event_store(app)
    recorded = getattr(getattr(app, "state", None), "usage_events_recorded", None)
    if store is None or recorded is None:
        return
    once = pick(recorded)
    from omnigent.db.db_models import current_workspace_id

    now = now_epoch()
    scoped = (current_workspace_id(), *key)
    if not once.first(scoped, now):
        return

    def write() -> None:
        extra = resolve() if resolve is not None else {}
        if extra is None:
            return
        store.record(name, created_at=now, **fields, **extra)

    try:
        from omnigent.server import session_live_state

        session_live_state.submit(
            f"usage_event_{name}", write, on_failure=lambda: once.forget(scoped)
        )
    except Exception:
        once.forget(scoped)
        logger.warning("Couldn't queue usage event %s", name, exc_info=True)


def is_person_connection(connection: HTTPConnection) -> bool:
    """Whether a person made this request, not an agent, runner, host or harness."""
    from omnigent.server.agent_session_scope import is_agent_connection

    if is_agent_connection(connection):
        return False
    return resolve_client_surface(connection.headers) not in ("runner", "host", "harness")


def note_person_seen(app: Any, connection: HTTPConnection, user_id: str | None) -> None:
    """Record once per UTC day that a signed-in person used the web, desktop or mobile app."""
    if user_id is None or not is_person_connection(connection):
        return
    surface = resolve_client_surface(connection.headers)
    if surface not in APP_SURFACES:
        return
    _record_once(
        app,
        lambda recorded: recorded.person_seen,
        (user_id,),
        "person.seen",
        user_id=user_id,
        surface=surface,
    )


def note_ticket_acted(
    app: Any, connection: HTTPConnection, user_id: str | None, project_id: str
) -> None:
    """Record once per UTC day that a person filed, edited or commented on a project's ticket."""
    if user_id is None:
        return
    _record_once(
        app,
        lambda recorded: recorded.ticket_acted,
        (user_id, project_id),
        "ticket.acted",
        project_id=project_id,
        user_id=user_id,
        surface=_surface(connection),
    )


def note_slack_sender(app: Any, project_id: str, slack_user: str, session_id: str) -> None:
    """Record once per UTC day per project that a Slack user's message reached a session.

    Slack senders aren't matched to members, so the Slack user ID is kept as the subject and
    counted on its own, never as a person.
    """
    _record_once(
        app,
        lambda recorded: recorded.slack_sender,
        (project_id, slack_user),
        "slack.message",
        project_id=project_id,
        session_id=session_id,
        subject_id=slack_user,
        surface="slack",
    )


def is_typed_terminal_input(data: bytes) -> bool:
    """Whether a terminal input frame holds something a person typed, not an automatic reply."""
    return bool(data) and bool(_TERMINAL_REPLY.sub(b"", data))


def note_terminal_input(
    app: Any,
    connection: HTTPConnection,
    user_id: str | None,
    session_id: str,
    conversation_store: Any,
) -> None:
    """Record at most once per person per session per UTC hour that they typed in its terminal."""
    if user_id is None:
        return

    def project() -> dict[str, Any]:
        conversation = conversation_store.get_conversation(session_id)
        return {"project_id": getattr(conversation, "project_id", None) or None}

    _record_once(
        app,
        lambda recorded: recorded.terminal_input,
        (user_id, session_id),
        "terminal.input",
        resolve=project,
        user_id=user_id,
        session_id=session_id,
        surface=_surface(connection),
    )


def _surface(connection: HTTPConnection) -> str | None:
    surface = resolve_client_surface(connection.headers)
    return None if surface == "unknown" else surface
