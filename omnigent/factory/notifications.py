"""Deliver ticket activity from the notification outbox to the agents it's for.

Every ticket event is written ``PENDING``. :class:`FactoryNotifications` reads pending
events in pages across workspaces and settles each one:

- A person's comment goes to the roles it ``@``-mentions, or else to one responder
  (:func:`~omnigent.factory.responder.responder_order`), with the project's router last.
- A move into the project's review stage hands the ticket to each of its reviewers,
  once the first one, the Reviewer, can take it. While the ticket is there, an agent's
  comment passes between the Reviewer and the worker. The Reviewer's comments don't go to
  the other reviewers. Their comments are relayed to the worker, not to the first Reviewer.
- With batch writes and role mentions enabled, a worker's explicit role mentions
  get at most one attempt each, independently of the Reviewer's relay. An optional
  acceptance never completes an outstanding review.
  Without a review relay, mentioned roles get comments that would otherwise be skipped.
  Asks, final updates, comments clearing needs-human and router mentions keep their digest.
- Anything else waits for the router's digest (``DIGEST_PENDING``).

Each project's events are read in their workspace and as the project's owner, and only
while Factory is on for that owner and the project has turned it on. Each turn acts as
the event's author, at the level they hold when it's delivered: a comment never lets
the agent that gets it do more than its author could. An author who has lost access
gets the event ``SKIPPED``. Other projects'
events are ``SKIPPED``, so they never fill a page. Worker handoffs become answerable
before delivery and remain retryable until settled. Turns use stable event/session
keys, so retries after a crash or on another server do not duplicate delivery.

With project ownership each pod polls its projects once a minute. Otherwise scanner
election is opt-in and local writes can wake any pod.
Every pass checks the deployment-wide gate before reading the outbox, so a disabled
worker reads nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import (
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from itertools import chain, groupby, islice
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id, workspace_scope
from omnigent.db.envelope import (
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopeWorkspaceError,
)
from omnigent.debug_logging import debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.asks import ASK_EVENT, needs_human
from omnigent.factory.assignees import ASSIGNEE_LABEL, assigned_identity
from omnigent.factory.background import (
    BackgroundScopeUnavailableError,
    OwnedProjects,
    ResolveProjects,
    project_background_scope,
)
from omnigent.factory.board_scan import (
    REMINDERS_PER_PASS,
    SYSTEM_ACTOR,
    BoardScan,
    BoardScanDelivery,
    reminder_id,
    seconds_or_off,
)
from omnigent.factory.identity_store import (
    IDENTITY_PAGE_MAX,
    effective_router,
    retired_identities,
    reviewer_identities,
    reviewer_identity,
)
from omnigent.factory.mentions import mentioned_roles
from omnigent.factory.notification_outcomes import (
    Decision,
    Reason,
    log_notice,
    observed_turn,
    record_miss,
    record_skip,
    session_role,
)
from omnigent.factory.notification_outcomes import (
    record_outcome as _record_outcome,
)
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.responder import (
    MENTIONED,
    MENTIONED_AWAY,
    ROUTER,
    WORKER,
    RelayAuthor,
    comment_turn,
    relay_ask,
    relay_notice_turn,
    relay_turn,
    responder_order,
    review_turn,
    ticket_batch_turn,
)
from omnigent.factory.signoffs import APPROVED_LABEL, label_values
from omnigent.factory.stages import project_stages, review_stage
from omnigent.factory.ticket_store import (
    AGENT_MENTIONS_KEY,
    BATCH_PAYLOAD_KEY,
    HANDOFF_PAYLOAD_KEY,
    NOTICE_KEY,
    NOTIFICATION_AWAITING_WORKER,
    NOTIFICATION_BATCH_PENDING,
    NOTIFICATION_DIGEST,
    NOTIFICATION_DIGEST_PENDING,
    NOTIFICATION_HANDOFF_PENDING,
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    NOTIFICATION_ROUTER_PENDING,
    NOTIFICATION_SINGLETON_PENDING,
    NOTIFICATION_SKIPPED,
    EventActor,
    NotificationBatch,
    PendingNotification,
    Ticket,
    TicketEvent,
    TicketStoreError,
    TicketValueTooLargeError,
    notification_batch,
    notification_singleton_recipient,
)
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.factory_delivery import (
    DELIVERY_RETRY_WINDOW,
    DELIVERY_SAVE_GRACE,
    RECEIPT_MAX_AGE,
    FactoryDeliveryDeferred,
)
from omnigent.util.backoff import retry_delay
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.identity_store import ProjectIdentity
    from omnigent.factory.runtime import FactoryRuntime, TicketActivityChange

_logger = logging.getLogger(__name__)

_NOTICE_REASONS: dict[Reason, str] = {
    "no_taker": "no available session",
    "no_host": "no host available",
    "expired": "notification expired",
    "lost_access": "author lost access",
    "relay_limit": "relay limit reached",
}

#: Failures a push expects, such as an unreachable session plane or a storage blip; the
#: outbox delivers such an event later, so only other errors are logged with a traceback.
_PUSH_FAILURES = (
    ConnectionError,
    OSError,
    TimeoutError,
    SQLAlchemyError,
    TicketStoreError,
    EnvelopeDecodeError,
    EnvelopeCipherUnavailableError,
)


def _log_push_failure(ticket_id: str, error: Exception, *, event_id: str | None = None) -> None:
    """Report a failed push at warning, with the traceback at debug; other errors are logged
    in full."""
    subject = f"event {event_id}" if event_id else f"ticket {ticket_id}"
    if isinstance(error, _PUSH_FAILURES):
        _logger.warning(
            "Ticket activity push for %s failed (%s); the outbox will deliver it",
            subject,
            type(error).__name__,
        )
        # A lookup error's chain can carry the hook's text, so it gets no traceback.
        if not isinstance(error, SessionLookupUnavailableError):
            _logger.debug("Ticket activity push failure for %s", subject, exc_info=error)
    else:
        _logger.error("Could not push ticket activity for %s", subject, exc_info=error)


#: Most outbox pages one pass reads; the next pass continues where it stopped.
PAGES_PER_PASS = 8
#: Session-lookup calls a project may make per pass; events past the cap wait for a later pass.
MAX_SESSION_LOOKUPS_PER_PROJECT_PER_PASS = 8
#: Seconds before a pass retries events it couldn't deliver yet.
RETRY_SECONDS = 30.0
RETRY_MAX_SECONDS = 300.0
POLL_SECONDS = 30.0
DIGEST_POLL_SECONDS = 5.0
LEASE_POLL_SECONDS = 60.0
LEASE_SECONDS = 120
OUTBOX_LEASE = "factory-notifications"
# Fixed rollout boundary, 2026-12-04 07:15 UTC; never derived from server startup.
LEGACY_DIGEST_CUTOFF = 1796368500
NO_ROUTER_MAX_AGE_SECONDS = 24 * 3600
PERSON_UPDATE_SECONDS = 15
BACKGROUND_DIGEST_SECONDS = 600
DIGEST_STATES = (
    NOTIFICATION_DIGEST_PENDING,
    NOTIFICATION_BATCH_PENDING,
    NOTIFICATION_SINGLETON_PENDING,
)
_IMMEDIATE_STATES = (
    NOTIFICATION_PENDING,
    NOTIFICATION_HANDOFF_PENDING,
    NOTIFICATION_ROUTER_PENDING,
)
_LANES = (
    _IMMEDIATE_STATES,
    DIGEST_STATES,
    (NOTIFICATION_DIGEST,),
)
#: Retry window for immediate comments and review handoffs.
PENDING_MAX_AGE_SECONDS = DELIVERY_RETRY_WINDOW
HANDOFF_SAVE_GRACE_SECONDS = DELIVERY_SAVE_GRACE
DELIVERY_TIMEOUT_SECONDS = 600
#: Longest a push may wait for the lock and plan; an unsettled event stays for the outbox.
PUSH_TIMEOUT_SECONDS = 5.0
#: Longest one network delivery in a push may take, separate from the database steps.
PUSH_DELIVERY_TIMEOUT_SECONDS = 4.0
#: Pushes admitted at once, waiting or running; beyond this a push is skipped.
PUSH_QUEUE_MAX = 8
#: The network deadline for deliveries started in the current context; a push sets it.
_DELIVERY_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "factory_delivery_deadline", default=None
)


def _delivery_deadline() -> float:
    """The deadline for one network delivery started now."""
    deadline = _DELIVERY_DEADLINE.get()
    return DELIVERY_TIMEOUT_SECONDS if deadline is None else deadline


#: Most comments relayed on one ticket in review per window, so two agents can't loop.
RELAY_LIMIT = 30
RELAY_WINDOW_SECONDS = 3600.0
# A separate mention window admits one last fan-out up to RELAY_LIMIT + AGENT_MENTION_LIMIT - 1.
AGENT_MENTION_LIMIT = 3
# Leave room for people to comment even when many roles miss a notification.
NOTICE_COMMENT_RESERVE = 100
# At most 32,768 timestamps remain idle per notifier until the next admission prunes them.
# Workspaces share this cap, so one can temporarily crowd out new tickets on this notifier.
MENTION_TICKETS_MAX = 1024
_RECENT_COMMENTS = 20
# Linked candidates examined for one event per pass; cursors are bounded per worker.
CANDIDATES_PER_PASS = 100
CANDIDATE_CURSORS_MAX = 1000


#: The levels a session or a turn can be capped to. There is no Manager cap: some owner
#: rules compare user ids, so a session capped at Manager on the owner's behalf would
#: still pass them.
LEVEL_CAPS = (LEVEL_READ, LEVEL_EDIT)
#: The key under which a tool call's actor carries its session's cap, as a level number.
LEVEL_CAP_ACTOR_KEY = "level_cap"
#: Set by the MCP gateway only for a call whose turn-opening input it verified: its author.
OPENER_PROOF_ACTOR_KEY = "opening_input_author"


@dataclass(frozen=True)
class TurnActor:
    """The delivered input's audit author and write cap, not the agent's authority.

    :param user_id: The person who wrote the event, or the user the agent that wrote
        it runs as; ``None`` on a single-user server.
    :param level_cap: The most the turn may do in the project, one of :data:`LEVEL_CAPS`,
        such as ``LEVEL_EDIT`` for a message from someone outside it; ``None`` leaves the
        author's input-trust level unchanged.
    """

    user_id: str | None
    level_cap: int | None = None


def turn_level(runtime: FactoryRuntime, project: Project, actor: TurnActor) -> int | None:
    """The author's current input-trust level, lowered by the input cap.

    Delivery drops an event when its author loses access. This is not the receiving
    agent's authority, which comes from its own session and project grants.
    """
    level = runtime.project_level(project, actor.user_id)
    if level is None or actor.level_cap is None or actor.level_cap >= level:
        return level
    return actor.level_cap


def read_level_cap(written: str) -> int:
    """The level cap that *written*, a level number as text, names.

    :raises OmnigentError: ``FORBIDDEN`` unless it names one of :data:`LEVEL_CAPS`, so a
        damaged cap never lets a session act at its user's own level instead.
    """
    cap = next((level for level in LEVEL_CAPS if written == str(level)), None)
    if cap is None:
        raise OmnigentError(
            "This session's access level can't be read, so it can't use the project's tools",
            code=ErrorCode.FORBIDDEN,
        )
    return cap


def tool_turn(user_id: str | None, actor: Mapping[str, str] | None) -> TurnActor:
    """The tool call's audit author and input cap: *user_id*, with the cap that the call's
    *actor* carries under :data:`LEVEL_CAP_ACTOR_KEY`, which is its session's cap.

    :raises OmnigentError: ``FORBIDDEN`` for a cap :func:`read_level_cap` can't read.
    """
    written = (actor or {}).get(LEVEL_CAP_ACTOR_KEY)
    return TurnActor(user_id, level_cap=None if written is None else read_level_cap(written))


class DeliverTurn(Protocol):
    """Save a user turn on a session that acts as *actor*, and start delivering it;
    whether it will be delivered. ``None`` means retry on the owning replica."""

    async def __call__(
        self,
        session: Conversation,
        text: str,
        *,
        actor: TurnActor,
        stable_id: str,
        automatic: str | None,
    ) -> bool | None: ...


def owner_account_scope(owner_id: str | None) -> AbstractContextManager[None]:
    """The owner's account scope, without a saved generation."""
    return account_authority_scope(owner_id, None)


def mention_delivery_id(event: TicketEvent, session_id: str) -> str:
    """Optional turns cannot serve as receipts for a later primary ask."""
    key = f"factory-ticket-mention:{event.workspace_id}:{event.id}:{session_id}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def notice_delivery_id(event: TicketEvent, session_id: str) -> str:
    """A notice about *event* is optional too, so it can't stand in for its delivery."""
    key = f"factory-ticket-notice:{event.workspace_id}:{event.id}:{session_id}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def delivery_id(event: TicketEvent, session_id: str) -> str:
    """The 32 hex characters a delivery of *event* to *session_id* is saved under."""
    key = f"factory-ticket:{event.workspace_id}:{event.id}:{session_id}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class _Delivery:
    session: Conversation
    text: str
    worker: bool = True
    after: str | None = None


@dataclass(frozen=True)
class _Plan:
    """Who gets an event: each tier goes to all its sessions, stopping at the first
    tier one of them takes."""

    tiers: Iterable[list[_Delivery] | None] = field(default_factory=list)
    automatic: str | None = None
    relay: bool = False
    # A listed recipient has no session yet, so the event stays pending after its tier.
    hold: bool = False
    router_id: str | None = None
    # Sent once when every tier is offered and none takes the event, which stays pending.
    notice: _Delivery | None = None


#: What a plan's tiers yield once they run out, unlike the None that defers to the next pass.
_NO_TAKER: list[_Delivery] = []


def _saved_notice_entries(event: TicketEvent | PendingNotification) -> Sequence[object]:
    if not isinstance(event, TicketEvent):
        return ()
    return event.payload.get(BATCH_PAYLOAD_KEY, {}).get(NOTICE_KEY, ())


class _WaitingNames(NamedTuple):
    """Who an expired event may have named, before settings or roles are read: its text's
    @mentions, or the stage a move went to, which names the first Reviewer if it's review."""

    mentions: str | None
    stage_id: str | None
    # Agents' mentions parse strictly, as their mention lane does, so an email isn't one.
    strict: bool = False


def _waiting_names(event: TicketEvent) -> _WaitingNames | None:
    """Who *event* may have named, or ``None`` when it named no one, from the event alone.

    Who else it waited on depends on planning reads that expiry skips.
    """
    payload = event.payload
    text = str(payload.get("text") or "") if event.kind == "comment" else ""
    # The mention lane already delivered, or saved a miss for, each mentioned role.
    if "@" in text and AGENT_MENTIONS_KEY not in payload.get(BATCH_PAYLOAD_KEY, {}):
        return _WaitingNames(text, None, strict=_agent_authored(event))
    changes = payload.get("changes")
    if event.kind != "updated" or not isinstance(changes, dict):
        return None
    # Which stage is review lives in the settings, which may cost a key call to open, so
    # that waits until a line could post.
    stage_id = changes.get("stage_id")
    return _WaitingNames(None, stage_id) if isinstance(stage_id, str) else None


def _commenters(comments: Sequence[TicketEvent]) -> list[str]:
    """The agent sessions that wrote *comments*, in their order."""
    return [comment.actor.session_id for comment in comments if comment.actor.session_id]


def _agent_authored(event: TicketEvent) -> bool:
    """Whether an agent session, not a person or the board scanner, wrote *event*."""
    return event.actor.session_id is not None and event.actor.agent_id != SYSTEM_ACTOR


def _routine_stage(settings: Mapping[str, Any], stage_id: object, previous_stage: object) -> bool:
    """Whether a move lands through review or goes from review into the next check stage.

    The check stage must have another active stage after it. End stages aren't routine.
    """
    stages = project_stages(settings)
    review = review_stage(settings, stages)
    stage = stages.get(stage_id) if isinstance(stage_id, str) else None
    if review is None or stage is None or stage.is_complete:
        return False
    order = [each.id for each in stages.stages]
    stage_index, review_index = order.index(stage.id), order.index(review.id)
    if stage_index <= review_index:
        return True
    return (
        isinstance(previous_stage, dict)
        and previous_stage.get("id") == review.id
        and stage_index == review_index + 1
        and any(not each.is_complete for each in stages.stages[stage_index + 1 :])
    )


def _sender_names(roles: Mapping[str, ProjectIdentity]) -> dict[str, str]:
    """Each role's active session, by id, so a digest names its senders."""
    return {role.active_session_id: role.name for role in roles.values() if role.active_session_id}


#: Labels whose value names a commit the Reviewer approved, so it isn't a new head. Gate
#: labels can move to a new head before its review, so they don't count.
_REVIEWED_LABELS = (APPROVED_LABEL,)
_REVIEWER_NAME = re.compile(r"\breviewer\b", re.IGNORECASE)


def _relay_author(
    roles: Mapping[str, ProjectIdentity], session_id: str, router_id: str | None
) -> RelayAuthor:
    """Which :data:`RELAY_AUTHORS` kind wrote a comment relayed to the Reviewer.

    A role named as a reviewer that isn't one of the project's reviewers still reviews.
    """
    role = next((role for role in roles.values() if role.active_session_id == session_id), None)
    if role is None:
        return "worker"
    if role.is_lead:
        return "lead"
    if role.id == router_id:
        return "router"
    return "reviewer" if _REVIEWER_NAME.search(role.name) else "worker"


def _assigned_identity_id(ticket: Ticket) -> str | None:
    """The identity id of the role *ticket* is assigned to, or ``None`` for a person or no one."""
    value = next(
        (label["value"] for label in ticket.labels if label["key"] == ASSIGNEE_LABEL), None
    )
    return assigned_identity(value)


