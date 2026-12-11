"""Omnigent event triggers: automations that run on session and project/Factory events.

The server calls :func:`notify` where a session event happens and hooks
``FactoryRuntime.on_ticket_events`` for project/Factory ticket activity. A
background worker matches each event to active ``omnigent`` tasks and records
pending runs, which the host owner's scheduler claims like Run now requests.
Recorded runs survive a replica restart; queued notifications are best effort.
Behavior, guards and limits are described under "Event triggers" in ``README.md``.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import debug_event
from omnigent.entities import Conversation, ScheduledTask
from omnigent.runtime import pending_elicitations
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.scheduled.schedule import event_trigger_key, occurrence_host_id
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime, TicketActivityChange
    from omnigent.factory.ticket_store import Ticket

_logger = logging.getLogger(__name__)

SESSION_TRIGGER_PROVIDER = "omnigent"

SessionEventType = Literal[
    "session.created",
    "session.renamed",
    "session.archived",
    "session.unarchived",
    "session.deleted",
    "turn.completed",
    "turn.failed",
    "input.requested",
    "input.resolved",
    "comment.created",
]
TicketEventType = Literal[
    "ticket.created",
    "ticket.updated",
    "ticket.ask",
    "ticket.comment",
]
OmnigentEventType = Literal[
    "session.created",
    "session.renamed",
    "session.archived",
    "session.unarchived",
    "session.deleted",
    "turn.completed",
    "turn.failed",
    "input.requested",
    "input.resolved",
    "comment.created",
    "ticket.created",
    "ticket.updated",
    "ticket.ask",
    "ticket.comment",
]
SESSION_EVENT_TYPES: tuple[str, ...] = get_args(SessionEventType)
TICKET_EVENT_TYPES: tuple[str, ...] = get_args(TicketEventType)
OMNIGENT_EVENT_TYPES: tuple[str, ...] = get_args(OmnigentEventType)

# Safety-critical events that a per-session mute can never suppress: prompts
# waiting on a person and failures always wake the subscriber.
UNMUTABLE_EVENTS: frozenset[str] = frozenset(
    {
        "input.requested",
        "turn.failed",
        "ticket.ask",
    }
)

_TICKET_KIND_TO_EVENT: dict[str, TicketEventType] = {
    "created": "ticket.created",
    "updated": "ticket.updated",
    "ask": "ticket.ask",
    "comment": "ticket.comment",
}

_LAST_TASK_ERROR_MESSAGE_LABEL_KEY = "omnigent.last_task_error_message"

# Limits new event runs per task over a rolling minute; coalesced events may exceed this.
MAX_EVENT_RUNS_PER_MINUTE = 10
# Tasks read per query while listing a workspace's omnigent-triggered tasks.
_TASK_PAGE_SIZE = 500
# Longer occurrence IDs are hashed so the occurrence key fits its column.
_MAX_OCCURRENCE_CHARS = 128
# Longer IDs passed to a run are replaced by their hash, keeping its event document small.
_MAX_ID_CHARS = 256
# Events waiting for the worker; past this, new events are dropped and logged.
_MAX_QUEUED_EVENTS = 1_000
# How long a replica reuses its list of a workspace's event-triggered tasks.
# A task created on another replica starts receiving events within this time.
_TASK_LIST_TTL_SECONDS = 15.0
# Bounds the in-process mirror tracker for ancestor-mirrored elicitations.
_MAX_MIRRORED_ELICITATIONS = 2_048
# Bounds on enriched fire-time display fields appended to the continuation prompt.
_MAX_TITLE_CHARS = 160
_MAX_SUMMARY_CHARS = 200
# Bounds on condition lists and label filters inside trigger_config.
_MAX_FILTER_IDS = 64
_MAX_SESSION_FILTER_IDS = 128
_MAX_MUTED_SESSION_IDS = 256
_MAX_LABEL_FILTERS = 16
_MAX_LABEL_VALUE_CHARS = 128


def _clean_id_list(
    values: list[str] | None, *, field_name: str, max_items: int
) -> list[str] | None:
    if values is None:
        return None
    if len(values) > max_items:
        raise ValueError(f"{field_name} may contain at most {max_items} entries")
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item or len(item) > 64:
            raise ValueError(f"{field_name} entries must be non-empty strings of at most 64 chars")
        cleaned.append(item)
    return sorted(set(cleaned))


class SessionTriggerConfig(BaseModel):
    """The ``trigger_config`` of an ``omnigent`` event-triggered task.

    :param provider: Always ``"omnigent"``.
    :param events: The event types that fire the task, e.g. ``["turn.completed"]``.
    :param agent_id: Fire only for sessions of this agent.
    :param agent_ids: Fire only for sessions of any of these agents.
    :param project_id: Fire only for sessions or tickets in this project.
    :param project_ids: Fire only for sessions or tickets in any of these projects.
    :param session_ids: Fire only for these session IDs (session events).
    :param created_by_session_id: Fire only for sessions created by or descended
        from this session.
    :param labels: Fire only when every ``key: value`` matches the session's or
        ticket's labels.
    :param title_contains: Fire only for sessions or tickets whose title contains
        this text, ignoring case.
    :param muted_session_ids: Suppress routine session events for these sessions.
        Safety events (:data:`UNMUTABLE_EVENTS`: ``input.requested``,
        ``turn.failed``) are never muted.
    :param include_own_sessions: Also fire for sessions this task created or
        continues, and their sub-agents. Off by default, so a task's own turns
        cannot trigger it again.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["omnigent"]
    events: list[OmnigentEventType] = Field(min_length=1)
    agent_id: str | None = Field(default=None, min_length=1, max_length=64)
    agent_ids: list[str] | None = Field(default=None)
    project_id: str | None = Field(default=None, min_length=1, max_length=64)
    project_ids: list[str] | None = Field(default=None)
    session_ids: list[str] | None = Field(default=None)
    created_by_session_id: str | None = Field(default=None, min_length=1, max_length=64)
    labels: dict[str, str] | None = Field(default=None)
    title_contains: str | None = Field(default=None, min_length=1, max_length=256)
    muted_session_ids: list[str] | None = Field(default=None)
    include_own_sessions: bool = False

    @field_validator("events")
    @classmethod
    def _dedupe_events(cls, events: list[OmnigentEventType]) -> list[OmnigentEventType]:
        return sorted(set(events))

    @field_validator("agent_ids")
    @classmethod
    def _validate_agent_ids(cls, value: list[str] | None) -> list[str] | None:
        return _clean_id_list(value, field_name="agent_ids", max_items=_MAX_FILTER_IDS)

    @field_validator("project_ids")
    @classmethod
    def _validate_project_ids(cls, value: list[str] | None) -> list[str] | None:
        return _clean_id_list(value, field_name="project_ids", max_items=_MAX_FILTER_IDS)

    @field_validator("session_ids")
    @classmethod
    def _validate_session_ids(cls, value: list[str] | None) -> list[str] | None:
        return _clean_id_list(value, field_name="session_ids", max_items=_MAX_SESSION_FILTER_IDS)

    @field_validator("muted_session_ids")
    @classmethod
    def _validate_muted_session_ids(cls, value: list[str] | None) -> list[str] | None:
        return _clean_id_list(
            value, field_name="muted_session_ids", max_items=_MAX_MUTED_SESSION_IDS
        )

    @field_validator("labels")
    @classmethod
    def _validate_labels(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        if len(value) > _MAX_LABEL_FILTERS:
            raise ValueError(f"labels may contain at most {_MAX_LABEL_FILTERS} entries")
        cleaned: dict[str, str] = {}
        for key, item in value.items():
            if not key or len(key) > _MAX_LABEL_VALUE_CHARS:
                raise ValueError(
                    f"label keys must be non-empty and at most {_MAX_LABEL_VALUE_CHARS} chars"
                )
            if len(item) > _MAX_LABEL_VALUE_CHARS:
                raise ValueError(
                    f"label values must be at most {_MAX_LABEL_VALUE_CHARS} characters"
                )
            cleaned[key] = item
        return cleaned

    def _effective_agent_ids(self) -> frozenset[str] | None:
        if self.agent_id is None and self.agent_ids is None:
            return None
        ids = set(self.agent_ids or ())
        if self.agent_id is not None:
            ids.add(self.agent_id)
        return frozenset(ids)

    def _effective_project_ids(self) -> frozenset[str] | None:
        if self.project_id is None and self.project_ids is None:
            return None
        ids = set(self.project_ids or ())
        if self.project_id is not None:
            ids.add(self.project_id)
        return frozenset(ids)

    def matches(self, event_type: str, conversation: Conversation) -> bool:
        """Whether a session event and its conversation pass this trigger's filters."""
        if event_type not in self.events:
            return False
        if (
            self.muted_session_ids
            and conversation.id in self.muted_session_ids
            and event_type not in UNMUTABLE_EVENTS
        ):
            return False
        agent_ids = self._effective_agent_ids()
        if agent_ids is not None and conversation.agent_id not in agent_ids:
            return False
        project_ids = self._effective_project_ids()
        if project_ids is not None and conversation.project_id not in project_ids:
            return False
        if self.session_ids is not None and conversation.id not in self.session_ids:
            return False
        if self.created_by_session_id is not None:
            creator = conversation.labels.get(CREATED_BY_SESSION_LABEL_KEY)
            if self.created_by_session_id not in (
                conversation.parent_conversation_id,
                conversation.root_conversation_id,
                creator,
            ):
                return False
        if self.labels:
            for key, expected in self.labels.items():
                if conversation.labels.get(key) != expected:
                    return False
        if self.title_contains is not None:
            title = (conversation.title or "").casefold()
            if self.title_contains.casefold() not in title:
                return False
        return True

    def matches_ticket(self, event_type: str, ticket: Ticket) -> bool:
        """Whether a project/Factory ticket event passes this trigger's filters."""
        if event_type not in self.events:
            return False
        project_ids = self._effective_project_ids()
        if project_ids is not None and ticket.project_id not in project_ids:
            return False
        if self.labels:
            ticket_labels = {
                str(label.get("key", "")): str(label.get("value", ""))
                for label in ticket.labels
                if isinstance(label, dict) and label.get("key")
            }
            for key, expected in self.labels.items():
                if ticket_labels.get(key) != expected:
                    return False
        if self.title_contains is not None:
            title = (ticket.title or "").casefold()
            if self.title_contains.casefold() not in title:
                return False
        return True


def parse_session_trigger(trigger_config: dict[str, Any] | None) -> SessionTriggerConfig | None:
    """The task's omnigent trigger, or ``None`` for another provider or an unreadable one."""
    if trigger_config is None or trigger_config.get("provider") != SESSION_TRIGGER_PROVIDER:
        return None
    try:
        return SessionTriggerConfig.model_validate(trigger_config)
    except ValidationError:
        _logger.warning("Ignoring a session trigger that no longer validates", exc_info=True)
        return None


_SUBSCRIPTION_MUTABLE_FIELDS = frozenset(
    {
        "events",
        "agent_ids",
        "project_ids",
        "session_ids",
        "created_by_session_id",
        "labels",
        "title_contains",
        "muted_session_ids",
        "mute_session_ids",
        "unmute_session_ids",
    }
)


def apply_trigger_subscription_update(
    current: SessionTriggerConfig, patch: Mapping[str, Any]
) -> SessionTriggerConfig:
    """Merge a scoped subscription/mute update into *current* and re-validate.

    Never changes ``provider`` or ``include_own_sessions``. When ``mute_session_ids``
    or ``unmute_session_ids`` are supplied they mutate ``muted_session_ids``
    incrementally; safety events (:data:`UNMUTABLE_EVENTS`) remain unmutable at
    match time regardless of what is muted.
    """
    unknown = set(patch) - _SUBSCRIPTION_MUTABLE_FIELDS
    if unknown:
        raise ValueError(f"unsupported subscription fields: {', '.join(sorted(unknown))}")
    if "muted_session_ids" in patch and (
        "mute_session_ids" in patch or "unmute_session_ids" in patch
    ):
        raise ValueError(
            "pass either muted_session_ids or mute_session_ids/unmute_session_ids, not both"
        )

    merged: dict[str, Any] = current.model_dump(exclude_none=True)
    for field in (
        "events",
        "agent_ids",
        "project_ids",
        "session_ids",
        "created_by_session_id",
        "labels",
        "title_contains",
    ):
        if field not in patch:
            continue
        value = patch[field]
        if value is None:
            merged.pop(field, None)
        else:
            merged[field] = value
        # Clearing/updating the multi-value list also clears its legacy scalar form.
        if field == "agent_ids":
            merged.pop("agent_id", None)
        elif field == "project_ids":
            merged.pop("project_id", None)

    if "muted_session_ids" in patch:
        value = patch["muted_session_ids"]
        if value is None or value == []:
            merged.pop("muted_session_ids", None)
        else:
            merged["muted_session_ids"] = value
    elif "mute_session_ids" in patch or "unmute_session_ids" in patch:
        muted = set(current.muted_session_ids or ())
        to_mute = patch.get("mute_session_ids") or []
        to_unmute = patch.get("unmute_session_ids") or []
        if not isinstance(to_mute, list) or not isinstance(to_unmute, list):
            raise ValueError(
                "mute_session_ids and unmute_session_ids must be lists of session IDs"
            )
        for sid in to_mute:
            if not isinstance(sid, str) or not sid or len(sid) > 64:
                raise ValueError(
                    "mute_session_ids entries must be non-empty strings of at most 64 chars"
                )
            muted.add(sid)
        for sid in to_unmute:
            if not isinstance(sid, str) or not sid:
                raise ValueError("unmute_session_ids entries must be non-empty strings")
            muted.discard(sid)
        if muted:
            merged["muted_session_ids"] = sorted(muted)
        else:
            merged.pop("muted_session_ids", None)

    return SessionTriggerConfig.model_validate(merged)


@dataclass(frozen=True)
class SessionEvent:
    """One session event, before it is matched to tasks."""

    type: str
    session_id: str
    occurrence: str
    occurred_at: int
    ids: tuple[tuple[str, str], ...] = ()

    @property
    def trigger_key(self) -> str:
        occurrence = self.occurrence
        if len(occurrence) > _MAX_OCCURRENCE_CHARS:
            # Harness-assigned IDs have no length bound; the key column does.
            occurrence = hashlib.sha256(occurrence.encode()).hexdigest()
        return event_trigger_key(
            SESSION_TRIGGER_PROVIDER, f"{self.session_id}:{self.type}:{occurrence}"
        )

    def document(self, conversation: Conversation) -> dict[str, Any]:
        """The run's stored description of this event: IDs and scalar metadata only."""
        doc: dict[str, Any] = {
            "provider": SESSION_TRIGGER_PROVIDER,
            "type": self.type,
            "session_id": self.session_id,
            "occurred_at": self.occurred_at,
            **dict(self.ids),
        }
        for key, value in (
            ("agent_id", conversation.agent_id),
            ("project_id", conversation.project_id),
            ("parent_session_id", conversation.parent_conversation_id),
        ):
            if value is not None:
                doc[key] = value
        return doc


@dataclass
class _Wiring:
    scheduled_task_store: ScheduledTaskStore
    conversation_store: ConversationStore
    permission_store: PermissionStore | None
    factory_runtime: FactoryRuntime | None = None
    is_enabled: Callable[[], bool] | None = None
    unsubscribe_tickets: Callable[[], None] | None = None


_wiring: _Wiring | None = None
_executor: ThreadPoolExecutor | None = None
# (loaded_at, tasks) per workspace; the workspace scope keys it.
_task_lists: WorkspaceScopedCache[str, tuple[float, list[ScheduledTask]]] = WorkspaceScopedCache()
_TASK_LIST_KEY = "session_triggered_tasks"
# Tracks (ancestor_session_id, elicitation_id) pairs that were mirrored from a child
# so their resolved events are not emitted a second time on the ancestor.
_mirrored_lock = threading.Lock()
_mirrored_elicitations: dict[tuple[str, str], float] = {}


def configure(
    scheduled_task_store: ScheduledTaskStore | None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    *,
    factory_runtime: FactoryRuntime | None = None,
    is_enabled: Callable[[], bool] | None = None,
) -> None:
    """Turn omnigent event triggers on with the server's stores, or off with ``None``.

    Only the database scheduler claims the pending runs this records, so the
    server configures it only when that scheduler runs. Passing *is_enabled*
    lets deployments turn event triggers on and off live without restarting.
    """
    global _wiring
    previous = _wiring
    if previous is not None and previous.unsubscribe_tickets is not None:
        previous.unsubscribe_tickets()
    _task_lists.clear()
    with _mirrored_lock:
        _mirrored_elicitations.clear()
    if scheduled_task_store is None or conversation_store is None:
        _wiring = None
        return

    def _on_ticket_event(change: TicketActivityChange) -> None:
        notify_ticket_change(change)

    unsubscribe = (
        factory_runtime.on_ticket_events(_on_ticket_event) if factory_runtime is not None else None
    )
    _wiring = _Wiring(
        scheduled_task_store=scheduled_task_store,
        conversation_store=conversation_store,
        permission_store=permission_store,
        factory_runtime=factory_runtime,
        is_enabled=is_enabled,
        unsubscribe_tickets=unsubscribe,
    )


def enabled() -> bool:
    """Whether this server currently records omnigent event-triggered runs."""
    wiring = _wiring
    if wiring is None:
        return False
    return wiring.is_enabled is None or wiring.is_enabled()


def invalidate_tasks() -> None:
    """Forget the cached task lists after this replica created or changed a task."""
    _task_lists.clear()


def notify(
    event_type: SessionEventType,
    session_id: str,
    *,
    occurrence: str | None = None,
    conversation: Conversation | None = None,
    readers: frozenset[str] | None = None,
    **ids: str | None,
) -> Future[None] | None:
    """Queue one session event for matching; cheap and safe on any hot path.

    :param event_type: What happened.
    :param session_id: The session it happened on.
    :param occurrence: Distinguishes this event from others of its type on the
        session, e.g. a response ID. ``None`` makes the event unique, so it never
        deduplicates.
    :param conversation: The session as the caller already has it. Required for
        ``session.deleted``, since the row is gone by the time the worker runs.
    :param readers: The result of :func:`readers_of`, captured before a deletion
        removed the session's grants. ``None`` checks each task owner's grant.
    :param ids: Extra IDs for the run, e.g. ``response_id="resp_1"``. ``None``
        values are dropped.
    :returns: The queued work, for tests, or ``None`` when triggers are off or
        the queue is full.
    """
    if not enabled():
        return None
    now = time.time()
    event = SessionEvent(
        type=event_type,
        session_id=session_id,
        occurrence=occurrence or uuid.uuid4().hex,
        occurred_at=int(now),
        ids=tuple(
            (key, _bounded_id(value)) for key, value in sorted(ids.items()) if value is not None
        ),
    )
    return _submit(_record, event, conversation, readers)


def notify_ticket_change(change: TicketActivityChange) -> Future[None] | None:
    """Queue one Factory/project ticket activity hint for matching."""
    if not enabled():
        return None
    return _submit(_record_ticket, change)


def observe_elicitation(conversation_id: str, event: dict[str, Any]) -> None:
    """Report an approval or question request/resolution published on *conversation_id*.

    A child's request is mirrored onto its ancestors' streams with the child as
    ``params.target_session_id``; only the session that asked reports it and its
    subsequent resolution.
    """
    event_type = event.get("type")
    elicitation_id = event.get("elicitation_id")
    if not isinstance(elicitation_id, str) or not elicitation_id:
        return
    if event_type == "response.elicitation_request":
        params = event.get("params")
        target = params.get("target_session_id") if isinstance(params, dict) else None
        if target not in (None, conversation_id):
            with _mirrored_lock:
                if len(_mirrored_elicitations) >= _MAX_MIRRORED_ELICITATIONS:
                    # Drop oldest half so the mirror set stays bounded.
                    oldest = sorted(_mirrored_elicitations.items(), key=lambda item: item[1])
                    for key, _ in oldest[: _MAX_MIRRORED_ELICITATIONS // 2]:
                        _mirrored_elicitations.pop(key, None)
                _mirrored_elicitations[(conversation_id, elicitation_id)] = time.monotonic()
            return
        notify(
            "input.requested",
            conversation_id,
            occurrence=elicitation_id,
            elicitation_id=elicitation_id,
        )
        return
    if event_type == "response.elicitation_resolved":
        with _mirrored_lock:
            was_mirror = _mirrored_elicitations.pop((conversation_id, elicitation_id), None)
        if was_mirror is not None:
            return
        action = event.get("action")
        reason = event.get("reason")
        notify(
            "input.resolved",
            conversation_id,
            occurrence=elicitation_id,
            elicitation_id=elicitation_id,
            action=action if isinstance(action, str) else None,
            reason=reason if isinstance(reason, str) else None,
        )


def readers_of(conversation: Conversation, event_type: SessionEventType) -> frozenset[str] | None:
    """Owners of tasks listening for *event_type* who hold a grant on the session.

    Blocking. A route calls it before a deletion removes the session's grants and
    passes the result to :func:`notify`. Returns ``None`` without reading when
    triggers are off or the server has no permissions.
    """
    wiring = _wiring
    if not enabled() or wiring is None or wiring.permission_store is None:
        return None
    owners = {
        _effective_owner(task)
        for task in _session_triggered_tasks(wiring)
        if (config := parse_session_trigger(task.trigger_config)) is not None
        and event_type in config.events
    }
    root_id = _access_root_id(conversation)
    return frozenset(owner for owner in owners if _holds_grant(wiring, owner, root_id))


def _effective_owner(task: ScheduledTask) -> str:
    """The principal a task acts as: a task without an owner is the local user's.

    That is the identity it fires as. Enabling accounts moves the local user's
    grants to the first admin, so such a task then hears of no session at all.
    """
    return task.user_id or RESERVED_USER_LOCAL


def _holds_grant(wiring: _Wiring, user_id: str, session_id: str) -> bool:
    """Whether *user_id* has its own grant on the session: one indexed row."""
    assert wiring.permission_store is not None
    return wiring.permission_store.get(user_id, session_id) is not None


def _bounded_id(value: str) -> str:
    """An ID as given, or its hash when it is too long to pass to a run."""
    if len(value) <= _MAX_ID_CHARS:
        return value
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()


_queued = 0
_queued_lock = threading.Lock()


def _submit(fn: Callable[..., None], *args: object) -> Future[None] | None:
    global _executor, _queued
    with _queued_lock:
        if _queued >= _MAX_QUEUED_EVENTS:
            _logger.warning("Dropped an omnigent trigger event: %d are already waiting", _queued)
            return None
        _queued += 1
        if _executor is None:
            # One worker keeps events of a session in the order they happened.
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-triggers")
        executor = _executor
    # The worker runs in the caller's workspace scope, as every store read filters on it.
    ctx = contextvars.copy_context()

    def run() -> None:
        global _queued
        try:
            fn(*args)
        except Exception:
            _logger.exception("Could not record omnigent-triggered runs")
        finally:
            with _queued_lock:
                _queued -= 1

    return executor.submit(ctx.run, run)


def _session_triggered_tasks(wiring: _Wiring) -> list[ScheduledTask]:
    cached = _task_lists.get(_TASK_LIST_KEY)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _TASK_LIST_TTL_SECONDS:
        return cached[1]
    tasks: list[ScheduledTask] = []
    after: str | None = None
    while True:
        page = wiring.scheduled_task_store.list_event_triggered_tasks(
            provider=SESSION_TRIGGER_PROVIDER, after=after, limit=_TASK_PAGE_SIZE
        )
        tasks.extend(page)
        if len(page) < _TASK_PAGE_SIZE:
            break
        after = page[-1].id
    _task_lists[_TASK_LIST_KEY] = (now, tasks)
    return tasks


def _access_root_id(conversation: Conversation) -> str:
    """The session whose grants cover *conversation*: itself, or its root for a sub-agent."""
    if conversation.parent_conversation_id is None:
        return conversation.id
    return conversation.root_conversation_id or conversation.parent_conversation_id


def _is_own_session(task: ScheduledTask, conversation: Conversation, root: Conversation) -> bool:
    """Whether the task created or continues the session, or the session's root."""
    return any(
        session.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) == task.id
        or session.id == task.session_id
        for session in (conversation, root)
    )


def _record(
    event: SessionEvent, conversation: Conversation | None, readers: frozenset[str] | None
) -> None:
    wiring = _wiring
    if not enabled() or wiring is None:
        return
    matched = [
        (task, config)
        for task in _session_triggered_tasks(wiring)
        if (config := parse_session_trigger(task.trigger_config)) is not None
        and event.type in config.events
    ]
    if not matched:
        return
    conv = conversation or wiring.conversation_store.get_conversation(event.session_id)
    if conv is None or conv.agent_id is None:
        # Not a session, or deleted before the worker read it.
        return
    root_id = _access_root_id(conv)
    root = conv
    if root_id != conv.id:
        root = wiring.conversation_store.get_conversation(root_id) or conv
    document = event.document(conv)
    now = int(time.time())
    for task, config in matched:
        try:
            _record_for_task(
                wiring, task, config, event, conv, root, root_id, readers, document, now
            )
        except Exception:
            # One task's failure (a store error, a bad row) must not cost later matches their run.
            _logger.exception(
                "Recording session event %s on %s for task %s failed",
                event.type,
                event.session_id,
                task.id,
            )


def _record_for_task(
    wiring: _Wiring,
    task: ScheduledTask,
    config: SessionTriggerConfig,
    event: SessionEvent,
    conv: Conversation,
    root: Conversation,
    root_id: str,
    readers: frozenset[str] | None,
    document: dict[str, Any],
    now: int,
) -> None:
    if not config.matches(event.type, conv):
        return
    if not config.include_own_sessions and _is_own_session(task, conv, root):
        return
    # Without a permission store there are no grants: every session is the owner's.
    if wiring.permission_store is not None:
        owner = _effective_owner(task)
        if readers is not None:
            if owner not in readers:
                return
        elif not _holds_grant(wiring, owner, root_id):
            return
    trigger_key = event.trigger_key
    outcome = wiring.scheduled_task_store.record_event_run(
        task,
        now=now,
        trigger_key=trigger_key,
        host_id=occurrence_host_id(task, trigger_key),
        event=document,
        coalesce=task.session_mode == "continue",
        max_runs_per_minute=MAX_EVENT_RUNS_PER_MINUTE,
    )
    log = _logger.warning if outcome == "rate_limited" else _logger.info
    log(
        "Session event %s on %s for task %s: %s",
        event.type,
        event.session_id,
        task.id,
        outcome,
        extra=debug_event(
            "scheduled_event_run_recorded",
            task_id=task.id,
            task_workspace_id=task.workspace_id,
            trigger_key=trigger_key,
            event_type=event.type,
            session_id=event.session_id,
            outcome=outcome,
        ),
    )


def _record_ticket(change: TicketActivityChange) -> None:
    """Match a Factory/project ticket activity write to active ``omnigent`` tasks."""
    wiring = _wiring
    if not enabled() or wiring is None or wiring.factory_runtime is None:
        return
    factory = wiring.factory_runtime
    candidates = [
        (task, config)
        for task in _session_triggered_tasks(wiring)
        if (config := parse_session_trigger(task.trigger_config)) is not None
        and any(ev in TICKET_EVENT_TYPES for ev in config.events)
    ]
    if not candidates:
        return
    events_page = factory.tickets.list_events(
        change.project_id,
        change.ticket_id,
        since_position=change.position - 1,
        before_position=change.position + 1,
        limit=1,
    )
    if not events_page.items:
        return
    ticket_event = events_page.items[0]
    event_type = _TICKET_KIND_TO_EVENT.get(ticket_event.kind)
    if event_type is None:
        return
    matched = [(task, config) for task, config in candidates if event_type in config.events]
    if not matched:
        return
    ticket = factory.tickets.get_ticket(change.project_id, change.ticket_id)
    project = factory.project(change.project_id)
    if ticket is None or project is None:
        return
    trigger_key = event_trigger_key(
        SESSION_TRIGGER_PROVIDER,
        f"ticket:{ticket.id}:{ticket_event.position}:{event_type}",
    )
    document: dict[str, Any] = {
        "provider": SESSION_TRIGGER_PROVIDER,
        "type": event_type,
        "project_id": ticket.project_id,
        "ticket_id": ticket.id,
        "ticket_number": ticket.number,
        "position": ticket_event.position,
        "stage_id": ticket.stage_id,
        "occurred_at": ticket_event.created_at,
    }
    if ticket_event.actor.session_id is not None:
        document["actor_session_id"] = _bounded_id(ticket_event.actor.session_id)
    payload = ticket_event.payload if isinstance(ticket_event.payload, dict) else {}
    if event_type == "ticket.updated" and isinstance(payload.get("changes"), dict):
        changed_fields = sorted(str(k) for k in payload["changes"])[:16]
        if changed_fields:
            document["changed_fields"] = changed_fields
    if event_type == "ticket.ask":
        reason = payload.get("reason")
        if isinstance(reason, str) and reason:
            document["ask_reason"] = reason[:64]
    now = int(time.time())
    for task, config in matched:
        try:
            if not config.matches_ticket(event_type, ticket):
                continue
            if (
                not config.include_own_sessions
                and task.session_id is not None
                and ticket_event.actor.session_id == task.session_id
            ):
                continue
            # Check project read access for the task's owner.
            if wiring.permission_store is not None:
                owner = task.user_id
                if factory.project_level(project, owner) is None:
                    continue
            outcome = wiring.scheduled_task_store.record_event_run(
                task,
                now=now,
                trigger_key=trigger_key,
                host_id=occurrence_host_id(task, trigger_key),
                event=document,
                coalesce=task.session_mode == "continue",
                max_runs_per_minute=MAX_EVENT_RUNS_PER_MINUTE,
            )
            log = _logger.warning if outcome == "rate_limited" else _logger.info
            log(
                "Ticket event %s on %s/%s for task %s: %s",
                event_type,
                ticket.project_id,
                ticket.id,
                task.id,
                outcome,
                extra=debug_event(
                    "scheduled_event_run_recorded",
                    task_id=task.id,
                    task_workspace_id=task.workspace_id,
                    trigger_key=trigger_key,
                    event_type=event_type,
                    project_id=ticket.project_id,
                    ticket_id=ticket.id,
                    outcome=outcome,
                ),
            )
        except Exception:
            _logger.exception(
                "Recording ticket event %s on %s/%s for task %s failed",
                event_type,
                change.project_id,
                change.ticket_id,
                task.id,
            )


def _clip(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _enrich_session_entry(
    entry: dict[str, Any],
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    owner_user_id: str | None,
    status_lookup: Callable[[str], str | None] | None,
    conv_cache: dict[str, Conversation | None],
) -> dict[str, Any]:
    session_id = entry.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return entry
    if session_id not in conv_cache:
        conv_cache[session_id] = conversation_store.get_conversation(session_id)
    conv = conv_cache[session_id]
    if conv is None:
        return entry
    if permission_store is not None:
        owner = owner_user_id or RESERVED_USER_LOCAL
        root_id = _access_root_id(conv)
        if permission_store.get(owner, root_id) is None:
            return entry
    enriched = dict(entry)
    if conv.title:
        enriched["title"] = _clip(conv.title, _MAX_TITLE_CHARS)
    live_status = status_lookup(session_id) if status_lookup is not None else None
    if live_status:
        enriched["status"] = live_status
    if conv.archived:
        enriched["archived"] = True
    pending_count = pending_elicitations.count_for(session_id)
    if pending_count > 0:
        enriched["pending_elicitations"] = pending_count
    if entry.get("type") == "turn.failed":
        err = conv.labels.get(_LAST_TASK_ERROR_MESSAGE_LABEL_KEY)
        if err:
            enriched["error"] = _clip(err, _MAX_SUMMARY_CHARS)
    if entry.get("type") == "input.requested":
        elicitation_id = entry.get("elicitation_id")
        if isinstance(elicitation_id, str):
            pending = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
            params = pending.get("params") if isinstance(pending, dict) else None
            msg = params.get("message") if isinstance(params, dict) else None
            if isinstance(msg, str) and msg.strip():
                enriched["prompt_summary"] = _clip(msg, _MAX_SUMMARY_CHARS)
    return enriched


def _enrich_ticket_entry(
    entry: dict[str, Any],
    *,
    owner_user_id: str | None,
    ticket_cache: dict[tuple[str, str], dict[str, Any] | None],
) -> dict[str, Any]:
    wiring = _wiring
    if wiring is None or wiring.factory_runtime is None:
        return entry
    project_id = entry.get("project_id")
    ticket_id = entry.get("ticket_id")
    if not isinstance(project_id, str) or not isinstance(ticket_id, str):
        return entry
    cache_key = (project_id, ticket_id)
    if cache_key not in ticket_cache:
        factory = wiring.factory_runtime
        project = factory.project(project_id)
        if project is None or (
            wiring.permission_store is not None
            and factory.project_level(project, owner_user_id) is None
        ):
            ticket_cache[cache_key] = None
        else:
            ticket = factory.tickets.get_ticket(project_id, ticket_id)
            if ticket is None:
                ticket_cache[cache_key] = None
            else:
                labels = {
                    str(lbl.get("key", "")): str(lbl.get("value", ""))
                    for lbl in ticket.labels
                    if isinstance(lbl, dict) and lbl.get("key")
                }
                built: dict[str, Any] = {
                    "ticket_title": _clip(ticket.title, _MAX_TITLE_CHARS),
                    "stage_id": ticket.stage_id,
                }
                if "assignee" in labels:
                    built["assignee"] = labels["assignee"]
                if "needs-human" in labels:
                    built["needs_human"] = True
                ticket_cache[cache_key] = built
    cached_info = ticket_cache[cache_key]
    if not cached_info:
        return entry
    return {**entry, **cached_info}


def render_event_prompt(
    prompt: str,
    event: dict[str, Any] | None,
    *,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    owner_user_id: str | None = None,
    status_lookup: Callable[[str], str | None] | None = None,
) -> str:
    """Append a run's events to the task's prompt as JSON lines.

    When *conversation_store* is passed (at fire time), each event is enriched in
    memory with fresh owner-authorized metadata (titles, live status, short error
    or prompt summary, ticket stage/assignee) while keeping stored run rows small.

    :param prompt: The task's saved prompt.
    :param event: The run's ``event`` document, or ``None`` for a run that no
        event recorded (a Run now request).
    :returns: The prompt, followed by one JSON line per event.
    """
    events = (event or {}).get("events")
    raw_omitted = (event or {}).get("omitted")
    omitted = raw_omitted if isinstance(raw_omitted, int) and raw_omitted > 0 else 0
    conv_cache: dict[str, Conversation | None] = {}
    ticket_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
    lines: list[str] = []
    for raw in events if isinstance(events, list) else []:
        if not isinstance(raw, dict):
            continue
        entry = {k: v for k, v in raw.items() if k != "key"}
        if isinstance(entry.get("session_id"), str) and conversation_store is not None:
            try:
                entry = _enrich_session_entry(
                    entry,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    owner_user_id=owner_user_id,
                    status_lookup=status_lookup,
                    conv_cache=conv_cache,
                )
            except Exception:
                _logger.debug("Could not enrich session trigger event metadata", exc_info=True)
        elif isinstance(entry.get("ticket_id"), str):
            try:
                entry = _enrich_ticket_entry(
                    entry,
                    owner_user_id=owner_user_id,
                    ticket_cache=ticket_cache,
                )
            except Exception:
                _logger.debug("Could not enrich ticket trigger event metadata", exc_info=True)
        lines.append(json.dumps(entry, sort_keys=True))
    if not lines and not omitted:
        return prompt
    noun = "event" if len(lines) + omitted == 1 else "events"
    if omitted and lines:
        lines.append(f"(and {omitted} more events, not listed)")
    elif omitted:
        # Events too large to list are still counted, so the run says they happened.
        lines.append(f"({omitted} {noun}, too large to list)")
    return (
        f"{prompt.rstrip()}\n\n<omnigent-trigger-events>\n"
        f"This run was started by the following Omnigent {noun}.\n"
        + "\n".join(lines)
        + "\n</omnigent-trigger-events>"
    )
