"""Deliver ticket activity from the notification outbox to the agents it's for.

Every ticket event is written ``PENDING``. :class:`FactoryNotifications` reads pending
events in pages across workspaces and settles each one:

- A person's comment goes to the roles it ``@``-mentions, or else to one responder
  (:func:`~omnigent.factory.responder.responder_order`), with the project's router last.
- A move into the project's review stage hands the ticket to each of its reviewers,
  once the first one, the Reviewer, can take it. While the ticket is there, an agent's
  comment passes between the Reviewer and the worker. The Reviewer's comments don't go to
  the other reviewers. Their comments are relayed to the worker, not to the first Reviewer.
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
from itertools import chain, groupby
from typing import TYPE_CHECKING, Any, Literal, Protocol

from opentelemetry import metrics as otel_metrics
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id, workspace_scope
from omnigent.db.envelope import (
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopeWorkspaceError,
)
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
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.responder import (
    MENTIONED,
    MENTIONED_AWAY,
    ROUTER,
    WORKER,
    RelayAuthor,
    comment_turn,
    relay_ask,
    relay_turn,
    responder_order,
    review_turn,
    ticket_batch_turn,
)
from omnigent.factory.signoffs import APPROVED_LABEL, label_values
from omnigent.factory.stages import project_stages, review_stage
from omnigent.factory.ticket_store import (
    BATCH_PAYLOAD_KEY,
    HANDOFF_PAYLOAD_KEY,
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
from omnigent.runtime.telemetry import telemetry_guarded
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
        _logger.debug("Ticket activity push failure for %s", subject, exc_info=error)
    else:
        _logger.error("Could not push ticket activity for %s", subject, exc_info=error)


@telemetry_guarded
def _record_outcome(outcome: Literal["delivered", "skipped", "failed"]) -> None:
    """Count turn-delivery attempts and outbox skip decisions; a digest is one attempt."""
    otel_metrics.get_meter("omnigent.factory.notifications").create_counter(
        "omnigent.factory.notification.outcomes",
        description="Notification delivery attempts and outbox skip decisions.",
    ).add(1, attributes={"outcome": outcome})


#: Most outbox pages one pass reads; the next pass continues where it stopped.
PAGES_PER_PASS = 8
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


def _commenters(comments: Sequence[TicketEvent]) -> list[str]:
    """The agent sessions that wrote *comments*, in their order."""
    return [comment.actor.session_id for comment in comments if comment.actor.session_id]


def _agent_authored(event: TicketEvent) -> bool:
    """Whether an agent session, not a person or the board scanner, wrote *event*."""
    return event.actor.session_id is not None and event.actor.agent_id != SYSTEM_ACTOR


def _routine_stage(settings: Mapping[str, Any], stage_id: object) -> bool:
    """Whether a move to *stage_id* lands at or before the review stage, not on an end stage.

    A move into review is routine for the router; the reviewer hand-off there is separate.
    """
    stages = project_stages(settings)
    review = review_stage(settings, stages)
    stage = stages.get(stage_id) if isinstance(stage_id, str) else None
    if review is None or stage is None or stage.is_complete:
        return False
    order = [each.id for each in stages.stages]
    return order.index(stage.id) <= order.index(review.id)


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


class FactoryNotifications:
    """The outbox delivery worker for one server.

    :param runtime: The server's Factory runtime.
    :param deliver: Hands a turn to a session.
    :param owner_scope: Binds an owner for request pushes and BoardScan.
    :param owned_projects: Resolve ownership once per distinct project each tick.
    :param batch_writes_enabled: Whether compatible readers permit new digest reservations.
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
    """

    def __init__(
        self,
        runtime: FactoryRuntime,
        deliver: DeliverTurn,
        *,
        owner_scope: Callable[[str | None], AbstractContextManager[object]] = (
            owner_account_scope
        ),
        background_enabled: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        owned_projects: OwnedProjects | None = None,
        board_scan_delivery: BoardScanDelivery | None = None,
        elect_scanner: Callable[[], bool] = lambda: False,
        batch_writes_enabled: Callable[[], bool] = lambda: False,
        github_credential: Callable[[str | None], Awaitable[tuple[str, str | None]]] | None = None,
        interval_scale: Callable[[], float] | None = None,
        scan_interval: Callable[[], float] | None = None,
        counts_expired: bool = True,
        on_write: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._runtime = runtime
        self._counts_expired = counts_expired
        self._on_write = on_write
        self._stop_when_closed = False
        self._deliver = deliver
        self._owner_scope = owner_scope
        self._clock = clock
        self._monotonic = monotonic
        self._owned_projects = owned_projects
        self._elect_scanner = elect_scanner
        self._holder = uuid.uuid4().hex
        self._lease_until = 0.0
        self._election_at = 0.0
        self._legacy_polling = False
        self._batch_writes_enabled = batch_writes_enabled
        self._interval_scale = interval_scale
        # The scale read at the start of this tick; 1.0 until the first read, None when off.
        self._scale: float | None = 1.0
        self._board_scan_delivery = board_scan_delivery
        self._board_deliveries = 0
        self._board_scan = BoardScan(
            runtime,
            owner_scope,
            batch_writes_enabled,
            self._router,
            clock=clock,
            monotonic=monotonic,
            enabled=lambda: self._enabled(),
            owned_projects=owned_projects,
            delivery=board_scan_delivery,
            github_credential=github_credential,
            scan_interval=scan_interval,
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
        # Each project's roles, loaded once per delivery pass.
        self._pass_roles: dict[tuple[int, str], _HopRoles] = {}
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
        try:
            groups: dict[tuple[int, str], list[TicketActivityChange]] = {}
            for change in changes:
                groups.setdefault((change.workspace_id, change.project_id), []).append(change)
            for (workspace_id, project_id), group in groups.items():
                await self._deliver_project_writes(workspace_id, project_id, group)
        finally:
            # Invocation-scoped: a push-only instance never runs a pass that would clear it.
            self._attempted_batches.clear()

    async def _deliver_project_writes(
        self, workspace_id: int, project_id: str, group: Sequence[TicketActivityChange]
    ) -> None:
        with workspace_scope(workspace_id):
            project = await asyncio.to_thread(
                self._runtime.project, project_id, refresh_gate=False
            )
            if project is None:
                return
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
                                    result = await self._event(project, event)
                                    if result is None:
                                        continue
                                    event, state = result
                                    if not await self._settle_all([event], state):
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

    async def _deliver_bounded(
        self, session: Conversation, text: str, **options: Any
    ) -> bool | None:
        """One digest delivery, bounded by the push's network deadline when a push runs it."""
        deadline = _DELIVERY_DEADLINE.get()
        if deadline is None:
            return await self._deliver(session, text, **options)
        return await asyncio.wait_for(self._deliver(session, text, **options), deadline)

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
        retained = [key[1] for key in chain(self._retry_at, self._candidate_cursors, self._relays)]
        retained.extend(self._poll_delivery_tasks.values())
        ownership = await resolve(retained)
        for key in list(self._retry_at):
            if key[1] in ownership.not_owned:
                self._forget_batch(key)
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
        """Settle up to :data:`PAGES_PER_PASS` pages of pending events.

        :returns: Whether events are left that a later pass may deliver.
        """
        again = False
        exhausted: set[int] = set()
        self._pass_roles.clear()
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
        try:
            async with project_background_scope(
                self._runtime, workspace_id, project_id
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
                await self._settle_all([event], NOTIFICATION_SKIPPED)
                _logger.warning("Expired unopened ticket activity (%d events)", 1)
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
                if await self._settle_all([event], state):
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
                _logger.warning("Unreadable ticket event %s in project %s", event.id, project.id)
                await self._settle_all([event], NOTIFICATION_SKIPPED)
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
            try:
                result = await self._event(project, opened)
            except EnvelopeWorkspaceError:
                raise
            except EnvelopeCipherUnavailableError:
                _logger.warning("Notification storage unavailable for event %s", event.id)
                result = None
            except EnvelopeDecodeError:
                _logger.warning("Unreadable notification context for event %s", event.id)
                result = None
            except Exception:
                _logger.exception("Could not deliver ticket event %s", event.id)
                result = None
            if result is None:
                again = True
            else:
                observed, state = result
                await self._settle_all([observed], state)
        if digests:
            try:
                again |= await self._digest_events(project, digests)
            except EnvelopeWorkspaceError:
                raise
            except (
                SQLAlchemyError,
                EnvelopeDecodeError,
                EnvelopeCipherUnavailableError,
            ):
                _logger.warning("Could not deliver a digest page (%d events)", len(digests))
                again = True
        return again

    async def _settle_all(
        self, events: Sequence[PendingNotification | TicketEvent], state: int
    ) -> bool:
        settled_all = True
        for event in events:
            settled = await to_thread_joined(
                self._runtime.tickets.set_notification_state, event, state
            )
            if not settled:
                settled_all = False
                continue
            self._candidate_cursors.pop((event.workspace_id, event.project_id, event.id), None)
            if state == NOTIFICATION_SKIPPED:
                _record_outcome("skipped")
        return settled_all

    def _pass_roles_for(self, project: Project) -> _HopRoles:
        """The project's roles for this delivery pass, loaded at most once."""
        key = (current_workspace_id(), project.id)
        if key not in self._pass_roles:
            self._pass_roles[key] = _HopRoles(lambda: self._roles(project))
        return self._pass_roles[key]

    def _router(
        self, project: Project, load_roles: _HopRoles | None = None
    ) -> Conversation | None:
        roles = (load_roles or self._pass_roles_for(project))()
        chosen = effective_router(factory_settings(project.config), list(roles))
        return self._role_session(project, roles.get(chosen or ""))

    @staticmethod
    def _digest_window(event: TicketEvent) -> tuple[int, bool]:
        """The grouping window and whether the event can be delivered immediately."""
        person = event.actor.session_id is None and event.actor.agent_id is None
        if person:
            return PERSON_UPDATE_SECONDS, event.kind == "created"
        return BACKGROUND_DIGEST_SECONDS, False

    def _digest_due(self, event: TicketEvent) -> bool:
        window, immediate = self._digest_window(event)
        return immediate or self._clock() >= (event.created_at // window + 1) * window

    async def _digest_events(
        self, project: Project, events: list[TicketEvent], load_roles: _HopRoles | None = None
    ) -> bool:
        load_roles = load_roles or self._pass_roles_for(project)
        groups: dict[tuple[str | None, int, int], list[TicketEvent]] = {}
        creation_comments: dict[str, str | None] = {}
        again = False
        for event in events:
            if (
                event.kind == "created"
                and event.notification_state == NOTIFICATION_DIGEST_PENDING
                and self._clock() - event.created_at < NO_ROUTER_MAX_AGE_SECONDS
            ):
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
                again |= await self._deliver_batch(project, batch)
            elif event.notification_state == NOTIFICATION_SINGLETON_PENDING:
                again |= await self._deliver_singleton(project, event, load_roles)
            elif self._clock() - event.created_at >= NO_ROUTER_MAX_AGE_SECONDS:
                await self._settle_all([event], NOTIFICATION_SKIPPED)
                self._forget_batch(self._singleton_retry_key(event))
                _logger.warning("Expired undelivered digest activity (%d events)", 1)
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
        for group in groups.values():
            if not await asyncio.to_thread(self._batch_writes_enabled):
                again = True
                continue
            actor = TurnActor(group[0].actor.user_id)
            if await asyncio.to_thread(turn_level, self._runtime, project, actor) is None:
                await self._settle_all(group, NOTIFICATION_SKIPPED)
                continue
            router = await asyncio.to_thread(self._router, project, load_roles)
            if router is None:
                again = True
                continue
            own_events = [event for event in group if event.actor.session_id == router.id]
            await self._settle_all(own_events, NOTIFICATION_SKIPPED)
            group = [event for event in group if event.actor.session_id != router.id]
            if not group:
                continue
            again |= await self._reserve_digest(
                project, group, router.id, load_roles, creation_comments
            )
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
            return True
        return await self._deliver_batch(project, batch)

    @staticmethod
    def _singleton_input_id(event: TicketEvent) -> str:
        key = f"factory-digest-singleton-v1:{event.workspace_id}:{event.project_id}:{event.id}"
        return hashlib.sha256(key.encode()).hexdigest()[:32]

    def _singleton_retry_key(self, event: TicketEvent) -> tuple[int, str, str]:
        return event.workspace_id, event.project_id, self._singleton_input_id(event)

    async def _deliver_batch(self, project: Project, batch: NotificationBatch) -> bool:
        return await self._deliver_digest(project, batch, batch.input_id)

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
                    _record_outcome("skipped")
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
            _logger.warning("Skipped digest activity %s: too large for a digest", event.id)
            settled = await to_thread_joined(
                self._runtime.tickets.set_notification_state,
                event,
                NOTIFICATION_SKIPPED,
                expected=NOTIFICATION_SINGLETON_PENDING,
            )
            if settled:
                _record_outcome("skipped")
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
        if settled and state == NOTIFICATION_SKIPPED:
            _record_outcome("skipped")
        return settled

    async def _deliver_digest(
        self,
        project: Project,
        batch: NotificationBatch,
        input_id: str,
        *,
        singleton: TicketEvent | None = None,
    ) -> bool:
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
                # A saved automatic input keeps its normal queue lifecycle after expiry.
                try:
                    saved = await asyncio.to_thread(
                        self._runtime.notification_input_saved,
                        project,
                        batch.session_id,
                        input_id,
                    )
                except (SQLAlchemyError, EnvelopeCipherUnavailableError):
                    # Unknown whether it was saved, so it isn't settled or counted yet.
                    _logger.warning(
                        "Expired digest receipt unavailable (%d events)", len(batch.members)
                    )
                    return True
                except ValueError:
                    # Retrying can't repair a damaged receipt, so settle it without counting.
                    _logger.warning(
                        "Expired digest receipt unreadable (%d events)", len(batch.members)
                    )
                _logger.warning(
                    "Digest retry window expired (%d events, %d saved inputs)",
                    len(batch.members),
                    int(saved),
                )
            refused = self._latest_delivery.get(retry_key) is False
            settled = await self._settle_digest(batch, NOTIFICATION_SKIPPED, singleton)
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
                        self._runtime.project_session, project, batch.session_id, label_keys=()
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
            return False
        session = await asyncio.to_thread(self._runtime.project_session, project, batch.session_id)
        if session is None and singleton is not None:
            await self._settle_digest(batch, NOTIFICATION_SKIPPED, singleton)
            self._forget_batch(retry_key)
            return False
        accepted = None
        self._latest_delivery[retry_key] = None
        self._defer_batch(retry_key)
        if session is not None:
            try:
                accepted = await self._deliver_bounded(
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
        load_roles: _HopRoles | None = None,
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
            if state == NOTIFICATION_SKIPPED and capacities:
                _logger.warning(
                    "Ticket event %s skipped after receipt admission deadline", event.id
                )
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
        roles = load_roles or self._pass_roles_for(project)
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
            plan = await asyncio.to_thread(self._plan, project, event, roles)
        if isinstance(plan, int):
            return event, NOTIFICATION_QUEUED if any(route.get("done", {}).values()) else plan
        actor = TurnActor(event.actor.user_id)
        if await asyncio.to_thread(turn_level, self._runtime, project, actor) is None:
            _logger.warning(
                "Not delivering ticket event %s of project %s: its author no longer has "
                "access to the project",
                event.id,
                project.id,
            )
            return event, NOTIFICATION_SKIPPED
        tiers = iter(plan.tiers)
        while (tier := await asyncio.to_thread(lambda: next(tiers, None))) is not None:
            if not tier and not current:
                continue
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
                reserved = await to_thread_joined(
                    self._runtime.tickets.reserve_notification_route, event, proposed
                )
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
                    self._deliver(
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
                            self._held_deliveries[stable_id] = None
                            while len(self._held_deliveries) > CANDIDATE_CURSORS_MAX:
                                self._held_deliveries.popitem(last=False)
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
        return None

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
        deliveries = []
        outcomes = {}
        for item in route["deliveries"]:
            if item["session"] in done:
                continue
            if eligible_ids is not None and item["session"] not in eligible_ids:
                continue
            destination = session = sessions.get(item["session"])
            if session is None:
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

        def recover_state(current: TicketEvent) -> int:
            handoff = current.payload.get(HANDOFF_PAYLOAD_KEY, {})
            for session_id in handoff.get("pending", []):
                if self._runtime.notification_input_saved(
                    project,
                    session_id,
                    delivery_id(current, session_id),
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
            recovered_state = await asyncio.to_thread(
                self._runtime.tickets.recover_notification_handoff,
                event,
                recover_state,
                record_retry_reason=await asyncio.to_thread(self._batch_writes_enabled),
            )
            if recovered_state == NOTIFICATION_SKIPPED:
                _record_outcome("skipped")
        except EnvelopeWorkspaceError:
            raise
        except (SQLAlchemyError, ValueError, EnvelopeDecodeError, EnvelopeCipherUnavailableError):
            _logger.warning("Expired handoff receipt unavailable for event %s", event.id)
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
        router = await asyncio.to_thread(self._role_session, project, roles.get(router_id or ""))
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
            await self._deliver_batch(project, batch)
        # A competing reservation may have won; reload before choosing either lane.
        return None, first_comment

    # ── Planning, on a worker thread ────────────────────────────────────────

    def _plan(
        self, project: Project, event: TicketEvent, load_roles: _HopRoles | None = None
    ) -> _Plan | int:
        if event.kind == "output" and _agent_authored(event):
            return NOTIFICATION_SKIPPED
        if event.kind not in ("comment", "updated"):
            return NOTIFICATION_DIGEST_PENDING
        ticket = self._runtime.tickets.get_ticket(project.id, event.ticket_id)
        if ticket is None:
            return NOTIFICATION_SKIPPED
        if event.kind == "comment" and event.actor.session_id is None:
            return self._person_comment(project, ticket, event)
        load_roles = load_roles or self._pass_roles_for(project)
        plan = self._review(project, ticket, event, load_roles)
        if (
            isinstance(plan, int)
            and plan == NOTIFICATION_DIGEST_PENDING
            and self._routine_agent_event(project, event, load_roles)
        ):
            return NOTIFICATION_SKIPPED
        return plan

    def _routine_agent_event(
        self, project: Project, event: TicketEvent, load_roles: _HopRoles
    ) -> bool:
        """Whether an agent's *event* is routine, so the router isn't woken for it.

        Needs-human additions and removals, final updates, mentions of the router, assignee
        changes and moves to a human review or an end stage still wake the router, as does
        anything this doesn't recognize.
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
            return _routine_stage(factory_settings(project.config), changes["stage_id"])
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
        session = self._runtime.project_session(
            project, role.active_session_id, label_keys=(PROJECT_IDENTITY_LABEL_KEY,)
        )
        if session is None or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != role.id:
            return None
        return session

    def _person_comment(self, project: Project, ticket: Ticket, event: TicketEvent) -> _Plan:
        roles = self._roles(project)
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
        stages = project_stages(settings)
        stage = review_stage(settings, stages)
        current_stage = stages.get(ticket.stage_id)
        stage_order = [each.id for each in stages.stages]
        review_stage_index = stage_order.index(stage.id) if stage is not None else 0
        work_stage_id = None
        if "in_progress" in stage_order and stage_order.index("in_progress") < review_stage_index:
            work_stage_id = "in_progress"
        elif review_stage_index > 1:
            work_stage_id = stage_order[review_stage_index - 1]
        assignee_role = roles.get(_assigned_identity_id(ticket) or "")

        def delivery(session: Conversation, why: str) -> _Delivery:
            worker = router is None or session.id != router.id
            feedback_work_stage_id = None
            feedback_review_stage_id = None
            if (
                assignee_role is not None
                and session.id == assignee_role.active_session_id
                and stage is not None
                and work_stage_id is not None
                and current_stage is not None
                and not current_stage.is_complete
                and stage_order.index(current_stage.id) >= review_stage_index
            ):
                feedback_work_stage_id = work_stage_id
                feedback_review_stage_id = stage.id
            return _Delivery(
                session,
                comment_turn(
                    ticket,
                    author,
                    text,
                    why,
                    feedback_work_stage_id=feedback_work_stage_id,
                    feedback_review_stage_id=feedback_review_stage_id,
                ),
                worker,
            )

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

        mentioned = mentioned_roles(text, {role.id: role.name for role in roles.values()})
        if mentioned:
            sessions = [self._role_session(project, roles[role_id]) for role_id in mentioned]
            tier = [delivery(session, MENTIONED) for session in sessions if session is not None]
            away = [[delivery(router, MENTIONED_AWAY)]] if router is not None else []
            return _Plan([tier, *away])
        reviewer = self._role_session(project, roles.get(reviewer_identity(settings) or ""))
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
        for session_id, why in order:
            session = router if router is not None and session_id == router.id else None
            session = session or self._runtime.project_session(project, session_id)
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
        for session_id in [] if route.get("after") else preferred:
            if session_id not in excluded:
                session = self._runtime.project_session(project, session_id)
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
            for link in page.items:
                if link.session_id not in excluded and link.session_id not in recent:
                    session = self._runtime.project_session(project, link.session_id)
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
        self, project: Project, ticket: Ticket, event: TicketEvent, load_roles: _HopRoles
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
            # A single reviewer needs no role listing.
            identity = (
                load_roles().get(reviewer_ids[0])
                if len(reviewer_ids) > 1
                else self._runtime.identities.get_identity(project.id, reviewer_ids[0])
            )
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
            # A worker's status in review waits for a new head or an ask to wake the Reviewer.
            if (kind == "worker" and ask == "info") or not self._relay_allowed(event):
                return NOTIFICATION_DIGEST_PENDING
            turn = relay_turn(ticket, author, text, author=kind, ask=ask)
            return _Plan([[_Delivery(reviewer, turn)]] if reviewer is not None else [], relay=True)
        if not self._relay_allowed(event):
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
        return _Plan(tiers, relay=True)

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