class _HopRoles:
    """The project's roles, read at most once in one planning hop."""

    def __init__(self, load: Callable[[], dict[str, ProjectIdentity]]) -> None:
        self._load = load
        self._loaded: dict[str, ProjectIdentity] | None = None

    def read_so_far(self) -> dict[str, ProjectIdentity] | None:
        """The roles if this pass already read them; never reads them itself."""
        return self._loaded

    def __call__(self) -> dict[str, ProjectIdentity]:
        if self._loaded is None:
            self._loaded = self._load()
        return self._loaded


# A session the deployment's lookup couldn't read in this pass.
class _Unread:
    pass


_UNREAD = _Unread()


class SessionLookupUnavailableError(ConnectionError):
    """The deployment's session lookup couldn't read a session the event needs."""


class _SessionLookupBudgetError(Exception):
    """A project used its session-lookup calls for this pass; its events wait for the next."""


_NEEDS_LOOKUP_CALL = "The session lookup can't be called here; retry later"


def _reported_session(
    found: Mapping[str, Conversation | None], session_id: str
) -> Conversation | _Unread | None:
    """The session the lookup reported for *session_id*. ``None`` means it doesn't exist; a
    missing id, or one answered under another id, is unread."""
    if session_id not in found:
        return _UNREAD
    session = found[session_id]
    if session is None or session.id == session_id:
        return session
    return _UNREAD


class _SessionScope(NamedTuple):
    """Where a lookup's answers go: the pass's cache (budgeted), or a push's own (not budgeted).
    Only worker threads take ``lock``; the event loop rebinds caches instead."""

    cache: dict[tuple[int, str], dict[str, Conversation | _Unread | None] | None]
    lock: AbstractContextManager[object]
    budgeted: bool


# The lookups a push makes, kept apart from the pass's answers; None outside a push.
_PUSH_SESSIONS: contextvars.ContextVar[
    dict[tuple[int, str], dict[str, Conversation | _Unread | None] | None] | None
] = contextvars.ContextVar("factory_push_sessions", default=None)

# A context follows the event into worker threads, isolating concurrent reads while
# keeping all primary state, including scalar budgets, on the same notifier.
_OBSERVED_ROLE_SESSIONS: contextvars.ContextVar[
    dict[tuple[str, str | None], Conversation | None] | None
] = contextvars.ContextVar("factory_observed_role_sessions", default=None)

# Set while a project's first planning unit of a pass runs, so it may pass the lookup cap.
_SESSION_CAP_EXEMPT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "factory_session_cap_exempt", default=False
)


class FactoryNotifications:
    """The outbox delivery worker for one server.

    :param runtime: The server's Factory runtime.
    :param deliver: Hands a turn to a session.
    :param owner_scope: Binds an owner for notification passes, request pushes and BoardScan.
        Without it, passes and BoardScan bind the owner's tickets-store generation.
    :param default_owner_scope: Scope for request pushes when no owner hook is supplied.
    :param owned_projects: Resolve ownership once per distinct project each tick.
    :param batch_writes_enabled: Whether compatible readers permit new digest reservations.
    :param agent_role_mentions_enabled: Whether agents can address project roles directly.
    :param undelivered_notices_enabled: Whether to report confirmed misses on the ticket.
    :param interval_scale: Multiplies the loop's waits between passes (``POLL_SECONDS``,
        ``DIGEST_POLL_SECONDS`` and ``LEASE_POLL_SECONDS`` together), read once per tick.
        A negative value turns delivery off: the loop runs no passes, writes no lease, and
        reads the scale again every ``POLL_SECONDS``. Events stay pending until it is back
        on. Zero or anything else that isn't a number keeps the built-in waits.
    :param scan_interval: Seconds between board scans, read before each scan. A negative
        value turns the scan off; zero or a non-number keeps ``SCAN_SECONDS``.
    :param counts_expired: Whether an expired digest is counted in its session's store. A
        plane whose conversation store is read-only sets this to ``False``.
    :param on_write: Awaited before each push of ticket writes, to start loops lazily.
    :param resolve_sessions: Looks up sessions for a deployment whose background work can't
        read them itself. It gets the project and session ids and returns a mapping of each
        session it read. A closed or archived session comes back as its Conversation, with its
        labels, so the eligibility check decides on it. ``None`` for an id means the session
        doesn't exist (deleted or unknown), which reads as it does with no hook. An id it left
        out or answers under another id, a call that returns ``None``, or one that raises makes
        the event wait out its backoff. Called with no ids, it only answers whether it is in
        use: ``None`` there means read sessions as usual.
    """

    def __init__(
        self,
        runtime: FactoryRuntime,
        deliver: DeliverTurn,
        *,
        owner_scope: Callable[[str | None], AbstractContextManager[object]] | None = None,
        default_owner_scope: Callable[[str | None], AbstractContextManager[object]] = (
            owner_account_scope
        ),
        background_enabled: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        owned_projects: OwnedProjects | None = None,
        board_scan_delivery: BoardScanDelivery | None = None,
        elect_scanner: Callable[[], bool] = lambda: False,
        batch_writes_enabled: Callable[[], bool] = lambda: False,
        agent_role_mentions_enabled: Callable[[], bool] = lambda: False,
        undelivered_notices_enabled: Callable[[], bool] = lambda: False,
        github_credential: Callable[[str | None], Awaitable[tuple[str, str | None]]] | None = None,
        interval_scale: Callable[[], float] | None = None,
        scan_interval: Callable[[], float] | None = None,
        counts_expired: bool = True,
        on_write: Callable[[], Awaitable[None]] | None = None,
        resolve_sessions: Callable[
            [Project, Sequence[str]], Mapping[str, Conversation | None] | None
        ]
        | None = None,
    ) -> None:
        self._runtime = runtime
        self._counts_expired = counts_expired
        self._on_write = on_write
        self._stop_when_closed = False
        self._deliver = deliver
        self._project_owner_scope = owner_scope
        self._owner_scope = owner_scope if owner_scope is not None else default_owner_scope
        self._clock = clock
        self._monotonic = monotonic
        self._owned_projects = owned_projects
        self._elect_scanner = elect_scanner
        self._holder = uuid.uuid4().hex
        self._lease_until = 0.0
        self._election_at = 0.0
        self._legacy_polling = False
        self._batch_writes_enabled = batch_writes_enabled
        self._agent_role_mentions_enabled = agent_role_mentions_enabled
        self._undelivered_notices_enabled = undelivered_notices_enabled
        self._interval_scale = interval_scale
        # The scale read at the start of this tick; 1.0 until the first read, None when off.
        self._scale: float | None = 1.0
        self._board_scan_delivery = board_scan_delivery
        self._board_deliveries = 0
        self._board_scan = BoardScan(
            runtime,
            self._project_owner_scope,
            batch_writes_enabled,
            self._scan_router,
            clock=clock,
            monotonic=monotonic,
            enabled=lambda: self._enabled(),
            owned_projects=owned_projects,
            delivery=board_scan_delivery,
            github_credential=github_credential,
            scan_interval=scan_interval,
            prompt_notice=self._send_prompt_notice,
        )
        self._cursor: str | None = None
        self._lane_cursors: dict[int, str | None] = {}
        self._next_lane = 0
        self._attempted_batches: set[str] = set()
        self._retry_at: OrderedDict[tuple[int, str, str], tuple[int, float]] = OrderedDict()
        self._latest_delivery: dict[tuple[int, str, str], bool | None] = {}
        self._candidate_cursors: OrderedDict[tuple[int, str, str], str] = OrderedDict()
        # Delivery ids a held event already handed off, so its retries skip them.
        self._held_deliveries: OrderedDict[str, None] = OrderedDict()
        self._relays: dict[tuple[int, str, str], deque[tuple[str, float]]] = {}
        self._mention_relays: OrderedDict[tuple[int, str, str], deque[float]] = OrderedDict()
        self._mention_retry_at: OrderedDict[tuple[int, str, str], tuple[int, float]] = (
            OrderedDict()
        )
        # Background passes whose session reads had no principal to act as, by event or page.
        self._principal_retry_at: OrderedDict[tuple[int, str, str], tuple[int, float]] = (
            OrderedDict()
        )
        # Each project's roles, loaded once per delivery pass.
        self._pass_roles: dict[tuple[int, str], _HopRoles] = {}
        self._expiry_roles: dict[tuple[int, str], dict[str, ProjectIdentity]] = {}
        # The deployment's session lookup, and what it reported this pass by workspace and
        # project (None: read sessions as usual).
        self._resolve_sessions = resolve_sessions
        self._pass_sessions: dict[
            tuple[int, str], dict[str, Conversation | _Unread | None] | None
        ] = {}
        # Taken by worker threads only. The event loop rebinds the pass's dicts instead.
        self._pass_sessions_lock = threading.Lock()
        self._pass_lookup_counts: dict[tuple[int, str], int] = {}
        self._pass_planned_projects: set[tuple[int, str]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._poll_delivery_tasks: dict[asyncio.Task[bool | None], str] = {}
        self._push_delivery_tasks: set[asyncio.Task[bool | None]] = set()
        # Pushes run one at a time, in write order, as the outbox plans its events.
        self._push_lock = asyncio.Lock()
        self._push_admitted = 0
        self._background_enabled = background_enabled
        self._stops: list[Callable[[], None]] = []
        self._enabled: Callable[[], bool] = lambda: True

    def start(
        self,
        *,
        turn_end_enabled: Callable[[], bool],
        stop_when_closed: bool = False,
        context: contextvars.Context | None = None,
    ) -> None:
        """Recover pending work; *turn_end_enabled* is Factory's deployment-wide flag.

        With *stop_when_closed*, the loop ends at the first pass that finds the flag closed,
        and a later start resubscribes it. *context* is the task's context; None copies the
        caller's.
        """
        self._enabled = turn_end_enabled
        self._stop_when_closed = stop_when_closed
        if self._owned_projects is not None:
            # Local writes are already durable. Coalesce them into the next scheduled pass.
            self._task = asyncio.create_task(
                self._poll_projects(), name="factory-notifications", context=context
            )
            return
        self._subscribe()
        self._task = asyncio.create_task(
            self._run(), name="factory-notifications", context=context
        )

    def _subscribe(self) -> None:
        """Wake the loop on local ticket events and turn ends; owned-project loops need neither."""
        if self._owned_projects is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._stops = [
            self._runtime.on_ticket_events(lambda _change: self.wake()),
            self._runtime.on_turn_end(
                lambda _end: self.wake(),
                enabled=lambda: True,
                eligible=self._enabled,
            ),
        ]

    def wake(self) -> None:
        """Ask for a pass soon. Safe from any thread; runs no query."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._wake.set)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _unsubscribe(self) -> None:
        stops, self._stops = self._stops, []
        for stop in stops:
            stop()

    async def _retire_when_closed(self) -> bool:
        """Project plane: end the loop once the gate is closed; True when it ended.

        A push that sees the gate open during a closed read marks the loop, and the loop keeps
        running. The mark check and the return have no await between them, so each push either
        marks a loop that is still running or finds its task done and starts a new one.
        """
        if not self._stop_when_closed:
            return False
        restarts_before_read = self._runtime.project_loop_restarts
        if (
            await asyncio.to_thread(self._enabled)
            or restarts_before_read != self._runtime.project_loop_restarts
        ):
            return False
        self._unsubscribe()
        restarts_before_read = self._runtime.project_loop_restarts
        if (
            await asyncio.to_thread(self._enabled)
            or restarts_before_read != self._runtime.project_loop_restarts
        ):
            self._subscribe()
            self.wake()
            return False
        _logger.info("Stopped the Factory outbox loop: the background gate is closed")
        return True

    async def stop(self) -> None:
        self._unsubscribe()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for task in (*self._poll_delivery_tasks, *self._push_delivery_tasks):
            task.cancel()

    async def after_write(self, changes: Sequence[TicketActivityChange]) -> None:
        """Plan and deliver the events one request's ticket writes recorded.

        Runs as a request-scoped background task, after the response, so it ends with its
        request. The deadline covers the wait for the push lock and the planning, which
        stops at its next await once it expires; ordered writes already started are joined
        first, so the lock is released only after they finish. Each network delivery has
        its own shorter deadline. A push that can't start in time, finds the queue full, or
        runs while the background gate is closed is skipped, and its events stay PENDING
        for the outbox.
        """
        if not await asyncio.to_thread(self._background_enabled):
            return
        if self._on_write is not None:
            await self._on_write()
        if self._push_admitted >= PUSH_QUEUE_MAX:
            _logger.warning(
                "Skipped %d ticket activity pushes: the queue is full; the outbox delivers them",
                len(changes),
            )
            return
        self._push_admitted += 1
        token = _DELIVERY_DEADLINE.set(PUSH_DELIVERY_TIMEOUT_SECONDS)
        try:
            async with asyncio.timeout(PUSH_TIMEOUT_SECONDS), self._push_lock:
                await self._deliver_written(changes)
        except TimeoutError:
            _logger.warning("Ticket activity push timed out; the outbox delivers it")
        except Exception as error:  # noqa: BLE001 - Logged by kind; the events stay pending.
            _log_push_failure(changes[0].ticket_id, error)
        finally:
            _DELIVERY_DEADLINE.reset(token)
            self._push_admitted -= 1

    async def _deliver_written(self, changes: Sequence[TicketActivityChange]) -> None:
        """Plan each project's written events in order, then deliver the digest ones now due.

        Each event is re-read first, so one already settled or claimed by the outbox, or by an
        earlier event in this push, is left alone.
        """
        cache_token = _PUSH_SESSIONS.set({})
        try:
            groups: dict[tuple[int, str], list[TicketActivityChange]] = {}
            for change in changes:
                groups.setdefault((change.workspace_id, change.project_id), []).append(change)
            for (workspace_id, project_id), group in groups.items():
                await self._deliver_project_writes(workspace_id, project_id, group)
        finally:
            # Invocation-scoped: a push-only instance never runs a pass that would clear it.
            self._attempted_batches.clear()
            _PUSH_SESSIONS.reset(cache_token)

    async def _deliver_project_writes(
        self, workspace_id: int, project_id: str, group: Sequence[TicketActivityChange]
    ) -> None:
        with workspace_scope(workspace_id):
            project = await asyncio.to_thread(
                self._runtime.project, project_id, refresh_gate=False
            )
            if project is None:
                return
            # A pass may have read the project's roles before one moved to another session.
            self._pass_roles.pop((workspace_id, project.id), None)
            self._drop_expiry_roles((workspace_id, project.id))
            owner_scope = await asyncio.to_thread(self._owner_scope, project.user_id)
            with owner_scope:
                if not await asyncio.to_thread(self._runtime.project_active, project):
                    return
                try:
                    due: list[TicketEvent] = []
                    for change in group:
                        for written in change.events:
                            try:
                                event = await self._current(written)
                                if event is None:
                                    continue
                                if event.notification_state in _IMMEDIATE_STATES:
                                    decision = Decision()
                                    result = await self._event_or_backoff(project, event, decision)
                                    if result is None:
                                        continue
                                    event, state = result
                                    if not await self._settle_all(
                                        [event], state, decision, project
                                    ):
                                        continue
                                    if state != NOTIFICATION_DIGEST_PENDING:
                                        continue
                                    event = replace(event, notification_state=state)
                                if event.notification_state == NOTIFICATION_DIGEST_PENDING and (
                                    self._digest_due(event)
                                ):
                                    due.append(event)
                            except Exception as error:  # noqa: BLE001 - Logged by kind; left pending.
                                _log_push_failure(change.ticket_id, error, event_id=written.id)
                    if due:
                        await self._digest_events(project, due)
                except Exception as error:  # noqa: BLE001 - Logged by kind; left pending.
                    _log_push_failure(project_id, error)
                finally:
                    self._pass_roles.pop((workspace_id, project.id), None)
                    self._drop_expiry_roles((workspace_id, project.id))

    async def _send_prompt_notice(
        self, project: Project, router: Conversation, text: str, stable_id: str
    ) -> Literal["attempted", "retry"]:
        actor = TurnActor(project.user_id)
        if await asyncio.to_thread(turn_level, self._runtime, project, actor) is None:
            return "attempted"
        if self._board_scan_delivery is not None:
            outcome = await self._board_scan_delivery.deliver(
                project,
                (router.id,),
                TurnDeliveryRequest(
                    workspace_id=current_workspace_id(),
                    project_id=project.id,
                    stable_id=stable_id,
                    text=text,
                    user_id=project.user_id,
                    automatic="ticket_update",
                ),
            )
            return "retry" if outcome == "retry" else "attempted"
        accepted = await self._deliver_bounded(
            None, router, text, actor=actor, stable_id=stable_id, automatic="ticket_update"
        )
        if accepted is not None:
            return "attempted"
        # A held turn can return None after admission; its input already owns delivery.
        saved = await asyncio.to_thread(
            self._runtime.notification_input_saved, project, router, stable_id
        )
        return "attempted" if saved else "retry"

    async def _deliver_bounded(
        self, event: TicketEvent | None, session: Conversation, text: str, **options: Any
    ) -> bool | None:
        """One digest delivery, bounded by the push's network deadline when a push runs it."""
        deadline = _DELIVERY_DEADLINE.get()
        turn = observed_turn(self._deliver, event, session, text, **options)
        if deadline is None:
            return await turn
        return await asyncio.wait_for(turn, deadline)

    async def _current(self, event: TicketEvent | PendingNotification) -> TicketEvent | None:
        """The event as stored now, or ``None`` when it can't be read."""
        return await asyncio.to_thread(self._runtime.tickets.notification_event, event)

    def _delivery_finished(self, task: asyncio.Task[bool | None]) -> None:
        self._poll_delivery_tasks.pop(task, None)
        self._push_delivery_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def _poll_projects(self) -> None:
        """Share each tick's ownership answers across the outbox and board scan."""
        assert self._owned_projects is not None
        while True:
            await self._read_scale()
            if self._scale is None:
                await asyncio.sleep(POLL_SECONDS)
                continue
            try:
                resolve = self._runtime.project_ownership.for_tick(self._owned_projects)
                await self.run_pass(resolve=resolve)
                await self._board_scan.maybe_scan(leased=False, resolve=resolve)
            except Exception:
                _logger.exception("Could not deliver Factory ticket activity")
            if await self._retire_when_closed():
                return
            await asyncio.sleep(LEASE_POLL_SECONDS * self._scale)

    async def _run(self) -> None:
        timed = True
        due_at = self._monotonic()
        while True:
            await self._read_scale()
            if self._scale is None:
                await self._wait_while_off()
                timed = True
                continue
            interval = LEASE_POLL_SECONDS
            try:
                # Local events bypass the polling lease on every pod.
                if timed and await asyncio.to_thread(self._elect_scanner):
                    await self._run_owned_pass()
                else:
                    await self.run_pass()
                    if timed and not await asyncio.to_thread(self._elect_scanner):
                        await self._board_scan.maybe_scan(leased=True)
                if self._legacy_polling or not await asyncio.to_thread(self._elect_scanner):
                    interval = (
                        DIGEST_POLL_SECONDS
                        if await asyncio.to_thread(self._batch_writes_enabled)
                        else POLL_SECONDS
                    )
            except Exception:
                if self._legacy_polling or not await asyncio.to_thread(self._elect_scanner):
                    interval = POLL_SECONDS
                _logger.exception("Could not deliver Factory ticket activity")
            if await self._retire_when_closed():
                return
            interval *= self._scale
            now = self._monotonic()
            due_at = now + interval if timed else min(due_at, now + interval)
            try:
                await asyncio.wait_for(self._wake.wait(), max(0, due_at - now))
                timed = self._monotonic() >= due_at
            except TimeoutError:
                timed = True
            self._wake.clear()

    async def _wait_while_off(self) -> None:
        """Sleep ``POLL_SECONDS`` without a pass; a local event only ends the wait early."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), POLL_SECONDS)
        self._wake.clear()

    async def _read_scale(self) -> None:
        """Read this tick's interval scale off the event loop; a failed read keeps 1.0."""
        if self._interval_scale is None:
            return
        try:
            self._scale = seconds_or_off(await asyncio.to_thread(self._interval_scale), 1.0)
        except Exception:
            _logger.warning("Could not read the Factory loop interval scale", exc_info=True)
            self._scale = 1.0

    def _set_legacy_polling(self, enabled: bool) -> None:
        if self._legacy_polling == enabled:
            return
        self._legacy_polling = enabled
        if enabled:
            _logger.warning("Notification lease unavailable; using legacy polling")
        else:
            _logger.info("Stopped legacy polling for Factory notifications")

    def _take_lease(self) -> bool:
        """Elect one poller, retaining legacy polling if beta storage is unavailable."""
        self._lease_until = 0.0
        started = self._monotonic()
        try:
            if not self._runtime.beta_ready():
                self._set_legacy_polling(True)
                return True
            with workspace_scope(DEFAULT_WORKSPACE_ID):
                saved = self._runtime.beta.acquire_lease(OUTBOX_LEASE, self._holder, LEASE_SECONDS)
        except Exception:
            if not self._legacy_polling:
                _logger.warning(
                    "Notification lease unavailable; using legacy polling", exc_info=True
                )
            self._legacy_polling = True
            return True
        self._set_legacy_polling(False)
        if saved is None:
            self._election_at = self._monotonic() + LEASE_POLL_SECONDS * (self._scale or 1.0)
            return False
        self._election_at = 0.0
        self._lease_until = started + LEASE_SECONDS
        return True

    async def _background_open(self) -> bool:
        enabled = await asyncio.to_thread(self._enabled)
        if self._owned_projects is not None:
            return enabled
        if enabled and await asyncio.to_thread(self._elect_scanner):
            return True
        # Let the database lease expire, without issuing a write while disabled.
        self._lease_until = self._election_at = 0.0
        self._set_legacy_polling(False)
        return enabled

    async def _run_owned_pass(self) -> bool:
        """Run a timed pass, electing only while the live deployment policy opts in."""
        if not await self._background_open():
            return False
        if not await asyncio.to_thread(self._elect_scanner):
            return await self.run_pass()
        if self._monotonic() < self._election_at:
            return False
        if not await asyncio.to_thread(self._take_lease):
            return False
        again = await self.run_pass(leased=True)
        if not self._legacy_polling:
            await self._board_scan.maybe_scan(
                leased=False,
                renew=lambda: self._take_lease() and not self._legacy_polling,
            )
        return again

    async def _drop_lost_projects(self, resolve: ResolveProjects) -> None:
        """Recheck even quiet projects without resetting shared discovery cursors."""
        retained = [
            key[1]
            for key in chain(
                self._retry_at, self._principal_retry_at, self._candidate_cursors, self._relays
            )
        ]
        retained.extend(self._poll_delivery_tasks.values())
        ownership = await resolve(retained)
        for key in list(self._retry_at):
            if key[1] in ownership.not_owned:
                self._forget_batch(key)
        for key in list(self._principal_retry_at):
            if key[1] in ownership.not_owned:
                del self._principal_retry_at[key]
        for key in list(self._candidate_cursors):
            if key[1] in ownership.not_owned:
                del self._candidate_cursors[key]
        for key, relays in list(self._relays.items()):
            if (
                key[1] in ownership.not_owned
                or not relays
                or self._clock() - relays[-1][1] >= RELAY_WINDOW_SECONDS
            ):
                del self._relays[key]
        for task, project_id in list(self._poll_delivery_tasks.items()):
            if project_id in ownership.not_owned:
                del self._poll_delivery_tasks[task]
                task.cancel()

    async def run_pass(
        self, *, leased: bool = False, resolve: ResolveProjects | None = None
    ) -> bool:
        """Settle up to :data:`PAGES_PER_PASS` pages, then drop the pass's session cache."""
        try:
            return await self._run_pass_pages(leased=leased, resolve=resolve)
        finally:
            self._end_pass_sessions()

    async def _run_pass_pages(
        self, *, leased: bool = False, resolve: ResolveProjects | None = None
    ) -> bool:
        """Settle up to :data:`PAGES_PER_PASS` pages of pending events.

        :returns: Whether events are left that a later pass may deliver.
        """
        again = False
        exhausted: set[int] = set()
        self._pass_roles.clear()
        self._drop_expiry_roles()
        self._end_pass_sessions()
        self._attempted_batches.clear()
        self._board_deliveries = 0
        for page_number in range(PAGES_PER_PASS):
            if not await self._background_open():
                return False
            if page_number == 0 and self._owned_projects is not None:
                if resolve is None:
                    resolve = self._runtime.project_ownership.for_tick(self._owned_projects)
                await self._drop_lost_projects(resolve)
            if leased and self._lease_until and self._monotonic() >= self._lease_until:
                if not await asyncio.to_thread(self._take_lease):
                    return False
                if not await self._background_open():
                    return False
            available = [
                (self._next_lane + offset) % len(_LANES)
                for offset in range(len(_LANES))
                if (self._next_lane + offset) % len(_LANES) not in exhausted
            ]
            if not available:
                return again
            lane = available[0]
            self._next_lane = (lane + 1) % len(_LANES)
            states = _LANES[lane]
            if not await asyncio.to_thread(self._batch_writes_enabled):
                if lane == 2:
                    exhausted.add(lane)
                    continue
                if lane == 1:
                    # Drain frozen reservations without admitting new manifests.
                    states = (NOTIFICATION_BATCH_PENDING, NOTIFICATION_SINGLETON_PENDING)
            page = await asyncio.to_thread(
                self._runtime.tickets.pending_notifications,
                states,
                after=self._lane_cursors.get(lane),
            )
            owned = (
                (await resolve([event.project_id for event in page.items])).owned
                if resolve is not None
                else None
            )
            for (workspace_id, project_id), events in groupby(
                page.items, key=lambda event: (event.workspace_id, event.project_id)
            ):
                if owned is not None and project_id not in owned:
                    continue
                try:
                    again |= await self._project_events(workspace_id, project_id, list(events))
                except EnvelopeWorkspaceError:
                    raise
                except _SessionLookupBudgetError:
                    _logger.info("Project %s used its session lookups this pass", project_id)
                    again = True
                except SessionLookupUnavailableError:
                    _logger.warning(
                        "Session lookup unavailable for project %s",
                        project_id,
                        extra=debug_event(
                            "factory_session_lookup_unavailable", project_id=project_id
                        ),
                    )
                except Exception as error:
                    # Skip this project's events for the pass; they stay pending for a later one.
                    _logger.exception(
                        "Skipped project %s this pass (%s)", project_id, type(error).__name__
                    )
            self._lane_cursors[lane] = page.next_cursor
            if lane == 0:
                self._cursor = page.next_cursor
            if page.next_cursor is None:
                exhausted.add(lane)
        return again if self._owned_projects is not None else True

    async def _project_events(
        self, workspace_id: int, project_id: str, events: Sequence[PendingNotification]
    ) -> bool:
        if all(
            event.notification_state == NOTIFICATION_DIGEST_PENDING and not self._digest_due(event)
            for event in events
        ):
            return True
        try:
            async with project_background_scope(
                self._runtime, workspace_id, project_id, owner_scope=self._project_owner_scope
            ) as project:
                if project is None:
                    await self._settle_all(events, NOTIFICATION_SKIPPED)
                    return False
                return await self._scoped_project_events(project, events)
        except BackgroundScopeUnavailableError:
            _logger.warning("Background principal unavailable in workspace %d", workspace_id)
        except EnvelopeCipherUnavailableError:
            _logger.warning("Notification storage unavailable for project %s", project_id)
        with workspace_scope(workspace_id):
            return await self._expire_unopened(events)

    async def _expire_unopened(self, events: Sequence[PendingNotification]) -> bool:
        again = False
        for event in events:
            if (
                self._clock() - event.created_at >= PENDING_MAX_AGE_SECONDS
                and event.notification_state != NOTIFICATION_HANDOFF_PENDING
            ):
                await self._settle_all([event], NOTIFICATION_SKIPPED, Decision("expired"))
            else:
                again = True
        return again

    async def _scoped_project_events(
        self, project: Project, events: Sequence[PendingNotification]
    ) -> bool:
        if not await asyncio.to_thread(self._runtime.project_active, project):
            again = False
            for event in events:
                if (
                    event.notification_state == NOTIFICATION_HANDOFF_PENDING
                    and self._clock() - event.created_at
                    >= PENDING_MAX_AGE_SECONDS + HANDOFF_SAVE_GRACE_SECONDS
                ):
                    state = await self._expired_handoff(project, event)
                    again |= state == NOTIFICATION_HANDOFF_PENDING
                else:
                    again |= await self._expire_unopened([event])
            return again
        if events[0].notification_state == NOTIFICATION_DIGEST:
            imported = False
            for event in events:
                state = (
                    NOTIFICATION_SKIPPED
                    if event.created_at < LEGACY_DIGEST_CUTOFF
                    or self._clock() - event.created_at >= NO_ROUTER_MAX_AGE_SECONDS
                    else NOTIFICATION_DIGEST_PENDING
                )
                if await self._settle_all([event], state, Decision("expired")):
                    imported |= state == NOTIFICATION_DIGEST_PENDING
            return imported
        try:
            decoded = await asyncio.to_thread(self._runtime.tickets.notification_events, events)
        except SQLAlchemyError:
            _logger.warning("Notification storage unavailable for project %s", project.id)
            return await self._expire_unopened(events)
        again = False
        digests: list[TicketEvent] = []
        for event in events:
            opened = decoded.get(event.id)
            if opened is None:
                continue
            if isinstance(opened, EnvelopeDecodeError):
                await self._settle_all(
                    [event],
                    NOTIFICATION_SKIPPED,
                    Decision(message="Unreadable ticket event skipped"),
                )
                continue
            if self._owned_projects is not None:
                # A push or previous owner may have settled this event since the page read.
                try:
                    current = await self._current(opened)
                except (SQLAlchemyError, EnvelopeDecodeError):
                    _logger.warning("Could not refresh notification %s", event.id)
                    again = True
                    continue
                if current is None or current.notification_state != event.notification_state:
                    continue
                opened = current
            elif opened.notification_state != event.notification_state:
                continue
            if opened.notification_state in DIGEST_STATES:
                digests.append(opened)
                continue
            principal_key = self._singleton_retry_key(opened)
            if self._principal_backoff_active(principal_key):
                again = True
                continue
            decision = Decision()
            try:
                result = await self._event_or_backoff(project, opened, decision)
            except EnvelopeWorkspaceError:
                raise
            except _SessionLookupBudgetError:
                # Lookup calls are spent this pass; the event stays pending, uncharged.
                result = None
                again = True
            except BackgroundScopeUnavailableError as error:
                _logger.warning(
                    "Background principal unavailable for event %s (%s)",
                    event.id,
                    type(error).__name__,
                )
                self._defer_principal(principal_key)
                result = None
            except EnvelopeCipherUnavailableError:
                _logger.warning("Notification storage unavailable for event %s", event.id)
                result = None
            except EnvelopeDecodeError:
                _logger.warning("Unreadable notification context for event %s", event.id)
                result = None
            except Exception:
                _logger.exception("Could not deliver ticket event %s", event.id)
                result = None
            else:
                self._principal_retry_at.pop(principal_key, None)
            if result is None:
                again = True
            else:
                observed, state = result
                await self._settle_all([observed], state, decision, project)
        digest_key = (digests[0].workspace_id, digests[0].project_id, "") if digests else None
        if digest_key is not None and self._principal_backoff_active(digest_key):
            again = True
        elif digest_key is not None:
            try:
                again |= await self._digest_events(project, digests)
            except EnvelopeWorkspaceError:
                raise
            except BackgroundScopeUnavailableError as error:
                _logger.warning(
                    "Background principal unavailable for a digest page (%d events, %s)",
                    len(digests),
                    type(error).__name__,
                )
                self._defer_principal(digest_key)
                again = True
            except (
                SQLAlchemyError,
                EnvelopeDecodeError,
                EnvelopeCipherUnavailableError,
                SessionLookupUnavailableError,
            ):
                _logger.warning("Could not deliver a digest page (%d events)", len(digests))
                again = True
            else:
                self._principal_retry_at.pop(digest_key, None)
        return again

    def _principal_backoff_active(self, retry_key: tuple[int, str, str]) -> bool:
        """Whether a background read that had no principal still waits out its backoff."""
        return self._clock() < self._principal_retry_at.get(retry_key, (0, 0.0))[1]

    def _defer_principal(self, retry_key: tuple[int, str, str]) -> None:
        attempts = self._principal_retry_at.get(retry_key, (0, 0.0))[0] + 1
        delay = retry_delay(attempts, base_seconds=RETRY_SECONDS, max_seconds=RETRY_MAX_SECONDS)
        self._principal_retry_at[retry_key] = (attempts, self._clock() + delay)
        self._principal_retry_at.move_to_end(retry_key)
        if len(self._principal_retry_at) > CANDIDATE_CURSORS_MAX:
            self._principal_retry_at.popitem(last=False)

    async def _event_or_backoff(
        self, project: Project, event: TicketEvent, decision: Decision | None = None
    ) -> tuple[TicketEvent, int] | None:
        """:meth:`_event`; a failed lookup or no progress waits out the event's backoff."""
        if self._resolve_sessions is None:
            return await self._event(project, event, decision)
        key = self._singleton_retry_key(event)
        if self._unread_backoff_active(key):
            return None
        self._unit_roles(project, self._pass_roles_for(project))
        token = self._claim_budget_exemption(project)
        try:
            try:
                result = await self._event(project, event, decision)
            except SessionLookupUnavailableError:
                _logger.warning("Session lookup unavailable for event %s", event.id)
                self._defer_batch(key)
                return None
        finally:
            _SESSION_CAP_EXEMPT.reset(token)
        # A creation handoff can defer this key itself, so keep the entry it just set.
        if not self._unread_backoff_active(key):
            if result is None:
                # Nothing was settled or delivered, so the next retry waits out a backoff.
                self._defer_batch(key)
            else:
                self._retry_at.pop(key, None)
        return result

    def _unread_backoff_active(self, retry_key: tuple[int, str, str]) -> bool:
        """Whether a session the lookup couldn't read still waits out its delivery backoff."""
        return (
            self._resolve_sessions is not None
            and self._clock() < self._retry_at.get(retry_key, (0, 0.0))[1]
        )

    def _claim_notices(
        self, event: TicketEvent, decision: Decision, missed: list[tuple[Reason, str]]
    ) -> list[tuple[str, str, str]]:
        # A later owner can resume a frozen route without reading the roles again.
        if not missed:
            return []
        try:
            if not self._undelivered_notices_enabled():
                return []
        except Exception:  # noqa: BLE001 - An optional gate must not block a delivery claim.
            log_notice(event, "Could not check delivery notices")
            return []
        eligible = (
            (role, reason, decision.role_names.get(role, role))
            for reason, role in missed
            if reason in _NOTICE_REASONS
        )
        return list(islice(eligible, AGENT_MENTION_LIMIT))

    async def _settle_all(
        self,
        events: Sequence[PendingNotification | TicketEvent],
        state: int,
        decision: Decision | None = None,
        project: Project | None = None,
    ) -> bool:
        decision = decision or Decision()

        def settle(event: PendingNotification | TicketEvent) -> bool:
            if not self._runtime.tickets.set_notification_state(event, state):
                return False
            decision.record(event, state)
            if state != event.notification_state and project is not None:
                expired = (
                    state == NOTIFICATION_SKIPPED
                    and decision.reason == "expired"
                    and event.notification_state == NOTIFICATION_PENDING
                    and isinstance(event, TicketEvent)
                )
                self._publish_notices(project, event, decision, expired=expired)
            return True

        settled_all = True
        for event in events:
            if not await to_thread_joined(settle, event):
                settled_all = False
                continue
            self._candidate_cursors.pop((event.workspace_id, event.project_id, event.id), None)
        return settled_all

    def _publish_notices(
        self,
        project: Project,
        event: TicketEvent | PendingNotification,
        decision: Decision | None = None,
        *,
        writes_enabled: bool | None = None,
        expired: bool = False,
    ) -> None:
        """Restore one event's saved misses and append only after its settlement commits.

        An *expired* event also names the roles it waited on, after the saved misses.
        """
        try:
            if event.actor.agent_id == SYSTEM_ACTOR:
                return
            decision = decision or Decision()
            entries = _saved_notice_entries(event)
            waiting = _waiting_names(event) if expired and isinstance(event, TicketEvent) else None
            # Most settles have nothing to post; skip the flag read for them.
            if not entries and not decision.notices and waiting is None:
                return
            if not self._undelivered_notices_enabled():
                return
            if entries or waiting is not None:
                decision = replace(
                    decision,
                    missed=list(decision.missed),
                    notices=dict(decision.notices),
                    mention_order=(
                        list(decision.mention_order)
                        if decision.mention_order is not None
                        else None
                    ),
                    role_names=dict(decision.role_names),
                )
                for entry in entries:
                    match entry:
                        case [str() as role, str() as reason, str() as name] if (
                            role and reason in _NOTICE_REASONS
                        ):
                            decision.notices.setdefault(role, reason)
                            decision.role_names.setdefault(role, name)
            writable: bool | None = None

            def can_write() -> bool:
                nonlocal writable
                if writable is None:
                    writable = bool(
                        (
                            self._batch_writes_enabled()
                            if writes_enabled is None
                            else writes_enabled
                        )
                        and self._runtime.enabled_for(project.user_id)
                    )
                return writable

            eligible = sum(reason in _NOTICE_REASONS for reason in decision.notices.values())
            # Saved misses that already fill every slot leave no room to name a role, and a
            # closed write gate posts nothing, so neither reads the roles.
            if waiting is not None and eligible < AGENT_MENTION_LIMIT and can_write():
                try:
                    waited = self._waiting_roles(project, event, waiting)
                except Exception:  # noqa: BLE001 - Expiry is terminal, so saved misses post anyway.
                    log_notice(event, "Could not name expired roles")
                    waited = []
                for role in waited:
                    decision.notices.setdefault(role.id, "expired")
                    decision.role_names.setdefault(role.id, role.name)
            if decision.notices and can_write():
                self._append_notices(project, event, decision)
        except Exception:  # noqa: BLE001 - Settlement has already committed.
            log_notice(event, "Could not prepare delivery notices")

    def _append_notices(
        self, project: Project, event: TicketEvent | PendingNotification, decision: Decision
    ) -> None:
        hour = int(self._clock() // 3600)
        notices = decision.notices
        if decision.mention_order:
            # The Reviewer and optional roles can report misses out of mention order.
            explicit = {role: notices[role] for role in decision.mention_order if role in notices}
            notices = explicit | notices
        eligible = (
            (role, reason) for role, reason in notices.items() if reason in _NOTICE_REASONS
        )
        # Each notice locks the ticket while other pushes wait for this one to finish.
        selected = dict(islice(eligible, AGENT_MENTION_LIMIT))
        # Reserve a slot for the event's own skipped role.
        skipped = decision.role_id
        if decision.reason == "relay_limit" and skipped and skipped not in selected:
            if len(selected) == AGENT_MENTION_LIMIT:
                selected.popitem()
            selected[skipped] = "relay_limit"
        for role_id, reason in selected.items():
            name = " ".join(decision.role_names.get(role_id, "").split()) or role_id
            event_id = reminder_id(
                event.workspace_id,
                project.id,
                event.ticket_id,
                f"{role_id}:{reason}:{hour}",
                kind="undelivered",
            )
            try:
                saved = self._runtime.tickets.append_event(
                    project.id,
                    event.ticket_id,
                    kind="execution",
                    actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                    payload={"text": f"Not delivered to {name}: {_NOTICE_REASONS[reason]}"},
                    notification_state=NOTIFICATION_DIGEST_PENDING,
                    event_id=event_id,
                    ordinary_reserve=NOTICE_COMMENT_RESERVE,
                )
                if saved is not None:
                    self._runtime.ticket_activity_hinted(project.id, (event.ticket_id,))
            except Exception:  # noqa: BLE001 - A notice must never reopen a settled delivery.
                log_notice(event, "Could not append delivery notice", role_id)

    def _waiting_roles(
        self, project: Project, event: TicketEvent | PendingNotification, waiting: _WaitingNames
    ) -> list[ProjectIdentity]:
        """The roles in *waiting* that *event* never reached."""
        if waiting.mentions is None:
            settings = factory_settings(project.config)
            stage = review_stage(settings, project_stages(settings))
            reviewers = reviewer_identities(settings)
            if stage is None or not reviewers or waiting.stage_id != stage.id:
                return []
            named = reviewers[:1]
            roles = self._expiry_roles_for(project)
        else:
            roles = self._expiry_roles_for(project)
            named = mentioned_roles(
                waiting.mentions,
                {role.id: role.name for role in roles.values()},
                strict=waiting.strict,
            )
        # A session that saved the event, or wrote it, wasn't waited on; one that refused it
        # never got it. These are the roles' sessions now, so a role reassigned since delivery
        # can be named.
        metadata = (
            event.payload.get(BATCH_PAYLOAD_KEY, {}) if isinstance(event, TicketEvent) else {}
        )
        done = metadata.get("immediate_route", {}).get("done", {})
        reached = {session for session, saved in done.items() if saved is True}
        if event.actor.session_id:
            reached.add(event.actor.session_id)
        return [
            roles[role_id]
            for role_id in named
            if role_id in roles and roles[role_id].active_session_id not in reached
        ]

    def _expiry_roles_for(self, project: Project) -> dict[str, ProjectIdentity]:
        """The project's roles for naming expired events, read at most once per pass.

        With the session lookup on, :meth:`_unit_roles` drops the pass's roles before each
        event so planning sees reassignments. A name doesn't need that, so expiries keep
        their own copy, starting from the pass's roles when it already read them.
        """
        key = (current_workspace_id(), project.id)
        # A drop while the roles are read rebinds the memo, so this read lands in the old one.
        memo = self._expiry_roles
        roles = memo.get(key)
        if roles is None:
            planned = self._pass_roles.get(key)
            roles = planned.read_so_far() if planned is not None else None
            if roles is None:
                roles = self._roles(project)
            memo[key] = roles
        return roles

    def _drop_expiry_roles(self, key: tuple[int, str] | None = None) -> None:
        """Drop the expiry roles, one project's or all. Runs on the event loop, so it rebinds:
        a read still on a worker thread writes into the old dict."""
        if key is None:
            self._expiry_roles = {}
            return
        remaining = dict(self._expiry_roles)
        remaining.pop(key, None)
        self._expiry_roles = remaining

    def _pass_roles_for(self, project: Project) -> _HopRoles:
        """The project's roles for this delivery pass, loaded at most once."""
        key = (current_workspace_id(), project.id)
        if key not in self._pass_roles:
            self._pass_roles[key] = _HopRoles(lambda: self._roles(project))
        return self._pass_roles[key]

    def _active_role_sessions(self, project: Project) -> list[str]:
        """The sessions the project's roles are active in, as the pass's roles name them."""
        roles = self._pass_roles_for(project)().values()
        return [role.active_session_id for role in roles if role.active_session_id]

    def _router(
        self, project: Project, load_roles: _HopRoles | None = None
    ) -> Conversation | None:
        roles = (load_roles or self._pass_roles_for(project))()
        chosen = effective_router(factory_settings(project.config), list(roles))
        return self._role_session(project, roles.get(chosen or ""))

    def _scan_router(self, project: Project) -> Conversation | None:
        """The router a board scan reads. A failed lookup waits out the project's backoff, as the
        outbox's does, so a failing hook is not asked again on every scan."""
        if self._resolve_sessions is None:
            return self._router(project)
        key = (current_workspace_id(), project.id, "board-scan-router")
        if self._unread_backoff_active(key):
            raise SessionLookupUnavailableError("The router lookup is backing off")
        try:
            router = self._router(project)
        except _SessionLookupBudgetError:
            # The scan ran after this pass spent the project's lookups: wait for the next scan.
            raise SessionLookupUnavailableError(
                "The router lookup is over this pass's budget"
            ) from None
        except SessionLookupUnavailableError:
            self._defer_batch(key)
            # The resolver's error may hold private hook data; the scan logs only this message.
            raise SessionLookupUnavailableError("The router lookup failed; retry later") from None
        self._forget_batch(key)
        return router

    @staticmethod
    def _digest_window(event: TicketEvent | PendingNotification) -> tuple[int, bool]:
        """The grouping window and whether the event can be delivered immediately."""
        person = event.actor.session_id is None and event.actor.agent_id is None
        if person:
            return PERSON_UPDATE_SECONDS, event.kind == "created"
        return BACKGROUND_DIGEST_SECONDS, False

    def _digest_due(self, event: TicketEvent | PendingNotification) -> bool:
        window, immediate = self._digest_window(event)
        return immediate or self._clock() >= (event.created_at // window + 1) * window

    @contextlib.contextmanager
    def _planning_unit(self, project: Project) -> Iterator[list[bool]]:
        """One digest planning unit: it gets its own first-unit exemption. A unit over the
        lookup cap stays pending, with no attempt and no backoff; the yielded flag records that."""
        skipped = [False]
        token = self._claim_budget_exemption(project)
        try:
            yield skipped
        except _SessionLookupBudgetError:
            skipped[0] = True
            _logger.info("Project %s used its session lookups for this digest unit", project.id)
        finally:
            _SESSION_CAP_EXEMPT.reset(token)

    async def _digest_events(
        self, project: Project, events: list[TicketEvent], load_roles: _HopRoles | None = None
    ) -> bool:
        load_roles = load_roles or self._pass_roles_for(project)
        groups: dict[tuple[str | None, int, int], list[TicketEvent]] = {}
        creation_comments: dict[str, str | None] = {}
        again = False
        for event in events:
            creates = (
                event.kind == "created"
                and event.notification_state == NOTIFICATION_DIGEST_PENDING
                and self._clock() - event.created_at < NO_ROUTER_MAX_AGE_SECONDS
            )
            # Only an event that may look up takes the unit's exemption; grouping does not.
            looks_up = creates or event.notification_state in (
                NOTIFICATION_BATCH_PENDING,
                NOTIFICATION_SINGLETON_PENDING,
            )
            with (
                self._planning_unit(project) if looks_up else contextlib.nullcontext([False])
            ) as skipped:
                if creates:
                    load_roles = self._unit_roles(project, load_roles)
                    remaining, first_comment = await self._coalesce_creation(
                        project, event, load_roles
                    )
                    if remaining is None:
                        again = True
                        continue
                    creation_comments[event.id] = first_comment
                if event.notification_state == NOTIFICATION_BATCH_PENDING:
                    try:
                        batch = notification_batch(event)
                    except EnvelopeDecodeError:
                        await self._settle_all([event], NOTIFICATION_SKIPPED)
                        continue
                    load_roles = self._unit_roles(project, load_roles)
                    again |= await self._deliver_batch(project, batch, event)
                elif event.notification_state == NOTIFICATION_SINGLETON_PENDING:
                    load_roles = self._unit_roles(project, load_roles)
                    again |= await self._deliver_singleton(project, event, load_roles)
                elif self._clock() - event.created_at >= NO_ROUTER_MAX_AGE_SECONDS:
                    await self._settle_all([event], NOTIFICATION_SKIPPED, Decision("expired"))
                    self._forget_batch(self._singleton_retry_key(event))
                elif (
                    not self._digest_due(event)
                    or self._clock()
                    < self._retry_at.get(self._singleton_retry_key(event), (0, 0.0))[1]
                ):
                    again = True
                else:
                    window, _ = self._digest_window(event)
                    key = (event.actor.user_id, window, event.created_at // window)
                    groups.setdefault(key, []).append(event)
            again |= skipped[0]
        for group in groups.values():
            with self._planning_unit(project) as skipped:
                if not await asyncio.to_thread(self._batch_writes_enabled):
                    again = True
                    continue
                actor = TurnActor(group[0].actor.user_id)
                if await asyncio.to_thread(turn_level, self._runtime, project, actor) is None:
                    await self._settle_all(group, NOTIFICATION_SKIPPED, Decision("lost_access"))
                    continue
                load_roles = self._unit_roles(project, load_roles)
                try:
                    router = await asyncio.to_thread(self._router, project, load_roles)
                except SessionLookupUnavailableError:
                    # The whole group waits on the router, so each event backs off on its own key.
                    _logger.warning(
                        "Session lookup unavailable for the router (%d events)", len(group)
                    )
                    for event in group:
                        self._defer_batch(self._singleton_retry_key(event))
                    again = True
                    continue
                if router is None:
                    # The router is stopped, archived or missing, which can last until a Start, so
                    # each event waits out its backoff before the router is resolved again.
                    _record_outcome("deferred", "no_taker")
                    for event in group:
                        self._defer_batch(self._singleton_retry_key(event))
                    again = True
                    continue
                own_events = [event for event in group if event.actor.session_id == router.id]
                await self._settle_all(
                    own_events,
                    NOTIFICATION_SKIPPED,
                    Decision("routine", session_role(router), "Router's own digest skipped"),
                )
                group = [event for event in group if event.actor.session_id != router.id]
                if not group:
                    continue
                again |= await self._reserve_digest(
                    project, group, router.id, load_roles, creation_comments
                )
            again |= skipped[0]
        return again

    async def _reserve_digest(
        self,
        project: Project,
        events: list[TicketEvent],
        session_id: str,
        load_roles: _HopRoles,
        creation_comments: dict[str, str | None] | None = None,
    ) -> bool:
        if not await asyncio.to_thread(self._batch_writes_enabled):
            return True
        if (
            len(events) == 1
            and self._clock()
            < self._retry_at.get(self._singleton_retry_key(events[0]), (0, 0.0))[1]
        ):
            return True
        try:
            batch = await to_thread_joined(
                self._runtime.tickets.reserve_notification_batch,
                events,
                session_id=session_id,
                text=ticket_batch_turn(events, _sender_names(await asyncio.to_thread(load_roles))),
                creation_comments=creation_comments,
            )
        except TicketValueTooLargeError:
            if len(events) > 1:
                again = False
                middle = len(events) // 2
                for part in (events[:middle], events[middle:]):
                    again |= await self._reserve_digest(
                        project, part, session_id, load_roles, creation_comments
                    )
                return again
            event = events[0]
            try:
                reserved = await to_thread_joined(
                    self._runtime.tickets.reserve_notification_singleton,
                    event,
                    session_id=session_id,
                    first_comment_id=(creation_comments or {}).get(event.id),
                )
            except EnvelopeWorkspaceError:
                raise
            except (
                TicketStoreError,
                SQLAlchemyError,
                EnvelopeDecodeError,
                EnvelopeCipherUnavailableError,
            ):
                _logger.warning("Could not reserve singleton notification %s", event.id)
                self._defer_batch(self._singleton_retry_key(event))
                return True
            if reserved is None:
                self._back_off_unresolved(self._singleton_retry_key(event))
                return True
            return await self._deliver_singleton(project, reserved, load_roles)
        except EnvelopeWorkspaceError:
            raise
        except (
            TicketStoreError,
            SQLAlchemyError,
            EnvelopeDecodeError,
            EnvelopeCipherUnavailableError,
        ):
            _logger.warning("Could not reserve digest notifications (%d events)", len(events))
            for event in events:
                self._defer_batch(self._singleton_retry_key(event))
            return True
        if batch is None:
            for event in events:
                self._back_off_unresolved(self._singleton_retry_key(event))
            return True
        return await self._deliver_batch(project, batch, events[0])

    @staticmethod
    def _singleton_input_id(event: TicketEvent | PendingNotification) -> str:
        key = f"factory-digest-singleton-v1:{event.workspace_id}:{event.project_id}:{event.id}"
        return hashlib.sha256(key.encode()).hexdigest()[:32]

    def _singleton_retry_key(
        self, event: TicketEvent | PendingNotification
    ) -> tuple[int, str, str]:
        return event.workspace_id, event.project_id, self._singleton_input_id(event)

    async def _deliver_batch(
        self, project: Project, batch: NotificationBatch, source: TicketEvent | None = None
    ) -> bool:
        return await self._deliver_digest(project, batch, batch.input_id, source=source)

    async def _deliver_singleton(
        self, project: Project, event: TicketEvent, load_roles: _HopRoles
    ) -> bool:
        retry_key = self._singleton_retry_key(event)
        input_id = retry_key[2]
        if self._waiting_for_retry(retry_key, event.created_at, {}):
            return True
        try:
            if self._board_scan_delivery is not None and event.actor.agent_id == SYSTEM_ACTOR:
                recipient = notification_singleton_recipient(event, allow_remote=True)
            else:
                recipient = notification_singleton_recipient(event)
        except EnvelopeDecodeError:
            recipient = None
        capacity: dict[str, dict[str, int]] = (
            event.payload.get(BATCH_PAYLOAD_KEY, {}).get("immediate_route", {}).get("capacity", {})
            if recipient is not None
            else {}
        )
        budget = capacity.get(recipient, {}) if recipient is not None else {}
        if self._waiting_for_retry(retry_key, event.created_at, budget):
            return True
        expired = self._clock() >= self._admission_deadline(event.created_at, budget)
        if recipient is None:
            if expired:
                settled = await to_thread_joined(
                    self._runtime.tickets.set_notification_state,
                    event,
                    NOTIFICATION_SKIPPED,
                    expected=NOTIFICATION_SINGLETON_PENDING,
                )
                if settled:
                    record_skip(event, "expired")
                self._forget_batch(retry_key)
                return False
            self._defer_batch(retry_key)
            return True
        # Names come only from roles this pass already read; a cold pass names senders by session.
        roles = load_roles.read_so_far()
        try:
            text = ticket_batch_turn([event], _sender_names(roles) if roles is not None else None)
        except TicketValueTooLargeError:
            # No digest can hold this event, so retrying would fail on every pass.
            settled = await to_thread_joined(
                self._runtime.tickets.set_notification_state,
                event,
                NOTIFICATION_SKIPPED,
                expected=NOTIFICATION_SINGLETON_PENDING,
            )
            if settled:
                record_skip(event, message="Ticket activity too large for a digest")
            self._forget_batch(retry_key)
            return False
        batch = NotificationBatch(
            event.workspace_id,
            event.project_id,
            event.actor.user_id,
            recipient,
            ((event.ticket_id, event.id),),
            text,
            event.created_at,
            capacity=capacity,
        )
        return await self._deliver_digest(project, batch, input_id, singleton=event)

    async def _settle_digest(
        self, batch: NotificationBatch, state: int, singleton: TicketEvent | None
    ) -> bool:
        if singleton is None:
            settled = await to_thread_joined(
                self._runtime.tickets.settle_notification_batch, batch, state
            )
        else:
            settled = await to_thread_joined(
                self._runtime.tickets.set_notification_state,
                singleton,
                state,
                expected=NOTIFICATION_SINGLETON_PENDING,
            )
        return settled

    async def _deliver_digest(
        self,
        project: Project,
        batch: NotificationBatch,
        input_id: str,
        *,
        singleton: TicketEvent | None = None,
        source: TicketEvent | None = None,
    ) -> bool:
        source = singleton or source
        retry_key = (batch.workspace_id, batch.project_id, input_id)
        if input_id in self._attempted_batches:
            return False
        self._attempted_batches.add(input_id)
        if self._waiting_for_retry(
            retry_key, batch.created_at, batch.capacity.get(batch.session_id, {})
        ):
            return True
        actor = TurnActor(batch.user_id)
        access = await asyncio.to_thread(turn_level, self._runtime, project, actor)
        capacities = batch.capacity if await asyncio.to_thread(self._batch_writes_enabled) else {}
        budget = capacities.get(batch.session_id, {})
        expired = self._clock() >= self._admission_deadline(batch.created_at, budget)
        own = singleton is not None and singleton.actor.session_id == batch.session_id
        board_delivery = (
            self._board_scan_delivery
            if singleton is not None and singleton.actor.agent_id == SYSTEM_ACTOR
            else None
        )
        if access is None or expired or own:
            saved = True
            if expired and board_delivery is None:
                if self._unread_backoff_active(retry_key):
                    return True
                # A saved automatic input keeps its normal queue lifecycle after expiry.
                try:
                    saved = await asyncio.to_thread(
                        self._input_saved,
                        project,
                        batch.session_id,
                        input_id,
                    )
                except SessionLookupUnavailableError:
                    self._defer_batch(retry_key)
                    _logger.warning(
                        "Session lookup unavailable for an expired digest (%d events)",
                        len(batch.members),
                    )
                    return True
                except (SQLAlchemyError, EnvelopeCipherUnavailableError):
                    # Unknown whether it was saved, so it isn't settled or counted yet.
                    _logger.warning(
                        "Expired digest receipt unavailable (%d events)", len(batch.members)
                    )
                    self._back_off_unresolved(retry_key)
                    return True
                except ValueError:
                    # Retrying can't repair a damaged receipt, so settle it without counting.
                    _logger.warning(
                        "Expired digest receipt unreadable (%d events)", len(batch.members)
                    )

            refused = self._latest_delivery.get(retry_key) is False
            settled = await self._settle_digest(batch, NOTIFICATION_SKIPPED, singleton)
            if settled:
                record_skip(
                    source, "lost_access" if access is None else "expired" if expired else None
                )
            self._forget_batch(retry_key)
            if (
                settled
                and expired
                and refused
                and not saved
                and access is not None
                and not own
                and self._counts_expired
            ):
                try:
                    session = await asyncio.to_thread(
                        self._project_session, project, batch.session_id, label_keys=()
                    )
                    store = self._runtime.conversation_store
                    if session is not None and store is not None:
                        from omnigent.stores.automatic_updates import record_expired_automatic

                        await asyncio.to_thread(
                            record_expired_automatic,
                            store,
                            session.id,
                            trigger=input_id,
                            since=batch.created_at,
                        )
                except SessionLookupUnavailableError:
                    _logger.warning("Session lookup unavailable for an expired digest count")
                except Exception:
                    _logger.exception("Unable to count an expired digest")
            return False
        if board_delivery is not None:
            if self._board_deliveries >= REMINDERS_PER_PASS or not await asyncio.to_thread(
                self._enabled
            ):
                return True
            self._board_deliveries += 1
            # Leave the next ownership poll's budget for untried reminders.
            self._defer_batch(retry_key, minimum_delay=2 * LEASE_POLL_SECONDS)
            reminder = TurnDeliveryRequest(
                workspace_id=batch.workspace_id,
                project_id=batch.project_id,
                stable_id=input_id,
                text=batch.text,
                user_id=batch.user_id,
                automatic="ticket_update",
            )
            try:
                outcome = await board_delivery.deliver(project, (batch.session_id,), reminder)
            except Exception:  # noqa: BLE001 - Leave the reservation pending without hook data.
                _record_outcome("failed")
                return True
            if outcome not in ("delivered", "refused"):
                return True
            state = NOTIFICATION_QUEUED if outcome == "delivered" else NOTIFICATION_SKIPPED
            settled = await self._settle_digest(batch, state, singleton)
            self._forget_batch(retry_key)
            if settled and outcome == "delivered":
                _record_outcome("delivered")
            elif settled:
                record_skip(singleton)
            return False
        try:
            session = await asyncio.to_thread(self._project_session, project, batch.session_id)
        except SessionLookupUnavailableError:
            self._defer_batch(retry_key)
            _logger.warning(
                "Session lookup unavailable for a digest (%d events)", len(batch.members)
            )
            return True
        if session is None and singleton is not None:
            if await self._settle_digest(batch, NOTIFICATION_SKIPPED, singleton):
                record_skip(singleton, "no_taker")
            self._forget_batch(retry_key)
            return False
        accepted = None
        self._latest_delivery[retry_key] = None
        self._defer_batch(retry_key)
        if session is not None:
            try:
                accepted = await self._deliver_bounded(
                    source,
                    session,
                    batch.text,
                    actor=actor,
                    stable_id=input_id,
                    automatic="ticket_update",
                )
            except FactoryDeliveryDeferred as exc:
                if not await asyncio.to_thread(self._batch_writes_enabled):
                    _record_outcome("failed")
                elif budget or self._clock() < batch.created_at + PENDING_MAX_AGE_SECONDS:
                    await to_thread_joined(
                        self._runtime.tickets.defer_notification_capacity,
                        singleton if singleton is not None else batch,
                        {
                            batch.session_id: self._capacity_retry_budget(
                                batch.created_at, self._clock(), exc.retry_after
                            )
                        },
                    )
                return True
            except Exception:
                _record_outcome("failed")
                raise
            if accepted is not None:
                _record_outcome("delivered" if accepted else "failed")
        if retry_key in self._retry_at:
            self._latest_delivery[retry_key] = accepted
        if accepted is True:
            await self._settle_digest(batch, NOTIFICATION_QUEUED, singleton)
            self._forget_batch(retry_key)
            return False
        return True

    def _waiting_for_retry(
        self, retry_key: tuple[int, str, str], created_at: int, budget: Mapping[str, int]
    ) -> bool:
        now = self._clock()
        return now < self._admission_deadline(created_at, budget) and now < max(
            self._retry_at.get(retry_key, (0, 0.0))[1], budget.get("retry_at", 0)
        )

    def _forget_batch(self, retry_key: tuple[int, str, str]) -> None:
        self._retry_at.pop(retry_key, None)
        self._latest_delivery.pop(retry_key, None)

    def _defer_batch(self, retry_key: tuple[int, str, str], *, minimum_delay: float = 0) -> None:
        attempts = self._retry_at.get(retry_key, (0, 0.0))[0] + 1
        delay = retry_delay(attempts, base_seconds=RETRY_SECONDS, max_seconds=RETRY_MAX_SECONDS)
        self._retry_at[retry_key] = (attempts, self._clock() + max(delay, minimum_delay))
        self._retry_at.move_to_end(retry_key)
        while len(self._retry_at) > CANDIDATE_CURSORS_MAX:
            expired_id, _ = self._retry_at.popitem(last=False)
            self._latest_delivery.pop(expired_id, None)

    def _back_off_unresolved(self, retry_key: tuple[int, str, str]) -> None:
        """Delay a retry that made no progress after a hook read; base retries on the next pass."""
        if self._resolve_sessions is not None:
            self._defer_batch(retry_key)

    @staticmethod
    def _admission_deadline(created_at: int, budget: Mapping[str, int]) -> int:
        return min(
            created_at + 2 * RECEIPT_MAX_AGE,
            budget.get("until", created_at + PENDING_MAX_AGE_SECONDS),
        )

    @staticmethod
    def _capacity_retry_budget(created_at: int, now: float, retry_after: int) -> tuple[int, int]:
        hard_deadline = created_at + 2 * RECEIPT_MAX_AGE
        retry_at = min(hard_deadline, int(now) + max(retry_after, int(RETRY_MAX_SECONDS)))
        return retry_at, min(hard_deadline, retry_at + DELIVERY_RETRY_WINDOW)

    async def _event(
        self,
        project: Project,
        event: TicketEvent,
        decision: Decision | None = None,
    ) -> tuple[TicketEvent, int] | None:
        decision = decision or Decision()
        metadata = event.payload.get(BATCH_PAYLOAD_KEY, {})
        if (
            AGENT_MENTIONS_KEY in metadata
            or metadata.get("immediate_route", {}).get("current")
            or event.kind != "comment"
            or not _agent_authored(event)
            or event.notification_state != NOTIFICATION_PENDING
            or self._clock() >= event.created_at + PENDING_MAX_AGE_SECONDS
            or "@" not in str(event.payload.get("text") or "")
        ):
            return await self._primary_event(project, event, decision)
        if not await asyncio.to_thread(self._mentions_enabled):
            return await self._primary_event(project, event, decision)

        retry_key = None
        retry = None
        if self._mention_retry_at and not metadata.get("immediate_route"):
            retry_key = self._singleton_retry_key(event)
            retry = self._mention_retry_at.get(retry_key)
            if retry and self._clock() < min(retry[1], event.created_at + PENDING_MAX_AGE_SECONDS):
                return None

        sessions: dict[tuple[str, str | None], Conversation | None] = {}
        token = None
        if self._resolve_sessions is None and not metadata.get("immediate_route"):
            if "_role_session" not in self.__dict__:
                self._role_session = self._observed_role_session
            token = _OBSERVED_ROLE_SESSIONS.set(sessions)
        try:
            result = await self._primary_event(project, event, decision)
        finally:
            if token is not None:
                _OBSERVED_ROLE_SESSIONS.reset(token)
        # The primary transport can outlast either gate.
        if await asyncio.to_thread(self._mentions_enabled):
            result = await self._agent_mentions(project, event, result, sessions, decision)
        if retry_key is not None and self._mention_retry_at.get(retry_key) == retry:
            self._mention_retry_at.pop(retry_key, None)
        return result

    async def _primary_event(
        self,
        project: Project,
        event: TicketEvent,
        decision: Decision,
    ) -> tuple[TicketEvent, int] | None:
        """Return the latest observed event and its settlement, if still ours to settle."""
        writes_enabled = await asyncio.to_thread(self._batch_writes_enabled)
        route = (
            event.payload.get(BATCH_PAYLOAD_KEY, {}).get("immediate_route", {})
            if writes_enabled
            else {}
        )

        # Ambiguous peers keep their original cutoff; only capacity refusals extend it.
        def recipient_deadline(session_id: str) -> int:
            return self._admission_deadline(
                event.created_at, route.get("capacity", {}).get(session_id, {})
            )

        capacities = route.get("capacity", {})
        deadline = max(
            [
                event.created_at + PENDING_MAX_AGE_SECONDS,
                *[recipient_deadline(session_id) for session_id in capacities],
            ]
        )
        if self._clock() >= deadline:
            state = await self._expired_handoff(project, event)
            decision.reason = "expired"
            if capacities:
                decision.message = "Ticket event skipped after receipt admission deadline"
            return (event, state) if state is not None else None
        now = self._clock()
        unfinished = [
            item["session"]
            for item in (route.get("current") or {}).get("deliveries", [])
            if item["session"] not in route.get("done", {})
            and now < recipient_deadline(item["session"])
        ]
        if unfinished and all(
            now < capacities.get(session_id, {}).get("retry_at", 0) for session_id in unfinished
        ):
            return None
        if event.kind in ("created", "comment"):
            remaining, _ = await self._coalesce_creation(
                project, event, self._pass_roles_for(project)
            )
            if remaining is None:
                return None
            event = remaining
        roles = self._pass_roles_for(project)
        route = (
            event.payload.get(BATCH_PAYLOAD_KEY, {}).get("immediate_route", {})
            if writes_enabled
            else {}
        )
        current = route.get("current")
        if current:
            # Resume the reservation before resolving its unfinished recipients.
            plan = _Plan(
                [[]],
                automatic=current["automatic"],
                relay=current["relay"],
                hold=current["hold"],
            )
        else:
            plan = await asyncio.to_thread(self._plan, project, event, roles, decision)
        if isinstance(plan, int):
            return event, NOTIFICATION_QUEUED if any(route.get("done", {}).values()) else plan
        actor = TurnActor(event.actor.user_id)
        if await asyncio.to_thread(turn_level, self._runtime, project, actor) is None:
            decision.reason = "lost_access"
            decision.missed.clear()
            return event, NOTIFICATION_SKIPPED

        def reserve(event: TicketEvent, proposed: dict[str, Any]) -> TicketEvent | None:
            return self._runtime.tickets.reserve_notification_route(
                event, proposed, notices=self._claim_notices(event, decision, decision.missed)
            )

        found_tier = False
        tiers = iter(plan.tiers)
        while (tier := await asyncio.to_thread(lambda: next(tiers, _NO_TAKER))) is not None:
            if tier is _NO_TAKER:
                break
            if not tier and not current:
                continue
            found_tier = True
            proposed: dict[str, Any] = {
                "deliveries": [
                    {
                        "session": delivery.session.id,
                        "text": delivery.text,
                        "worker": delivery.worker,
                    }
                    for delivery in tier
                ],
                "automatic": plan.automatic,
                "relay": plan.relay,
                "hold": plan.hold,
                **({"after": tier[0].after} if tier and tier[0].after else {}),
                **({"router": plan.router_id} if plan.router_id else {}),
            }
            if await asyncio.to_thread(self._batch_writes_enabled):
                reserved = await to_thread_joined(reserve, event, proposed)
                if reserved is None:
                    return None
                event = reserved
                route = event.payload[BATCH_PAYLOAD_KEY].get("immediate_route", {})
                current = route.get("current")
                known = route.get("done", {})
                recipients = {item["session"] for item in (current or {}).get("deliveries", [])}
                accepted_elsewhere = {
                    session_id
                    for session_id, saved in known.items()
                    if saved and session_id not in recipients
                }
                if accepted_elsewhere and not (current or proposed)["hold"]:
                    handoff = event.payload.get(HANDOFF_PAYLOAD_KEY, {})
                    workers = {*handoff.get("pending", []), *handoff.get("answered", [])}
                    return (
                        event,
                        NOTIFICATION_AWAITING_WORKER
                        if accepted_elsewhere & workers
                        else NOTIFICATION_QUEUED,
                    )
                if not current:
                    continue
                tier, outcomes = await asyncio.to_thread(
                    self._route_deliveries,
                    project,
                    current,
                    known,
                    tier,
                    event,
                    {
                        item["session"]
                        for item in current["deliveries"]
                        if self._clock() < recipient_deadline(item["session"])
                        and self._clock()
                        >= route.get("capacity", {}).get(item["session"], {}).get("retry_at", 0)
                    },
                )
            else:
                current, known, outcomes = proposed, {}, {}
            taken = {
                item["session"]
                for item in current["deliveries"]
                if known.get(item["session"]) is True or outcomes.get(item["session"]) is True
            }
            if event.kind == "comment" and event.actor.session_id is None and (tier or taken):
                # Claim router comments too, so a concurrent pair cannot also own them.
                workers = [
                    item["session"]
                    for item in current["deliveries"]
                    if item["worker"]
                    and outcomes.get(item["session"], known.get(item["session"])) is not False
                ]
                if workers or await asyncio.to_thread(self._batch_writes_enabled):
                    claimed_state = (
                        NOTIFICATION_HANDOFF_PENDING if workers else NOTIFICATION_ROUTER_PENDING
                    )
                    if workers or event.notification_state != claimed_state:
                        handoff_started = await to_thread_joined(
                            self._runtime.tickets.set_notification_state,
                            event,
                            claimed_state,
                            worker_session_ids=workers or None,
                        )
                        if not handoff_started:
                            return None
                        # A frozen route resumes without looking up the missing roles again.
                        if event.notification_state == NOTIFICATION_PENDING:
                            decision.record_misses(event)
                        event = replace(event, notification_state=claimed_state)
            pending = False
            ambiguous_recipients: set[str] = set()
            capacity_deferrals: dict[str, tuple[int, int]] = {}
            for delivery in tier:
                if self._clock() >= recipient_deadline(delivery.session.id):
                    continue
                stable_id = delivery_id(event, delivery.session.id)
                if stable_id in self._held_deliveries:
                    # Accepted on an earlier pass while the event was held.
                    taken.add(delivery.session.id)
                    outcomes[delivery.session.id] = True
                    continue
                attempt = asyncio.create_task(
                    observed_turn(
                        self._deliver,
                        event,
                        delivery.session,
                        delivery.text,
                        actor=actor,
                        stable_id=stable_id,
                        automatic=current["automatic"],
                    )
                )
                if _DELIVERY_DEADLINE.get() is None:
                    self._poll_delivery_tasks[attempt] = project.id
                else:
                    self._push_delivery_tasks.add(attempt)
                attempt.add_done_callback(self._delivery_finished)
                try:
                    accepted = await asyncio.wait_for(
                        asyncio.shield(attempt),
                        timeout=_delivery_deadline(),
                    )
                except asyncio.CancelledError:
                    # Losing one project's poll attempt must not cancel the whole pass.
                    caller = asyncio.current_task()
                    if attempt.cancelled() and caller is not None and not caller.cancelling():
                        return None
                    raise
                except FactoryDeliveryDeferred as exc:
                    accepted = None
                    if await asyncio.to_thread(self._batch_writes_enabled):
                        if (
                            delivery.session.id in route.get("capacity", {})
                            or self._clock() < event.created_at + PENDING_MAX_AGE_SECONDS
                        ):
                            capacity_deferrals[delivery.session.id] = self._capacity_retry_budget(
                                event.created_at, self._clock(), exc.retry_after
                            )
                except TimeoutError:
                    _logger.warning("Ticket event delivery timed out for %s", event.id)
                    _record_outcome("failed")
                    accepted = None
                except Exception:
                    _record_outcome("failed")
                    raise
                finally:
                    if not attempt.done():
                        attempt.cancel()
                if accepted is not None:
                    _record_outcome("delivered" if accepted else "failed")
                if accepted is None:
                    ambiguous_recipients.add(delivery.session.id)
                    pending = True
                else:
                    outcomes[delivery.session.id] = accepted
                    if accepted:
                        taken.add(delivery.session.id)
                        if current["relay"]:
                            self._record_relay(event)
                        if current["hold"]:
                            self._remember_held(stable_id)
            if capacity_deferrals and await asyncio.to_thread(self._batch_writes_enabled):
                retained = await to_thread_joined(
                    self._runtime.tickets.defer_notification_capacity, event, capacity_deferrals
                )
                if not isinstance(retained, TicketEvent):
                    return None
                event = retained
                route = event.payload[BATCH_PAYLOAD_KEY]["immediate_route"]
            if (outcomes or route.get("current")) and await asyncio.to_thread(
                self._batch_writes_enabled
            ):
                if outcomes:
                    recorded = await to_thread_joined(
                        self._runtime.tickets.record_notification_route_outcomes,
                        event,
                        current,
                        outcomes,
                    )
                    if recorded is None:
                        return None
                    event = recorded
                route = event.payload[BATCH_PAYLOAD_KEY]["immediate_route"]
                done = route.get("done", {})
                taken = {
                    item["session"]
                    for item in current["deliveries"]
                    if done.get(item["session"]) is True
                }
                pending = bool(route.get("current")) and any(
                    item["session"] not in done
                    and (
                        item["session"] in ambiguous_recipients
                        or self._clock() < recipient_deadline(item["session"])
                    )
                    for item in current["deliveries"]
                )
            # Another replica may own a preferred responder or a mentioned role.
            # Keep the event pending; stable delivery IDs deduplicate the accepted turns.
            if pending or current["hold"]:
                return None
            if taken:
                person = event.kind == "comment" and event.actor.session_id is None
                worker = person and any(
                    item["worker"] and item["session"] in taken for item in current["deliveries"]
                )
                return event, NOTIFICATION_AWAITING_WORKER if worker else NOTIFICATION_QUEUED
        done = (
            event.payload.get(BATCH_PAYLOAD_KEY, {}).get("immediate_route", {}).get("done", {})
            if await asyncio.to_thread(self._batch_writes_enabled)
            else {}
        )
        if any(done.values()) and not plan.hold:
            return event, NOTIFICATION_QUEUED
        if tier is _NO_TAKER and plan.notice is not None:
            await self._send_notice(event, plan.notice)
        if (
            not found_tier
            and (event.workspace_id, event.project_id, event.id) not in self._candidate_cursors
        ):
            _record_outcome("deferred", "no_taker")
        return None

    def _remember_held(self, stable_id: str) -> None:
        self._held_deliveries[stable_id] = None
        while len(self._held_deliveries) > CANDIDATE_CURSORS_MAX:
            self._held_deliveries.popitem(last=False)

    async def _send_notice(self, event: TicketEvent, notice: _Delivery) -> None:
        """Send *notice* about a pending *event* until it's delivered or refused.

        A deferred or failed send waits out the retry backoff, then is tried on a later pass.
        """
        stable_id = notice_delivery_id(event, notice.session.id)
        if stable_id in self._held_deliveries:
            return
        # Its own key: the notice id hashes a different prefix than event and digest ids.
        retry_key = (event.workspace_id, event.project_id, stable_id)
        if self._clock() < self._retry_at.get(retry_key, (0, 0.0))[1]:
            return
        # A missed router advisory must not generate its own ticket notice.
        taken = await self._send_mention(event, notice, stable_id, Decision())
        if taken == "cancelled":
            return
        if taken is None:
            self._defer_batch(retry_key)
            return
        self._forget_batch(retry_key)
        self._remember_held(stable_id)
        if taken:
            # Charged like a relay, so a ticket's notices share its relay budget.
            self._record_relay(event)

    def _route_deliveries(
        self,
        project: Project,
        route: dict[str, Any],
        done: dict[str, bool],
        proposed: list[_Delivery] | None = None,
        event: TicketEvent | None = None,
        eligible_ids: set[str] | None = None,
    ) -> tuple[list[_Delivery], dict[str, bool]]:
        """Resolve frozen recipients without consulting their current roles or routing."""
        sessions = {delivery.session.id: delivery.session for delivery in proposed or []}
        # One lookup names every destination the resume still needs.
        self._prefetch_sessions(
            project,
            [
                item["session"]
                for item in route["deliveries"]
                if item["session"] not in done
                and item["session"] not in sessions
                and (eligible_ids is None or item["session"] in eligible_ids)
            ],
        )
        deliveries = []
        outcomes = {}
        for item in route["deliveries"]:
            if item["session"] in done:
                continue
            if eligible_ids is not None and item["session"] not in eligible_ids:
                continue
            destination = session = sessions.get(item["session"])
            if session is None and self._lookup_in_use(project, item["session"]):
                destination = self._lookup_session(
                    project, item["session"], label_keys=(CLOSED_LABEL_KEY,)
                )
                session = self._runtime.eligible_project_session(project, destination)
            elif session is None:
                store = self._runtime.conversation_store
                destination = (
                    store.get_conversation(item["session"], label_keys=(CLOSED_LABEL_KEY,))
                    if store is not None
                    else None
                )
                session = self._runtime.eligible_project_session(project, destination)
            if session is None:
                outcomes[item["session"]] = (
                    event is not None
                    and self._runtime.notification_input_saved(
                        project, destination, delivery_id(event, item["session"])
                    )
                )
            else:
                deliveries.append(_Delivery(session, item["text"], item["worker"]))
        return deliveries, outcomes

    async def _expired_handoff(
        self, project: Project, event: TicketEvent | PendingNotification
    ) -> int | None:
        if event.notification_state != NOTIFICATION_HANDOFF_PENDING:
            return NOTIFICATION_SKIPPED
        retry_key = self._singleton_retry_key(event)
        if self._unread_backoff_active(retry_key):
            return NOTIFICATION_HANDOFF_PENDING

        def recover_state(current: TicketEvent) -> int:
            handoff = current.payload.get(HANDOFF_PAYLOAD_KEY, {})
            # Runs under the row lock: the lookup answers only from what was read before it.
            for session_id in handoff.get("pending", []):
                if self._input_saved(
                    project,
                    session_id,
                    delivery_id(current, session_id),
                    may_call=False,
                ):
                    return NOTIFICATION_AWAITING_WORKER
            if (
                handoff.get("pending")
                and self._clock() - current.created_at
                < PENDING_MAX_AGE_SECONDS + HANDOFF_SAVE_GRACE_SECONDS
            ):
                return NOTIFICATION_HANDOFF_PENDING
            # A database save stuck past the grace can still land after settlement;
            # its reply then goes to agents instead of the person.
            if handoff.get("answered"):
                return NOTIFICATION_QUEUED
            return NOTIFICATION_SKIPPED

        try:
            if self._resolve_sessions is not None:
                # Reads the handoff's sessions before recovery takes the row lock.
                current = event if isinstance(event, TicketEvent) else await self._current(event)
                handoff = current.payload.get(HANDOFF_PAYLOAD_KEY, {}) if current else {}
                await asyncio.to_thread(
                    self._prefetch_sessions, project, handoff.get("pending", [])
                )
            writes_enabled = await asyncio.to_thread(self._batch_writes_enabled)
            recovered = await to_thread_joined(
                self._runtime.tickets.recover_notification_handoff,
                event,
                recover_state,
                record_retry_reason=writes_enabled,
            )
            if recovered is not None:
                if recovered.state == NOTIFICATION_SKIPPED:
                    record_skip(event, "expired")
                if recovered.state in (
                    NOTIFICATION_SKIPPED,
                    NOTIFICATION_QUEUED,
                    NOTIFICATION_AWAITING_WORKER,
                ) and _saved_notice_entries(recovered.event):
                    await to_thread_joined(
                        self._publish_notices,
                        project,
                        recovered.event,
                        writes_enabled=writes_enabled,
                    )
        except EnvelopeWorkspaceError:
            raise
        except SessionLookupUnavailableError:
            self._defer_batch(retry_key)
            _logger.warning("Session lookup unavailable for handoff event %s", event.id)
            return NOTIFICATION_HANDOFF_PENDING
        except (SQLAlchemyError, ValueError, EnvelopeDecodeError, EnvelopeCipherUnavailableError):
            _logger.warning("Expired handoff receipt unavailable for event %s", event.id)
            self._back_off_unresolved(retry_key)
            return NOTIFICATION_HANDOFF_PENDING
        return None

    async def _coalesce_creation(
        self, project: Project, event: TicketEvent, load_roles: _HopRoles
    ) -> tuple[TicketEvent | None, str | None]:
        """Return any standalone event still to deliver and the observed first comment ID."""
        if event.actor.session_id or event.actor.agent_id:
            return event, None
        if not await asyncio.to_thread(self._batch_writes_enabled):
            return event, None
        # Both the loop and the push path come here, so a router that can't be read waits out its
        # backoff before any read or lookup. None keeps the event pending.
        if self._unread_backoff_active(self._singleton_retry_key(event)):
            return None, None
        created = await asyncio.to_thread(
            self._runtime.tickets.first_event, project.id, event.ticket_id, "created"
        )
        if created is None or self._clock() - created.created_at >= NO_ROUTER_MAX_AGE_SECONDS:
            return event, None
        comment = await asyncio.to_thread(
            self._runtime.tickets.first_event, project.id, event.ticket_id, "comment"
        )
        first_comment = comment.id if comment is not None else None
        if (
            comment is None
            or event.id not in (created.id, comment.id)
            or created.actor != comment.actor
            or created.actor.session_id
            or created.actor.agent_id
            or created.created_at // PERSON_UPDATE_SECONDS
            != comment.created_at // PERSON_UPDATE_SECONDS
        ):
            return event, first_comment
        candidate = comment if event.kind == "comment" else created
        if candidate.notification_state != event.notification_state:
            return None, first_comment
        if comment.notification_state != NOTIFICATION_PENDING:
            return event, first_comment
        if created.notification_state not in (NOTIFICATION_PENDING, NOTIFICATION_DIGEST_PENDING):
            return event, first_comment
        opened = await asyncio.to_thread(
            self._runtime.tickets.notification_events, [created, comment]
        )
        damaged = [
            candidate
            for candidate in (created, comment)
            if isinstance(opened.get(candidate.id), EnvelopeDecodeError)
        ]
        if damaged:
            await self._settle_all(damaged, NOTIFICATION_SKIPPED)
            return (None if event.id in {item.id for item in damaged} else event), first_comment
        creation_event = opened.get(created.id)
        comment_event = opened.get(comment.id)
        if not isinstance(creation_event, TicketEvent) or not isinstance(
            comment_event, TicketEvent
        ):
            return None, first_comment
        if (
            creation_event.notification_state != created.notification_state
            or comment_event.notification_state != comment.notification_state
        ):
            return None, first_comment
        roles = await asyncio.to_thread(load_roles)
        settings = await asyncio.to_thread(factory_settings, project.config)
        router_id = effective_router(settings, list(roles))
        mentioned = mentioned_roles(
            str(comment_event.payload.get("text") or ""),
            {role.id: role.name for role in roles.values()},
        )
        if set(mentioned) != {router_id}:
            return event, first_comment
        try:
            router = await asyncio.to_thread(
                self._role_session, project, roles.get(router_id or "")
            )
        except SessionLookupUnavailableError:
            _logger.warning("Session lookup unavailable for a creation handoff")
            self._defer_batch(self._singleton_retry_key(event))
            return None, first_comment
        if router is None:
            return event, first_comment
        if (
            await asyncio.to_thread(
                turn_level, self._runtime, project, TurnActor(event.actor.user_id)
            )
            is None
        ):
            return event, first_comment
        names = _sender_names(roles)
        try:
            batch = await to_thread_joined(
                self._runtime.tickets.reserve_notification_batch,
                [creation_event, comment_event],
                session_id=router.id,
                text=ticket_batch_turn([creation_event, comment_event], names),
                creation_comment=True,
            )
        except EnvelopeWorkspaceError:
            raise
        except (
            TicketStoreError,
            SQLAlchemyError,
            EnvelopeDecodeError,
            EnvelopeCipherUnavailableError,
        ):
            # Combining failed; deliver each event on its own lane now.
            _logger.warning("Could not reserve creation handoff for event %s", created.id)
            standalone = await to_thread_joined(
                self._runtime.tickets.set_notification_state,
                comment_event,
                NOTIFICATION_ROUTER_PENDING,
            )
            # A committed pair keeps ownership if it beat the standalone claim.
            if not standalone:
                return None, first_comment
            if event.id == comment_event.id:
                event = replace(event, notification_state=NOTIFICATION_ROUTER_PENDING)
            return event, first_comment
        if batch is not None:
            await self._deliver_batch(project, batch, event)
        # A competing reservation may have won; reload before choosing either lane.
        return None, first_comment

    # ── Planning, on a worker thread ────────────────────────────────────────

    def _plan(
        self,
        project: Project,
        event: TicketEvent,
        load_roles: _HopRoles | None = None,
        decision: Decision | None = None,
    ) -> _Plan | int:
        decision = decision or Decision()
        if event.kind == "output" and _agent_authored(event):
            decision.reason = "routine"
            return NOTIFICATION_SKIPPED
        if event.kind not in ("comment", "updated"):
            return NOTIFICATION_DIGEST_PENDING
        ticket = self._runtime.tickets.get_ticket(project.id, event.ticket_id)
        if ticket is None:
            return NOTIFICATION_SKIPPED
        if event.kind == "comment" and event.actor.session_id is None:
            return self._person_comment(project, ticket, event, decision)
        load_roles = load_roles or self._pass_roles_for(project)
        plan = self._review(project, ticket, event, load_roles, decision)
        if (
            isinstance(plan, int)
            and plan == NOTIFICATION_DIGEST_PENDING
            and self._routine_agent_event(project, event, load_roles)
        ):
            decision.reason = decision.reason or "routine"
            return NOTIFICATION_SKIPPED
        return plan

    def _routine_agent_event(
        self, project: Project, event: TicketEvent, load_roles: _HopRoles
    ) -> bool:
        """Whether an agent's *event* is routine, including review's next check stage.

        Needs-human additions and removals, final updates, mentions of the router, assignee
        changes and other moves past review still wake the router, as does anything this
        doesn't recognize.
        """
        if not _agent_authored(event):
            return False
        payload = event.payload
        if event.kind == "comment":
            escalates = payload.get("final") is True or payload.get("ask")
            if escalates or payload.get("cleared_needs_human"):
                return False
            return not self._mentions_router(project, event, load_roles)
        changes = payload.get("changes")
        if event.kind != "updated" or not isinstance(changes, dict):
            return False
        # Written with the edit, so a missing marker (an older server's event) wakes the router.
        if "labels" in changes and not event.label_routine:
            return False
        if "stage_id" in changes:
            return _routine_stage(
                factory_settings(project.config),
                changes["stage_id"],
                payload.get("previous_stage"),
            )
        return True

    def _mentions_router(
        self, project: Project, event: TicketEvent, load_roles: _HopRoles
    ) -> bool:
        text = str(event.payload.get("text") or "")
        if "@" not in text:
            return False
        roles = load_roles()
        router_id = effective_router(factory_settings(project.config), list(roles))
        return router_id in mentioned_roles(text, {role.id: role.name for role in roles.values()})

    def _roles(self, project: Project) -> dict[str, ProjectIdentity]:
        retired = retired_identities(factory_settings(project.config))
        page = self._runtime.identities.list_identities(project.id, limit=IDENTITY_PAGE_MAX)
        return {role.id: role for role in page.items if role.id not in retired}

    def _role_session(self, project: Project, role: ProjectIdentity | None) -> Conversation | None:
        """The role's session while it still works as the role in this project."""
        if role is None:
            return None
        session = self._project_session(
            project, role.active_session_id, label_keys=(PROJECT_IDENTITY_LABEL_KEY,)
        )
        if session is None or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != role.id:
            return None
        return session

    # Sessions through the deployment's lookup when it is in use, else as the runtime reads them.
    def _project_session(
        self,
        project: Project,
        session_id: str | None,
        *,
        label_keys: tuple[str, ...] | None = None,
    ) -> Conversation | None:
        """*session_id* as :meth:`FactoryRuntime.project_session` decides it, with the same
        eligibility check applied to whatever the deployment's lookup reported.

        :raises SessionLookupUnavailableError: If the lookup couldn't read the session, so
            the event stays pending until its delivery backoff allows another attempt.
        """
        if self._resolve_sessions is None or session_id is None:
            return self._runtime.project_session(project, session_id, label_keys=label_keys)
        session = self._lookup_session(project, session_id, label_keys=label_keys or ())
        return self._runtime.eligible_project_session(project, session)

    def _lookup_session(
        self,
        project: Project,
        session_id: str,
        *,
        label_keys: tuple[str, ...] = (),
        may_call: bool = True,
    ) -> Conversation | None:
        """The session as the deployment's lookup reported it this pass, before eligibility.

        :raises SessionLookupUnavailableError: If the lookup couldn't read the session.
        """
        self._prefetch_sessions(project, [session_id], may_call=may_call)
        known = self._session_scope().cache.get((current_workspace_id(), project.id), {})
        # Null: the lookup isn't in use for this project, so the runtime reads the session.
        if known is None:
            return self._runtime.session_conversation(
                session_id, label_keys=tuple(sorted({CLOSED_LABEL_KEY, *label_keys}))
            )
        session = known.get(session_id, _UNREAD)
        if isinstance(session, _Unread):
            raise SessionLookupUnavailableError("The session lookup is unavailable; retry later")
        return session

    def _lookup_in_use(self, project: Project, session_id: str, *, may_call: bool = True) -> bool:
        """Whether the deployment's lookup answers for *project* in this pass, not the runtime."""
        if self._resolve_sessions is None:
            return False
        self._prefetch_sessions(project, [session_id], may_call=may_call)
        cache = self._session_scope().cache
        return cache.get((current_workspace_id(), project.id), {}) is not None

    def _input_saved(
        self, project: Project, session_id: str, input_id: str, *, may_call: bool = True
    ) -> bool:
        """:meth:`FactoryRuntime.notification_input_saved` for a session the lookup may read."""
        if not self._lookup_in_use(project, session_id, may_call=may_call):
            return self._runtime.notification_input_saved(project, session_id, input_id)
        session = self._lookup_session(project, session_id, may_call=may_call)
        return self._runtime.notification_input_saved(project, session, input_id)

    def _session_scope(self) -> _SessionScope:
        """The cache this call reads: a push's own, so it never shares the pass's answers."""
        push = _PUSH_SESSIONS.get()
        if push is not None:
            return _SessionScope(push, contextlib.nullcontext(), budgeted=False)
        return _SessionScope(self._pass_sessions, self._pass_sessions_lock, budgeted=True)

    def _prefetch_sessions(
        self, project: Project, session_ids: Sequence[str], *, may_call: bool = True
    ) -> None:
        """Look up the sessions this pass or push hasn't yet, in one call. The first call for a
        project in a planning unit also names every role's active session, so a unit usually
        takes one call. A lookup still running when its pass ends, as after a push times out,
        keeps nothing.

        :param may_call: False under a row lock: answers only from what the scope already holds.
        :raises SessionLookupUnavailableError: If the lookup fails, answers nothing for the ids,
            or leaves a session out. Each such session stays unread for the rest of the scope,
            so its callers defer until their backoff is due.
        :raises _SessionLookupBudgetError: If the project's calls for this pass are used up.
        """
        if self._resolve_sessions is None or not session_ids:
            return
        scope = self._session_scope()
        key = (current_workspace_id(), project.id)
        with scope.lock:
            started = key in scope.cache
            known = scope.cache.get(key)
        if started:
            if known is None:
                return
            wanted = [one for one in dict.fromkeys(session_ids) if one not in known]
            if wanted and not may_call:
                raise SessionLookupUnavailableError(_NEEDS_LOOKUP_CALL)
            if not known and may_call:
                # A unit's first read after its answers were dropped names the roles' sessions too.
                wanted = list(dict.fromkeys([*wanted, *self._active_role_sessions(project)]))
        else:
            if not may_call:
                raise SessionLookupUnavailableError(_NEEDS_LOOKUP_CALL)
            self._spend_session_lookup(project, scope, counted=False)
            # Ask before reading the roles, so a pass with the lookup off reads what upstream does.
            try:
                in_use = self._resolve_sessions(project, ())
            except Exception as error:
                self._keep_pass_sessions(scope, key, dict.fromkeys(session_ids, _UNREAD))
                raise SessionLookupUnavailableError(
                    "The session lookup failed; retry later"
                ) from error
            if in_use is None:
                self._keep_pass_sessions(scope, key, None)
                return
            known = {}
            wanted = list(dict.fromkeys([*session_ids, *self._active_role_sessions(project)]))
        if not wanted:
            return
        self._spend_session_lookup(project, scope, counted=True)
        reported: dict[str, Conversation | _Unread | None] | None = None
        try:
            found = self._resolve_sessions(project, wanted)
            if found is not None:
                # A session the lookup left out, or answered under another id, stays unread.
                # Reading the answer is in the guard too: a hook's read error is a lookup failure.
                reported = {one: _reported_session(found, one) for one in wanted}
        except Exception as error:
            self._keep_pass_sessions(scope, key, {**known, **dict.fromkeys(wanted, _UNREAD)})
            raise SessionLookupUnavailableError(
                "The session lookup failed; retry later"
            ) from error
        if reported is None:
            self._keep_pass_sessions(scope, key, {**known, **dict.fromkeys(wanted, _UNREAD)})
            raise SessionLookupUnavailableError("The session lookup answered no sessions")
        self._keep_pass_sessions(scope, key, {**known, **reported})

    def _keep_pass_sessions(
        self,
        scope: _SessionScope,
        key: tuple[int, str],
        sessions: dict[str, Conversation | _Unread | None] | None,
    ) -> None:
        """Keep a lookup's answers in the cache it read. An ended pass rebinds its cache, so a
        late answer lands in a dict nothing reads."""
        with scope.lock:
            scope.cache[key] = sessions

    def _end_pass_sessions(self, key: tuple[int, str] | None = None) -> None:
        """Drop the pass's answers and lookup budget, one project's answers or all. Runs on the
        event loop, so it rebinds: a lookup still on a worker thread writes into the old dict."""
        if key is None:
            self._pass_sessions = {}
            self._pass_lookup_counts = {}
            self._pass_planned_projects = set()
            return
        remaining = dict(self._pass_sessions)
        remaining.pop(key, None)
        self._pass_sessions = remaining

    def _unit_roles(self, project: Project, load_roles: _HopRoles) -> _HopRoles:
        """The roles one planning unit reads. With the lookup on, a unit re-reads its project's
        roles and drops its session answers, so a reassignment or closure since then shows.
        A push drops only its own answers, never the pass's."""
        if self._resolve_sessions is None:
            return load_roles
        key = (current_workspace_id(), project.id)
        self._pass_roles.pop(key, None)
        push_answers = _PUSH_SESSIONS.get()
        if push_answers is not None:
            if push_answers.get(key) is not None:
                push_answers[key] = {}
            return self._pass_roles_for(project)
        # Event loop: rebinds the pass's answers, so a lookup still on a worker thread writes
        # into the old dict. An in-use answer of None stays for the pass.
        answers = dict(self._pass_sessions)
        if answers.get(key) is not None:
            answers[key] = {}
        self._pass_sessions = answers
        return self._pass_roles_for(project)

    def _claim_budget_exemption(self, project: Project) -> contextvars.Token[bool]:
        """Let this planning unit pass the lookup cap if it is the project's first this pass,
        so one unit always progresses; the cap bounds the rest."""
        if self._resolve_sessions is None:
            return _SESSION_CAP_EXEMPT.set(False)
        key = (current_workspace_id(), project.id)
        # Event loop only, so no lock.
        first = key not in self._pass_planned_projects
        self._pass_planned_projects.add(key)
        return _SESSION_CAP_EXEMPT.set(first)

    def _spend_session_lookup(
        self, project: Project, scope: _SessionScope, *, counted: bool
    ) -> None:
        """Refuse a lookup call once the project has used this pass's calls; *counted* calls
        use one. A push's lookups are not budgeted.

        :raises _SessionLookupBudgetError: If the project's calls for this pass are used up.
        """
        if not scope.budgeted:
            return
        key = (current_workspace_id(), project.id)
        with self._pass_sessions_lock:
            used = self._pass_lookup_counts.get(key, 0)
            if used >= MAX_SESSION_LOOKUPS_PER_PROJECT_PER_PASS and not _SESSION_CAP_EXEMPT.get():
                raise _SessionLookupBudgetError(project.id)
            if counted:
                self._pass_lookup_counts[key] = used + 1

    def _person_comment(
        self, project: Project, ticket: Ticket, event: TicketEvent, decision: Decision
    ) -> _Plan:
        if self._resolve_sessions is None:
            roles = self._roles(project)
        else:
            # The unit's listing also serves its active-session reads.
            roles = self._pass_roles_for(project)()
        settings = factory_settings(project.config)
        router_role = roles.get(effective_router(settings, list(roles)) or "")
        router = self._role_session(project, router_role)
        route = (
            event.payload.get(BATCH_PAYLOAD_KEY, {}).get("immediate_route", {})
            if self._batch_writes_enabled()
            else {}
        )
        text = str(event.payload.get("text") or "")
        author = event.actor.user_id

        def delivery(session: Conversation, why: str) -> _Delivery:
            worker = router is None or session.id != router.id
            return _Delivery(session, comment_turn(ticket, author, text, why), worker)

        if route.get("after"):
            workers = self._worker_tiers(
                project,
                ticket,
                event,
                [],
                {router.id if router else None, *route.get("done", {})},
                lambda session: delivery(session, WORKER),
            )
            fallback = [[delivery(router, ROUTER)]] if router is not None else []
            return _Plan(
                chain(workers, fallback), router_id=router.id if router else route.get("router")
            )

        decision.role_names = {role.id: role.name for role in roles.values()}
        mentioned = mentioned_roles(text, decision.role_names)
        if mentioned:
            decision.role_id = mentioned[0] if len(mentioned) == 1 else None
            sessions = [self._role_session(project, roles[role_id]) for role_id in mentioned]
            # A router fallback or another named role may take the turn on its own.
            for role_id, session in zip(mentioned, sessions, strict=True):
                if session is None and event.notification_state == NOTIFICATION_PENDING:
                    decision.missed.append(("no_taker", role_id))
            tier = [delivery(session, MENTIONED) for session in sessions if session is not None]
            away = [[delivery(router, MENTIONED_AWAY)]] if router is not None else []
            return _Plan([tier, *away])
        reviewer = self._role_session(project, roles.get(reviewer_identity(settings) or ""))
        stage = review_stage(settings, project_stages(settings))
        in_review = stage is not None and ticket.stage_id == stage.id
        comments = self._runtime.tickets.recent_events(
            project.id, ticket.id, "comment", before=event.position, limit=_RECENT_COMMENTS
        )
        commenters = _commenters(comments)
        reviewer_id = reviewer.id if reviewer is not None else None
        router_id = router.id if router is not None else None
        order = responder_order(
            asker=self._asker(project, ticket, event),
            # Outside review, the Reviewer's approval is rarely what a person answers.
            latest=next((one for one in commenters if in_review or one != reviewer_id), None),
            assignee=self._assignee_session(project, ticket, roles),
            workers=(),
            router=None,
        )
        tiers = []
        self._prefetch_sessions(project, [session_id for session_id, _ in order])
        for session_id, why in order:
            session = router if router is not None and session_id == router.id else None
            session = session or self._project_session(project, session_id)
            if session is not None:
                tiers.append([delivery(session, why)])
        excluded = {router_id, reviewer_id, *(session_id for session_id, _ in order)}
        workers = self._worker_tiers(
            project, ticket, event, commenters, excluded, lambda session: delivery(session, WORKER)
        )
        fallback = [[delivery(router, ROUTER)]] if router is not None else []
        return _Plan(chain(tiers, workers, fallback), router_id=router_id)

    def _asker(self, project: Project, ticket: Ticket, event: TicketEvent) -> str | None:
        """The agent session whose ask the comment answers, while it's open or the
        comment just answered it."""
        if needs_human(ticket.labels) is None and not event.payload.get("cleared_needs_human"):
            return None
        asks = self._runtime.tickets.recent_events(
            project.id, ticket.id, ASK_EVENT, before=event.position, limit=1
        )
        return asks[0].actor.session_id if asks else None

    def _assignee_session(
        self, project: Project, ticket: Ticket, roles: dict[str, ProjectIdentity]
    ) -> str | None:
        session = self._role_session(project, roles.get(_assigned_identity_id(ticket) or ""))
        return session.id if session is not None else None

    def _worker_tiers(
        self,
        project: Project,
        ticket: Ticket,
        event: TicketEvent,
        commenters: list[str],
        excluded: set[str | None],
        delivery: Callable[[Conversation], _Delivery],
    ) -> Iterator[list[_Delivery] | None]:
        """Stream bounded candidates; a None tier defers fallback until the next pass."""
        recent = self._runtime.tickets.linked_ticket_sessions(project.id, ticket.id, commenters)
        route = (
            event.payload.get(BATCH_PAYLOAD_KEY, {}).get("immediate_route", {})
            if self._batch_writes_enabled()
            else {}
        )
        preferred = list(
            dict.fromkeys(session_id for session_id in commenters if session_id in recent)
        )
        if not route.get("after"):
            self._prefetch_sessions(project, [one for one in preferred if one not in excluded])
        for session_id in [] if route.get("after") else preferred:
            if session_id not in excluded:
                session = self._project_session(project, session_id)
                if session is not None:
                    yield [delivery(session)]
        cursor_key = (event.workspace_id, event.project_id, event.id)
        after = self._candidate_cursors.get(cursor_key)
        if route.get("after"):
            after = min(
                (cursor for cursor in (after, route["after"]) if cursor is not None),
                key=lambda cursor: (int(cursor.split(":", 1)[0]), cursor.split(":", 1)[1]),
            )
        remaining = CANDIDATES_PER_PASS
        while remaining > 0:
            page = self._runtime.tickets.ticket_sessions(
                project.id, ticket.id, after=after, newest_first=True, limit=min(50, remaining)
            )
            self._prefetch_sessions(
                project,
                [
                    link.session_id
                    for link in page.items
                    if link.session_id not in excluded and link.session_id not in recent
                ],
            )
            for link in page.items:
                if link.session_id not in excluded and link.session_id not in recent:
                    session = self._project_session(project, link.session_id)
                    if session is not None:
                        yield [
                            replace(
                                delivery(session), after=f"{link.created_at}:{link.session_id}"
                            )
                        ]
            # Even a page of unavailable sessions yields control to the event loop.
            yield []
            after = page.next_cursor
            if after is None:
                self._candidate_cursors.pop(cursor_key, None)
                return
            remaining -= len(page.items)
            self._candidate_cursors[cursor_key] = after
            self._candidate_cursors.move_to_end(cursor_key)
            while len(self._candidate_cursors) > CANDIDATE_CURSORS_MAX:
                self._candidate_cursors.popitem(last=False)
        yield None

    def _review(
        self,
        project: Project,
        ticket: Ticket,
        event: TicketEvent,
        load_roles: _HopRoles,
        decision: Decision,
    ) -> _Plan | int:
        """Hand a ticket moving into review to each listed reviewer, or pass an agent's
        comment on it between the first reviewer and the worker."""
        settings = factory_settings(project.config)
        stage = review_stage(settings, project_stages(settings))
        reviewer_ids = reviewer_identities(settings)
        if stage is None or not reviewer_ids:
            return NOTIFICATION_DIGEST_PENDING
        changes = event.payload.get("changes")
        moved_to = changes.get("stage_id") if isinstance(changes, dict) else None
        moved_in = event.kind == "updated" and moved_to == stage.id
        if not moved_in and (event.kind != "comment" or ticket.stage_id != stage.id):
            return NOTIFICATION_DIGEST_PENDING
        author = event.actor.session_id
        if moved_in:
            decision.role_id = reviewer_ids[0]
            identity = None
            if len(reviewer_ids) > 1 or self._resolve_sessions is not None:
                identity = load_roles().get(reviewer_ids[0])
            if identity is None and len(reviewer_ids) == 1:
                # Past the listing's first page, a single reviewer is read by id, as base does.
                identity = self._runtime.identities.get_identity(project.id, reviewer_ids[0])
            if identity is not None:
                decision.role_names[identity.id] = identity.name
            first = self._role_session(project, identity)
            if first is None:
                # The move waits for the first reviewer; the others get it in the same pass.
                return _Plan([[]], automatic="ticket_update")
            # Once the ticket has left review, only the first reviewer gets the move.
            extras = reviewer_ids[1:] if ticket.stage_id == stage.id else []
            others = self._reviewer_sessions(project, extras, load_roles) if extras else {}
            deliveries = [
                _Delivery(session, review_turn(ticket, stage.name))
                for session in (first, *others.values())
                if session.id != author
            ]
            # A listed reviewer role not running yet keeps the move pending until it starts.
            waiting = bool(extras) and len(others) < len(
                [identity_id for identity_id in extras if identity_id in load_roles()]
            )
            if not deliveries and not waiting:
                return NOTIFICATION_DIGEST_PENDING
            return _Plan([deliveries], automatic="ticket_update", hold=waiting)
        assert author is not None
        # A relay names its author's role, so it reads the pass's role listing.
        roles = load_roles()
        reviewer = self._role_session(project, roles.get(reviewer_ids[0]))
        # The other listed reviewers' comments go to the worker as the Reviewer's do, never
        # to the first reviewer.
        also_reviewing = self._reviewer_sessions(project, reviewer_ids[1:], load_roles)
        text = str(event.payload.get("text") or "")
        names = {role.id: role.name for role in roles.values()}
        decision.role_names = names
        router_id = effective_router(settings, list(roles))
        from_reviewer = author in also_reviewing or (
            reviewer is not None and author == reviewer.id
        )
        if not from_reviewer:
            kind = _relay_author(roles, author, router_id)
            signed = label_values(ticket.labels)
            reviewed = [signed.get(key, "") for key in _REVIEWED_LABELS]
            ask = relay_ask(
                text,
                author=kind,
                reviewed=reviewed,
                mentioned=reviewer_ids[0] in mentioned_roles(text, names),
            )
            # A worker's or another reviewer's status in review waits for a new head or an
            # ask to wake the Reviewer.
            informational = kind in ("worker", "reviewer") and ask == "info"
            if informational:
                return NOTIFICATION_DIGEST_PENDING
            decision.role_id = reviewer_ids[0]
            if not self._relay_allowed(event):
                decision.reason = "relay_limit"
                return NOTIFICATION_DIGEST_PENDING
            turn = relay_turn(ticket, author, text, author=kind, ask=ask)
            return _Plan([[_Delivery(reviewer, turn)]] if reviewer is not None else [], relay=True)
        if not self._relay_allowed(event):
            decision.reason = "relay_limit"
            return NOTIFICATION_DIGEST_PENDING
        comments = self._runtime.tickets.recent_events(
            project.id, ticket.id, "comment", before=event.position, limit=_RECENT_COMMENTS
        )
        kind = "co_reviewer" if author in also_reviewing else "the_reviewer"
        assignee = _assigned_identity_id(ticket)
        mentions = mentioned_roles(text, names)
        if kind == "co_reviewer" and router_id in mentions:
            # Another reviewer's mention of the router goes to the router's digest.
            return NOTIFICATION_DIGEST_PENDING
        ask = relay_ask(
            text,
            author=kind,
            mentioned=assignee is not None and assignee in mentions,
        )
        turn = relay_turn(ticket, author, text, author=kind, ask=ask)
        router = self._role_session(project, roles.get(router_id or ""))
        excluded = {
            reviewer.id if reviewer is not None else None,
            router.id if router is not None else None,
            *also_reviewing,
        }
        tiers = self._worker_tiers(
            project,
            ticket,
            event,
            _commenters(comments),
            excluded,
            lambda session: _Delivery(session, turn),
        )
        # The router hears about a comment no linked session takes, unless it wrote it.
        notice = (
            _Delivery(router, relay_notice_turn(ticket, event, author=kind), worker=False)
            if router is not None and router.id != author
            else None
        )
        return _Plan(tiers, relay=True, notice=notice)

    def _reviewer_sessions(
        self, project: Project, identity_ids: Sequence[str], load_roles: _HopRoles
    ) -> dict[str, Conversation]:
        """The live sessions of the listed reviewers *identity_ids*, by id and in order.
        Nothing is read when there are none, as in a project with a single reviewer."""
        if not identity_ids:
            return {}
        roles = load_roles()
        sessions = [
            self._role_session(project, roles.get(identity_id)) for identity_id in identity_ids
        ]
        return {session.id: session for session in sessions if session is not None}

    def _relay_allowed(self, event: TicketEvent) -> bool:
        now = self._clock()
        relays = self._relays.setdefault(
            (event.workspace_id, event.project_id, event.ticket_id), deque()
        )
        while relays and now - relays[0][1] >= RELAY_WINDOW_SECONDS:
            relays.popleft()
        return any(event_id == event.id for event_id, _ in relays) or len(relays) < RELAY_LIMIT

    def _record_relay(self, event: TicketEvent) -> None:
        """Charge one accepted event, including retries after a failed outbox update."""
        relays = self._relays.setdefault(
            (event.workspace_id, event.project_id, event.ticket_id), deque()
        )
        if not any(event_id == event.id for event_id, _ in relays):
            relays.append((event.id, self._clock()))

    def _observed_role_session(
        self, project: Project, role: ProjectIdentity | None
    ) -> Conversation | None:
        session = FactoryNotifications._role_session(self, project, role)
        sessions = _OBSERVED_ROLE_SESSIONS.get()
        if sessions is not None and role is not None:
            sessions[role.id, role.active_session_id] = session
        return session

    def _mentions_enabled(self) -> bool:
        # Every API reader must hide notification_batch before we can store claims.
        return self._agent_role_mentions_enabled() and self._batch_writes_enabled()

    def _defer_mention(self, event: TicketEvent) -> None:
        key = self._singleton_retry_key(event)
        attempts = self._mention_retry_at.get(key, (0, 0.0))[0] + 1
        delay = retry_delay(attempts, base_seconds=RETRY_SECONDS, max_seconds=RETRY_MAX_SECONDS)
        self._mention_retry_at[key] = (attempts, self._clock() + delay)
        self._mention_retry_at.move_to_end(key)
        if len(self._mention_retry_at) > CANDIDATE_CURSORS_MAX:
            self._mention_retry_at.popitem(last=False)

    def _mention_candidates(
        self,
        project: Project,
        event: TicketEvent,
        state: int | None,
        load_roles: _HopRoles,
        decision: Decision,
        missed: list[tuple[Reason, str]],
    ) -> tuple[TicketEvent, bool, list[tuple[ProjectIdentity, str]]] | None:
        """Resolve the comment afresh without re-entering primary routing."""
        roles = load_roles.read_so_far()
        if roles is None:
            return None
        settings = factory_settings(project.config)
        names = {role.id: role.name for role in roles.values()}
        decision.role_names = names
        router = effective_router(settings, list(roles))
        reviewers = reviewer_identities(settings)
        author = event.actor.session_id
        assert author is not None
        # Only a skipped comment without a route can address roles outside review.
        route = event.payload.get(BATCH_PAYLOAD_KEY, {}).get("immediate_route", {})
        review_only = state != NOTIFICATION_SKIPPED or bool(route)
        reviewer_author = any(
            roles[r].active_session_id == author for r in reviewers if r in roles
        )
        stages = project_stages(settings)
        review = review_stage(settings, stages)
        if review_only and (reviewer_author or not reviewers or review is None):
            return None

        kind = _relay_author(roles, author, router)
        text = str(event.payload.get("text") or "")
        first = roles.get(reviewers[0]) if reviewers else None
        blocked = {author}
        if router is not None and (session := roles[router].active_session_id):
            blocked.add(session)
        targets = []
        review_targets = []
        decision.mention_order = mentioned_roles(text, names, strict=True)
        for identity_id in decision.mention_order:
            role = roles[identity_id]
            session = role.active_session_id
            if identity_id == router or session in blocked:
                continue
            if session:
                blocked.add(session)
            targets.append(role)
            if first and (role.id == first.id or (session and session == first.active_session_id)):
                continue
            review_targets.append(role)
        if not targets or (review_only and not review_targets):
            return None
        if state is None:
            # A held primary returns no event, even when it wrote a reservation or refusal.
            saved = self._runtime.tickets.notification_event(event)
            if saved is None or saved.notification_state != NOTIFICATION_PENDING:
                return None
            event = saved
            metadata = event.payload.get(BATCH_PAYLOAD_KEY, {})
            if AGENT_MENTIONS_KEY in metadata:
                return None
            route = metadata.get("immediate_route", {})

        # The store verifies this complete route under lock before committing any claim.
        current = (route.get("current") or {}).get("deliveries", [])
        primary = {item["session"] for item in current} | set(route.get("done", {}))
        live = {role.active_session_id for role in roles.values()}
        limit = AGENT_MENTION_LIMIT - len(primary & live)
        if limit <= 0:
            return None
        if primary:
            review_targets = [
                role for role in review_targets if role.active_session_id not in primary
            ]
            if not review_targets:
                return None

        # An empty claim prevents repeated ticket checks when a held review fails revalidation.
        invalidated = (event, False, []) if state is None else None
        ticket = self._runtime.tickets.get_ticket(project.id, event.ticket_id)
        if ticket is None:
            return invalidated
        if turn_level(self._runtime, project, TurnActor(event.actor.user_id)) is None:
            if state is None or state == NOTIFICATION_QUEUED:
                # Access can disappear while the Reviewer transport is pending.
                missed.extend(("lost_access", role.id) for role in review_targets[:limit])
            return invalidated
        stage = stages.get(ticket.stage_id)
        if stage is None or stage.is_complete:
            return invalidated
        # Comments carry no stage snapshot, so any later update invalidates optional routing.
        if ticket.next_event_position > event.position + 1:
            latest = self._runtime.tickets.latest_event(project.id, ticket.id, "updated")
            if latest and latest.position > event.position:
                _logger.info(
                    "Skipping mentions on ticket %s at position %d after update at %d",
                    ticket.id,
                    event.position,
                    latest.position,
                )
                return invalidated

        # Outside review, a listed Reviewer can send or receive a standalone mention.
        if review is None or review.id != stage.id:
            reviewers = []
        standalone = True
        if reviewers:
            if reviewer_author or not review_targets:
                return None
            targets = review_targets
            labels = label_values(ticket.labels)
            ask = relay_ask(
                text,
                author=kind,
                reviewed=[labels.get(key, "") for key in _REVIEWED_LABELS],
                mentioned=reviewers[0] in mentioned_roles(text, names),
            )
            standalone = kind in ("worker", "reviewer") and ask == "info"
        if standalone and review_only:
            return None

        return (
            event,
            standalone,
            [
                (
                    role,
                    relay_turn(
                        ticket,
                        author,
                        text,
                        author=kind,
                        ask="review" if role.id in reviewers else "read",
                    )
                    if reviewers
                    else comment_turn(ticket, f"Session `{author}`", text, MENTIONED),
                )
                # Cap before liveness checks so offline targets cannot amplify session reads.
                for role in targets[:limit]
            ],
        )

    async def _agent_mentions(
        self,
        project: Project,
        event: TicketEvent,
        result: tuple[TicketEvent, int] | None,
        sessions: dict[tuple[str, str | None], Conversation | None],
        decision: Decision,
    ) -> tuple[TicketEvent, int] | None:
        observed, state = result if result else (event, None)
        if (
            AGENT_MENTIONS_KEY in observed.payload.get(BATCH_PAYLOAD_KEY, {})
            or self._clock() >= event.created_at + PENDING_MAX_AGE_SECONDS
        ):
            return result
        missed: list[tuple[Reason, str]] = []
        try:
            prepared = await asyncio.to_thread(
                self._mention_candidates,
                project,
                observed,
                state,
                self._pass_roles_for(project),
                decision,
                missed,
            )
        except Exception:  # noqa: BLE001 - Optional routing must preserve the primary result.
            log_notice(event, "Lost optional routing")
            if result is not None:
                return result
            prepared = observed, False, []
        if prepared is None:
            decision.missed.extend(missed)
            return result
        observed, standalone, candidates = prepared
        deliveries: dict[str, _Delivery] = {}
        lost = False
        if not self._mention_allowed(event, RELAY_LIMIT):
            missed.extend(("relay_limit", role.id) for role, _ in candidates)
            candidates = []
        for role, text in candidates:
            try:
                # A primary turn can outlive the session or its assignment.
                key = (role.id, role.active_session_id)
                if state == NOTIFICATION_SKIPPED and key in sessions:
                    session = sessions[key]
                else:
                    session = await asyncio.to_thread(self._role_session, project, role)
            except (
                _SessionLookupBudgetError,
                SessionLookupUnavailableError,
                SQLAlchemyError,
                EnvelopeCipherUnavailableError,
            ) as error:
                if standalone:
                    if isinstance(
                        error, (_SessionLookupBudgetError, SessionLookupUnavailableError)
                    ):
                        raise
                    log_notice(event, "Optional lookup unavailable", role.id)
                    if self._resolve_sessions is None:
                        self._defer_mention(event)
                    return None
                log_notice(event, "Lost optional delivery", role.id)
                lost = True
                deliveries.clear()
                break
            except Exception:  # noqa: BLE001 - Lookup errors may contain private input.
                log_notice(event, "Lost optional lookup", role.id)
                if result is not None:
                    return result
                deliveries.clear()
                break
            if session is not None:
                deliveries[mention_delivery_id(event, session.id)] = _Delivery(session, text)
            else:
                missed.append(("no_taker", role.id))
        if not deliveries and result is not None and not lost:
            # A standalone miss is the event's skip, not a second skipped delivery.
            if standalone and missed:
                decision.reason, decision.role_id = missed.pop(0)
            decision.missed.extend(missed)
            return result
        try:
            return await self._send_mentions(
                observed, standalone, deliveries, result, missed, decision
            )
        except Exception:  # noqa: BLE001 - A claim failure cannot reopen primary delivery.
            log_notice(event, "Optional delivery failed")
            return result

    async def _send_mentions(
        self,
        event: TicketEvent,
        standalone: bool,
        deliveries: dict[str, _Delivery],
        result: tuple[TicketEvent, int] | None,
        missed: list[tuple[Reason, str]],
        decision: Decision,
    ) -> tuple[TicketEvent, int] | None:
        def enabled() -> bool:
            return (
                self._clock() < event.created_at + PENDING_MAX_AGE_SECONDS
                and self._mentions_enabled()
            )

        save = self._runtime.tickets.save_agent_mentions

        def claim() -> TicketEvent | None:
            return save(
                event,
                list(deliveries),
                enabled=enabled,
                notices=self._claim_notices(event, decision, missed),
            )

        claimed = await to_thread_joined(claim)
        if claimed is None:
            return result
        for reason, role_id in missed:
            record_miss(event, reason, role_id)
            decision.notices[role_id] = reason
        accepted = []
        for index, (key, delivery) in enumerate(deliveries.items()):
            limited = not self._mention_allowed(event, RELAY_LIMIT + AGENT_MENTION_LIMIT - 1)
            if limited or not await asyncio.to_thread(enabled):
                stop: Reason | None = "relay_limit" if limited else None
                if not limited and self._clock() >= event.created_at + PENDING_MAX_AGE_SECONDS:
                    stop = "expired"
                for remaining in list(deliveries.values())[index:]:
                    role_id = session_role(remaining.session)
                    record_miss(event, stop, role_id)
                    if stop and role_id:
                        decision.notices[role_id] = stop
                break
            taken = await self._send_mention(event, delivery, key, decision)
            if taken == "cancelled":
                break
            if taken:
                self._record_mention(event)
                accepted.append(key)
        if not result:
            return None
        if standalone and accepted:
            if await asyncio.to_thread(enabled):
                saved = await to_thread_joined(
                    save, claimed, accepted, accepted=True, enabled=enabled
                )
                if saved is None:
                    return result
                claimed = saved
            return claimed, NOTIFICATION_QUEUED
        return claimed, result[1]

    async def _send_mention(
        self, event: TicketEvent, delivery: _Delivery, stable_id: str, decision: Decision
    ) -> bool | Literal["cancelled"] | None:
        role_id = session_role(delivery.session)
        # A timed-out transport can finish after settlement. Only use its result if we waited.
        misses: dict[str, Reason] = {}
        attempt = asyncio.create_task(
            observed_turn(
                self._deliver,
                event,
                delivery.session,
                delivery.text,
                optional_misses=misses,
                actor=TurnActor(event.actor.user_id),
                stable_id=stable_id,
                automatic=None,
            )
        )
        if _DELIVERY_DEADLINE.get() is None:
            self._poll_delivery_tasks[attempt] = event.project_id
        else:
            self._push_delivery_tasks.add(attempt)
        attempt.add_done_callback(self._delivery_finished)
        try:
            accepted = await asyncio.wait_for(
                asyncio.shield(attempt), timeout=_delivery_deadline()
            )
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if attempt.cancelled() and caller is not None and not caller.cancelling():
                return "cancelled"
            raise
        except FactoryDeliveryDeferred:
            log_notice(event, "Optional delivery deferred after claim", role_id)
            return None
        except Exception:  # noqa: BLE001 - Transport errors can contain private input.
            _record_outcome("failed")
            log_notice(event, "Optional delivery failed", role_id)
            return None
        finally:
            if not attempt.done():
                attempt.cancel()
        decision.notices.update(misses)
        if accepted is not None:
            _record_outcome("delivered" if accepted else "failed")
            if not accepted:
                log_notice(event, "Optional delivery refused", role_id)
        return accepted

    def _expire_mentions(self, now: float) -> None:
        # Latest admission orders the windows, so the first live one ends the sweep.
        while self._mention_relays:
            oldest = next(iter(self._mention_relays.values()))
            if now - oldest[-1] < RELAY_WINDOW_SECONDS:
                break
            self._mention_relays.popitem(last=False)

    def _mention_allowed(self, event: TicketEvent, limit: int) -> bool:
        now = self._clock()
        self._expire_mentions(now)
        key = (event.workspace_id, event.project_id, event.ticket_id)
        turns = self._mention_relays.get(key)
        if turns is None:
            return len(self._mention_relays) < MENTION_TICKETS_MAX
        while turns and now - turns[0] >= RELAY_WINDOW_SECONDS:
            turns.popleft()
        if not turns:
            del self._mention_relays[key]
        return len(turns) < limit

    def _record_mention(self, event: TicketEvent) -> None:
        key = (event.workspace_id, event.project_id, event.ticket_id)
        turns = self._mention_relays.get(key)
        if turns is None:
            if len(self._mention_relays) >= MENTION_TICKETS_MAX:
                return
            turns = self._mention_relays[key] = deque()
        turns.append(self._clock())
        self._mention_relays.move_to_end(key)
