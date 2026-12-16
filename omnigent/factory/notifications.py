"""Deliver ticket activity from the notification outbox to the agents it's for.

Every ticket event is written ``PENDING``. :class:`FactoryNotifications` reads pending
events in pages across workspaces and settles each one:

- A person's comment goes to the roles it ``@``-mentions, or else to one responder
  (:func:`~omnigent.factory.responder.responder_order`), with the project's router last.
- A move into the project's review stage hands the ticket to its Reviewer, the first
  one when the project names several. While the ticket is there, an agent's comment
  passes between that Reviewer and the worker. The other reviewers aren't workers, so
  their comments aren't passed on and the Reviewer's comments don't go to them.
- Anything else waits for the router's digest (``DIGEST_PENDING``).

Each project's events are read in their workspace and as the project's owner, and only
while Factory is on for that owner and the project has turned it on. Each turn acts as
the event's author, at the level they hold when it's delivered: a comment never lets
the agent that gets it do more than its author could. An author who has lost access
gets the event ``SKIPPED``. Other projects'
events are ``SKIPPED``, so they never fill a page. Worker handoffs become answerable
before delivery and remain retryable until settled. Turns use stable event/session
keys, so retries after a crash or on another server do not duplicate delivery.

Scanner election is opt-in; otherwise every pod keeps the existing polling cadence.
When election is enabled, only the holder polls; every pod still scans its own events.
Every pass checks the deployment-wide gate before reading the outbox, so a disabled
worker reads nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import logging
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from itertools import chain, groupby
from typing import TYPE_CHECKING, Any, Literal, Protocol

from opentelemetry import metrics as otel_metrics
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.db.envelope import (
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopeWorkspaceError,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.asks import ASK_EVENT, needs_human
from omnigent.factory.assignees import ASSIGNEE_LABEL, assigned_identity
from omnigent.factory.background import BackgroundScopeUnavailableError, background_scope
from omnigent.factory.board_scan import SYSTEM_ACTOR, BoardScan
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
    cleared_turn,
    comment_turn,
    relay_turn,
    responder_order,
    review_turn,
    ticket_batch_turn,
)
from omnigent.factory.stages import project_stages, review_stage
from omnigent.factory.ticket_store import (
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
from omnigent.runtime.telemetry import telemetry_guarded
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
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


def _next_tier(
    tiers: Iterator[list[_Delivery] | None],
) -> tuple[bool, list[_Delivery] | None]:
    """The next tier and whether there was one; a None tier is a worker deferral, which
    is distinct from the chain's end."""
    for tier in tiers:
        return True, tier
    return False, None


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
PENDING_MAX_AGE_SECONDS = 24 * 3600
HANDOFF_SAVE_GRACE_SECONDS = 3600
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
# The labels an asker's session needs to be checked as its role's live session.
_ASKER_LABEL_KEYS = (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    CLOSED_LABEL_KEY,
)
# Linked candidates examined for one event per pass; cursors are bounded per worker.
CANDIDATES_PER_PASS = 100
CANDIDATE_CURSORS_MAX = 1000


#: The levels a session or a turn can be capped to. There is no Manager cap: some owner
#: rules compare user ids, so a session capped at Manager on the owner's behalf would
#: still pass them.
LEVEL_CAPS = (LEVEL_READ, LEVEL_EDIT)
#: The key under which a tool call's actor carries its session's cap, as a level number.
LEVEL_CAP_ACTOR_KEY = "level_cap"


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
    # Overrides the plan's automatic marker; a delivery that doesn't stop lets later tiers run.
    automatic: str | None = None


@dataclass(frozen=True)
class _Plan:
    """Who gets an event: each tier goes to all its sessions, stopping at the first
    tier one of them takes."""

    tiers: Iterable[list[_Delivery] | None] = field(default_factory=list)
    automatic: str | None = None
    relay: bool = False
    # The Reviewer's handoff: sent once, best-effort, after a responder accepts the event, or
    # in the foreground when no responder was planned.
    handoff: tuple[_Delivery, ...] = ()


def _settled_state(event: TicketEvent, taken: list[_Delivery]) -> int:
    """The state an event settles in once one of its deliveries was accepted."""
    person = event.kind == "comment" and event.actor.session_id is None
    worker = person and any(delivery.worker for delivery in taken)
    return NOTIFICATION_AWAITING_WORKER if worker else NOTIFICATION_QUEUED


def _commenters(comments: Sequence[TicketEvent]) -> list[str]:
    """The agent sessions that wrote *comments*, in their order."""
    return [comment.actor.session_id for comment in comments if comment.actor.session_id]


def _agent_authored(event: TicketEvent) -> bool:
    """Whether an agent session, not a person or the board scanner, wrote *event*."""
    return event.actor.session_id is not None and event.actor.agent_id != SYSTEM_ACTOR


def _clears_ask_alone(event: TicketEvent) -> bool:
    """Whether a label-only edit cleared needs-human; a comment's clear is its comment's."""
    return event.kind == "updated" and event.payload.get("cleared_by") not in (None, "comment")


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
    :param owner_scope: Binds a project owner's account scope.
    :param batch_writes_enabled: Whether compatible readers permit new digest reservations.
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
        elect_scanner: Callable[[], bool] = lambda: False,
        batch_writes_enabled: Callable[[], bool] = lambda: False,
        github_credential: Callable[[str | None], Awaitable[tuple[str, str | None]]] | None = None,
    ) -> None:
        self._runtime = runtime
        self._deliver = deliver
        self._owner_scope = owner_scope
        self._clock = clock
        self._monotonic = monotonic
        self._elect_scanner = elect_scanner
        self._holder = uuid.uuid4().hex
        self._lease_until = 0.0
        self._election_at = 0.0
        self._legacy_polling = False
        self._batch_writes_enabled = batch_writes_enabled
        self._board_scan = BoardScan(
            runtime,
            owner_scope,
            batch_writes_enabled,
            self._router,
            clock=clock,
            monotonic=monotonic,
            enabled=lambda: self._enabled(),
            github_credential=github_credential,
        )
        self._cursor: str | None = None
        self._lane_cursors: dict[int, str | None] = {}
        self._next_lane = 0
        self._attempted_batches: set[str] = set()
        self._retry_at: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self._latest_delivery: dict[str, bool | None] = {}
        self._candidate_cursors: OrderedDict[tuple[int, str], str] = OrderedDict()
        self._relays: dict[tuple[int, str, str], deque[tuple[str, float]]] = {}
        # Each project's roles, loaded once per delivery pass.
        self._pass_roles: dict[str, _HopRoles] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._delivery_tasks: set[asyncio.Task[bool | None]] = set()
        # Pushes run one at a time, in write order, as the outbox plans its events.
        self._push_lock = asyncio.Lock()
        self._push_admitted = 0
        self._background_enabled = background_enabled
        self._stops: list[Callable[[], None]] = []
        self._enabled: Callable[[], bool] = lambda: True

    def start(self, *, turn_end_enabled: Callable[[], bool]) -> None:
        """Recover pending work; *turn_end_enabled* is Factory's deployment-wide flag."""
        self._enabled = turn_end_enabled
        self._loop = asyncio.get_running_loop()
        self._stops = [
            self._runtime.on_ticket_events(lambda _change: self.wake()),
            self._runtime.on_turn_end(
                lambda _end: self.wake(),
                enabled=lambda: True,
                eligible=turn_end_enabled,
            ),
        ]
        self._task = asyncio.create_task(self._run(), name="factory-notifications")

    def wake(self) -> None:
        """Ask for a pass soon. Safe from any thread; runs no query."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._wake.set)

    async def stop(self) -> None:
        for stop in self._stops:
            stop()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for task in tuple(self._delivery_tasks):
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
                                    state = await self._event(project, event)
                                    if state is None:
                                        continue
                                    await self._settle_all([event], state)
                                    event = await self._current(event)
                                    if event is None:
                                        continue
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
                    self._pass_roles.pop(project.id, None)

    async def _deliver_bounded(
        self, session: Conversation, text: str, **options: Any
    ) -> bool | None:
        """One digest delivery, bounded by the push's network deadline when a push runs it."""
        deadline = _DELIVERY_DEADLINE.get()
        if deadline is None:
            return await self._deliver(session, text, **options)
        return await asyncio.wait_for(self._deliver(session, text, **options), deadline)

    async def _current(self, event: TicketEvent) -> TicketEvent | None:
        """The event as stored now, or ``None`` when it can't be read."""
        return await asyncio.to_thread(self._runtime.tickets.notification_event, event)

    def _delivery_finished(self, task: asyncio.Task[bool | None]) -> None:
        self._delivery_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def _run(self) -> None:
        timed = True
        due_at = self._monotonic()
        while True:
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
            now = self._monotonic()
            due_at = now + interval if timed else min(due_at, now + interval)
            try:
                await asyncio.wait_for(self._wake.wait(), max(0, due_at - now))
                timed = self._monotonic() >= due_at
            except TimeoutError:
                timed = True
            self._wake.clear()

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
            self._election_at = self._monotonic() + LEASE_POLL_SECONDS
            return False
        self._election_at = 0.0
        self._lease_until = started + LEASE_SECONDS
        return True

    async def _background_open(self) -> bool:
        enabled = await asyncio.to_thread(self._enabled)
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

    async def run_pass(self, *, leased: bool = False) -> bool:
        """Settle up to :data:`PAGES_PER_PASS` pages of pending events.

        :returns: Whether events are left that a later pass may deliver.
        """
        again = False
        exhausted: set[int] = set()
        self._pass_roles.clear()
        self._attempted_batches.clear()
        for _ in range(PAGES_PER_PASS):
            if not await self._background_open():
                return False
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
            for (workspace_id, project_id), events in groupby(
                page.items, key=lambda event: (event.workspace_id, event.project_id)
            ):
                again |= await self._project_events(workspace_id, project_id, list(events))
            self._lane_cursors[lane] = page.next_cursor
            if lane == 0:
                self._cursor = page.next_cursor
            if page.next_cursor is None:
                exhausted.add(lane)
        return True

    async def _project_events(
        self, workspace_id: int, project_id: str, events: Sequence[PendingNotification]
    ) -> bool:
        try:
            with background_scope(workspace_id):
                try:
                    return await self._scoped_project_events(project_id, events)
                except EnvelopeCipherUnavailableError:
                    _logger.warning("Notification storage unavailable for project %s", project_id)
                    return await self._expire_unopened(events)
        except BackgroundScopeUnavailableError:
            _logger.warning("Background principal unavailable in workspace %d", workspace_id)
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
        self, project_id: str, events: Sequence[PendingNotification]
    ) -> bool:
        project = await asyncio.to_thread(self._runtime.project, project_id)
        if project is None:
            await self._settle_all(events, NOTIFICATION_SKIPPED)
            return False
        # The scope may read the owner's account, so build it off the event loop.
        owner_scope = await asyncio.to_thread(self._owner_scope, project.user_id)
        with owner_scope:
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
                    await self._settle_all([event], state)
                    imported |= state == NOTIFICATION_DIGEST_PENDING
                return imported
            try:
                decoded = await asyncio.to_thread(
                    self._runtime.tickets.notification_events, events
                )
            except SQLAlchemyError:
                _logger.warning("Notification storage unavailable for project %s", project_id)
                return await self._expire_unopened(events)
            again = False
            digests: list[TicketEvent] = []
            for event in events:
                opened = decoded.get(event.id)
                if opened is None:
                    continue
                if isinstance(opened, EnvelopeDecodeError):
                    _logger.warning(
                        "Unreadable ticket event %s in project %s", event.id, project_id
                    )
                    await self._settle_all([event], NOTIFICATION_SKIPPED)
                    continue
                if opened.notification_state in DIGEST_STATES:
                    digests.append(opened)
                    continue
                try:
                    state = await self._event(project, opened)
                except EnvelopeWorkspaceError:
                    raise
                except EnvelopeCipherUnavailableError:
                    _logger.warning("Notification storage unavailable for event %s", event.id)
                    state = None
                except EnvelopeDecodeError:
                    _logger.warning("Unreadable notification context for event %s", event.id)
                    state = None
                except Exception:
                    _logger.exception("Could not deliver ticket event %s", event.id)
                    state = None
                if state is None:
                    again = True
                else:
                    await self._settle_all([event], state)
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
    ) -> None:
        for event in events:
            self._candidate_cursors.pop((event.workspace_id, event.id), None)
            settled = await to_thread_joined(
                self._runtime.tickets.set_notification_state,
                event,
                state,
                expected=_IMMEDIATE_STATES
                if state != NOTIFICATION_SKIPPED and event.notification_state in _IMMEDIATE_STATES
                else event.notification_state,
            )
            if settled and state == NOTIFICATION_SKIPPED:
                _record_outcome("skipped")

    def _pass_roles_for(self, project: Project) -> _HopRoles:
        """The project's roles for this delivery pass, loaded at most once."""
        if project.id not in self._pass_roles:
            self._pass_roles[project.id] = _HopRoles(lambda: self._roles(project))
        return self._pass_roles[project.id]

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
                coalesced, first_comment = await self._coalesce_creation(
                    project, event, load_roles
                )
                if coalesced:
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
                self._forget_batch(self._singleton_input_id(event))
                _logger.warning("Expired undelivered digest activity (%d events)", 1)
            elif (
                not self._digest_due(event)
                or self._clock() < self._retry_at.get(self._singleton_input_id(event), (0, 0.0))[1]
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
            < self._retry_at.get(self._singleton_input_id(events[0]), (0, 0.0))[1]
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
                self._defer_batch(self._singleton_input_id(event))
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
                self._defer_batch(self._singleton_input_id(event))
            return True
        if batch is None:
            return True
        return await self._deliver_batch(project, batch)

    @staticmethod
    def _singleton_input_id(event: TicketEvent) -> str:
        key = f"factory-digest-singleton-v1:{event.workspace_id}:{event.project_id}:{event.id}"
        return hashlib.sha256(key.encode()).hexdigest()[:32]

    async def _deliver_batch(self, project: Project, batch: NotificationBatch) -> bool:
        return await self._deliver_digest(project, batch, batch.input_id)

    async def _deliver_singleton(
        self, project: Project, event: TicketEvent, load_roles: _HopRoles
    ) -> bool:
        input_id = self._singleton_input_id(event)
        expired = self._clock() - event.created_at >= NO_ROUTER_MAX_AGE_SECONDS
        if not expired and self._clock() < self._retry_at.get(input_id, (0, 0.0))[1]:
            return True
        try:
            recipient = notification_singleton_recipient(event)
        except EnvelopeDecodeError:
            recipient = None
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
                self._forget_batch(input_id)
                return False
            self._defer_batch(input_id)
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
            self._forget_batch(input_id)
            return False
        batch = NotificationBatch(
            event.workspace_id,
            event.project_id,
            event.actor.user_id,
            recipient,
            ((event.ticket_id, event.id),),
            text,
            event.created_at,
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
        if input_id in self._attempted_batches:
            return False
        self._attempted_batches.add(input_id)
        actor = TurnActor(batch.user_id)
        access = await asyncio.to_thread(turn_level, self._runtime, project, actor)
        expired = self._clock() - batch.created_at >= NO_ROUTER_MAX_AGE_SECONDS
        own = singleton is not None and singleton.actor.session_id == batch.session_id
        if access is None or expired or own:
            saved = True
            if expired:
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
            refused = self._latest_delivery.get(input_id) is False
            settled = await self._settle_digest(batch, NOTIFICATION_SKIPPED, singleton)
            self._forget_batch(input_id)
            if settled and expired and refused and not saved and access is not None and not own:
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
        if self._clock() < self._retry_at.get(input_id, (0, 0.0))[1]:
            return True
        session = await asyncio.to_thread(self._runtime.project_session, project, batch.session_id)
        if session is None and singleton is not None:
            await self._settle_digest(batch, NOTIFICATION_SKIPPED, singleton)
            self._forget_batch(input_id)
            return False
        accepted = None
        self._latest_delivery[input_id] = None
        self._defer_batch(input_id)
        if session is not None:
            try:
                accepted = await self._deliver_bounded(
                    session,
                    batch.text,
                    actor=actor,
                    stable_id=input_id,
                    automatic="ticket_update",
                )
            except Exception:
                _record_outcome("failed")
                raise
            if accepted is not None:
                _record_outcome("delivered" if accepted else "failed")
        if input_id in self._retry_at:
            self._latest_delivery[input_id] = accepted
        if accepted is True:
            await self._settle_digest(batch, NOTIFICATION_QUEUED, singleton)
            self._forget_batch(input_id)
            return False
        return True

    def _forget_batch(self, input_id: str) -> None:
        self._retry_at.pop(input_id, None)
        self._latest_delivery.pop(input_id, None)

    def _defer_batch(self, input_id: str) -> None:
        attempts = self._retry_at.get(input_id, (0, 0.0))[0] + 1
        delay = retry_delay(attempts, base_seconds=RETRY_SECONDS, max_seconds=RETRY_MAX_SECONDS)
        self._retry_at[input_id] = (attempts, self._clock() + delay)
        self._retry_at.move_to_end(input_id)
        while len(self._retry_at) > CANDIDATE_CURSORS_MAX:
            expired_id, _ = self._retry_at.popitem(last=False)
            self._latest_delivery.pop(expired_id, None)

    async def _event(
        self,
        project: Project,
        event: TicketEvent,
        load_roles: _HopRoles | None = None,
    ) -> int | None:
        """Deliver *event*; its new state, or ``None`` while nobody could take it."""
        if self._clock() - event.created_at >= PENDING_MAX_AGE_SECONDS:
            return await self._expired_handoff(project, event)
        if event.kind in ("created", "comment"):
            coalesced, _ = await self._coalesce_creation(
                project, event, self._pass_roles_for(project)
            )
            if coalesced:
                # The reservation now owns both events, including their settlement.
                return None
        roles = load_roles or self._pass_roles_for(project)
        plan = await asyncio.to_thread(self._plan, project, event, roles)
        if isinstance(plan, int):
            return plan
        actor = TurnActor(event.actor.user_id)
        if await asyncio.to_thread(turn_level, self._runtime, project, actor) is None:
            _logger.warning(
                "Not delivering ticket event %s of project %s: its author no longer has "
                "access to the project",
                event.id,
                project.id,
            )
            return NOTIFICATION_SKIPPED
        tiers = iter(plan.tiers)
        attempted = False
        while True:
            more, tier = await asyncio.to_thread(_next_tier, tiers)
            if not more:
                break
            if tier is None:
                # A worker traversal deferred the rest of the chain to a later pass.
                return None
            if event.kind == "comment" and event.actor.session_id is None and tier:
                # Claim router comments too, so a concurrent pair cannot also own them.
                workers = [delivery.session.id for delivery in tier if delivery.worker]
                if workers or await asyncio.to_thread(self._batch_writes_enabled):
                    handoff_started = await to_thread_joined(
                        self._runtime.tickets.set_notification_state,
                        event,
                        NOTIFICATION_HANDOFF_PENDING if workers else NOTIFICATION_ROUTER_PENDING,
                        expected=_IMMEDIATE_STATES,
                        worker_session_ids=workers or None,
                    )
                    if not handoff_started:
                        return None
            attempted = attempted or bool(tier)
            taken, pending = await self._deliver_tier(event, actor, plan, tier)
            # Another replica may own a preferred responder or a mentioned role.
            # Keep the event pending; stable delivery IDs deduplicate the accepted turns.
            if pending:
                return None
            if taken:
                if plan.handoff:
                    self._send_handoff_later(event, actor, plan.handoff)
                return _settled_state(event, taken)
        if not attempted and plan.handoff:
            # The whole chain was exhausted with no responder planned, so the Reviewer's
            # handoff is the event's outcome.
            taken, pending = await self._deliver_tier(event, actor, plan, list(plan.handoff))
            if pending or not taken:
                return None
            return _settled_state(event, taken)
        return None

    async def _deliver_tier(
        self,
        event: TicketEvent,
        actor: TurnActor,
        plan: _Plan,
        tier: list[_Delivery] | None,
    ) -> tuple[list[_Delivery], bool]:
        """Deliver to each session in *tier*; the accepted deliveries and whether any is
        still pending."""
        taken: list[_Delivery] = []
        pending = False
        for delivery in tier or []:
            if self._clock() - event.created_at >= PENDING_MAX_AGE_SECONDS:
                return taken, True
            attempt = asyncio.create_task(
                self._deliver(
                    delivery.session,
                    delivery.text,
                    actor=actor,
                    stable_id=delivery_id(event, delivery.session.id),
                    automatic=delivery.automatic or plan.automatic,
                )
            )
            self._delivery_tasks.add(attempt)
            attempt.add_done_callback(self._delivery_finished)
            try:
                accepted = await asyncio.wait_for(
                    asyncio.shield(attempt),
                    timeout=_delivery_deadline(),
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
                pending = True
            elif accepted:
                taken.append(delivery)
                if plan.relay:
                    self._record_relay(event)
        return taken, pending

    def _send_handoff_later(
        self, event: TicketEvent, actor: TurnActor, deliveries: tuple[_Delivery, ...]
    ) -> None:
        """Send the Reviewer's handoff in the background, once, without holding up the event."""
        task = asyncio.create_task(self._send_handoff(event, actor, deliveries))
        self._delivery_tasks.add(task)
        task.add_done_callback(self._delivery_finished)

    async def _send_handoff(
        self, event: TicketEvent, actor: TurnActor, deliveries: tuple[_Delivery, ...]
    ) -> None:
        for delivery in deliveries:
            try:
                accepted = await asyncio.wait_for(
                    self._deliver(
                        delivery.session,
                        delivery.text,
                        actor=actor,
                        stable_id=delivery_id(event, delivery.session.id),
                        automatic=delivery.automatic,
                    ),
                    timeout=_delivery_deadline(),
                )
            except Exception:
                # Best-effort: a failed handoff is logged and not retried.
                _logger.exception("Reviewer handoff failed for event %s", event.id)
                _record_outcome("failed")
                continue
            _record_outcome("delivered" if accepted else "failed")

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
                self._runtime.tickets.recover_notification_handoff, event, recover_state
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
    ) -> tuple[bool, str | None]:
        """Reserve a first router mention, or return its identity for the creation freeze."""
        if event.actor.session_id or event.actor.agent_id:
            return False, None
        if not await asyncio.to_thread(self._batch_writes_enabled):
            return False, None
        created = await asyncio.to_thread(
            self._runtime.tickets.first_event, project.id, event.ticket_id, "created"
        )
        if created is None or self._clock() - created.created_at >= NO_ROUTER_MAX_AGE_SECONDS:
            return False, None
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
            return False, first_comment
        if comment.notification_state != NOTIFICATION_PENDING:
            return (
                event.kind == "comment"
                and comment.notification_state
                not in (NOTIFICATION_HANDOFF_PENDING, NOTIFICATION_ROUTER_PENDING),
                first_comment,
            )
        if created.notification_state not in (NOTIFICATION_PENDING, NOTIFICATION_DIGEST_PENDING):
            return False, first_comment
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
            return False, first_comment
        creation_event = opened.get(created.id)
        comment_event = opened.get(comment.id)
        if not isinstance(creation_event, TicketEvent) or not isinstance(
            comment_event, TicketEvent
        ):
            return True, first_comment
        roles = await asyncio.to_thread(load_roles)
        settings = await asyncio.to_thread(factory_settings, project.config)
        router_id = effective_router(settings, list(roles))
        mentioned = mentioned_roles(
            str(comment_event.payload.get("text") or ""),
            {role.id: role.name for role in roles.values()},
        )
        if set(mentioned) != {router_id}:
            return False, first_comment
        router = await asyncio.to_thread(self._role_session, project, roles.get(router_id or ""))
        if router is None:
            return False, first_comment
        if (
            await asyncio.to_thread(
                turn_level, self._runtime, project, TurnActor(event.actor.user_id)
            )
            is None
        ):
            return False, first_comment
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
                expected=(NOTIFICATION_PENDING, NOTIFICATION_ROUTER_PENDING),
            )
            # A committed pair keeps ownership if it beat the standalone claim.
            return not standalone, first_comment
        if batch is not None:
            await self._deliver_batch(project, batch)
        # A competing reservation may have won; reload before choosing either lane.
        return True, first_comment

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
        load_roles = load_roles or self._pass_roles_for(project)
        loaded: dict[str, Conversation | None] = {}
        if event.actor.session_id is None:
            if event.kind == "comment":
                asker_id = self._asker(project, ticket, event)
                return self._person_comment(project, ticket, event, asker_id, loaded)
            # A clear with no agent asker stays in the digest, as a label-only edit does.
            asker_id = self._asker(project, ticket, event) if _clears_ask_alone(event) else None
            if asker_id is not None:
                person = self._person_comment(project, ticket, event, asker_id, loaded)
                return self._with_review_handoff(
                    project, ticket, event, load_roles, person, loaded
                )
        plan = self._review(project, ticket, event, load_roles, loaded)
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

    def _role_session(
        self,
        project: Project,
        role: ProjectIdentity | None,
        loaded: dict[str, Conversation | None] | None = None,
    ) -> Conversation | None:
        """The role's session while it still works as the role in this project. A pass
        passes `loaded` so each live session is read once."""
        if role is None:
            return None
        if loaded is not None and role.active_session_id in loaded:
            return loaded[role.active_session_id]
        session = self._runtime.project_session(project, role.active_session_id)
        if session is not None and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != role.id:
            session = None
        if loaded is not None and role.active_session_id is not None:
            loaded[role.active_session_id] = session
        return session

    def _with_review_handoff(
        self,
        project: Project,
        ticket: Ticket,
        event: TicketEvent,
        load_roles: _HopRoles,
        person: _Plan,
        loaded: dict[str, Conversation | None],
    ) -> _Plan:
        """A clear that also moves the ticket into review hands it to the Reviewer once the
        asker's delivery is taken, or on its own when no responder is planned."""
        review = self._review(project, ticket, event, load_roles, loaded)
        if not isinstance(review, _Plan) or review.automatic != "ticket_update":
            return person
        handoff = tuple(
            _Delivery(delivery.session, delivery.text, worker=False, automatic="ticket_update")
            for tier in review.tiers
            for delivery in tier or []
        )
        return replace(person, handoff=handoff)

    def _person_comment(
        self,
        project: Project,
        ticket: Ticket,
        event: TicketEvent,
        asker_id: str | None,
        loaded: dict[str, Conversation | None],
    ) -> _Plan:
        roles = self._roles(project)
        settings = factory_settings(project.config)
        router_role = roles.get(effective_router(settings, list(roles)) or "")
        router = self._role_session(project, router_role, loaded)
        text = str(event.payload.get("text") or "")
        author = event.actor.user_id
        cleared = event.kind == "updated"

        def delivery(session: Conversation, why: str) -> _Delivery:
            worker = router is None or session.id != router.id
            if cleared:
                return _Delivery(session, cleared_turn(ticket, author, why), worker)
            return _Delivery(session, comment_turn(ticket, author, text, why), worker)

        mentioned = mentioned_roles(text, {role.id: role.name for role in roles.values()})
        if mentioned:
            sessions = [
                self._role_session(project, roles[role_id], loaded) for role_id in mentioned
            ]
            tier = [delivery(session, MENTIONED) for session in sessions if session is not None]
            away = [[delivery(router, MENTIONED_AWAY)]] if router is not None else []
            return _Plan([tier, *away])
        reviewer_role = roles.get(reviewer_identity(settings) or "")
        reviewer = self._role_session(project, reviewer_role, loaded)
        stage = review_stage(settings, project_stages(settings))
        in_review = stage is not None and ticket.stage_id == stage.id
        comments = self._runtime.tickets.recent_events(
            project.id, ticket.id, "comment", before=event.position, limit=_RECENT_COMMENTS
        )
        commenters = _commenters(comments)
        reviewer_id = reviewer.id if reviewer is not None else None
        router_id = router.id if router is not None else None
        asker = self._asker_session(project, asker_id, roles, retired_identities(settings), loaded)
        # Outside review, the Reviewer's approval is rarely what a person answers.
        skipped = {asker_id, None if in_review else reviewer_id}
        order = responder_order(
            asker=asker.id if asker is not None else None,
            latest=next((one for one in commenters if one not in skipped), None),
            assignee=self._assignee_session(project, ticket, roles),
            workers=(),
            router=None,
        )
        loaded = {session.id: session for session in (router, asker) if session is not None}
        tiers = []
        for session_id, why in order:
            session = loaded.get(session_id) or self._runtime.project_session(project, session_id)
            if session is not None:
                tiers.append([delivery(session, why)])
        # A replaced asker session stays out of the worker tiers even while it is open.
        excluded = {router_id, reviewer_id, asker_id, *(session_id for session_id, _ in order)}
        workers = self._worker_tiers(
            project, ticket, event, commenters, excluded, lambda session: delivery(session, WORKER)
        )
        fallback = [[delivery(router, ROUTER)]] if router is not None else []
        return _Plan(chain(tiers, workers, fallback))

    def _asker(self, project: Project, ticket: Ticket, event: TicketEvent) -> str | None:
        """The agent session whose ask the comment answers, while it's open or the
        comment just answered it."""
        cleared = event.payload.get("cleared_needs_human") or event.payload.get("cleared_by")
        if needs_human(ticket.labels) is None and not cleared:
            return None
        asks = self._runtime.tickets.recent_events(
            project.id, ticket.id, ASK_EVENT, before=event.position, limit=1
        )
        return asks[0].actor.session_id if asks else None

    def _asker_session(
        self,
        project: Project,
        asker_id: str | None,
        roles: dict[str, ProjectIdentity],
        retired: Mapping[str, Any],
        known_sessions: dict[str, Conversation | None] | None = None,
    ) -> Conversation | None:
        """The asker's identity's live session, or None when it has none, since the asker
        session may be closed, replaced, retired or its role deleted. Only an asker with no
        identity is answered while it's open."""
        if asker_id is None:
            return None
        known = known_sessions.get(asker_id) if known_sessions is not None else None
        if known is not None:
            asked = known
        else:
            store = self._runtime.conversation_store
            if store is None:
                return None
            asked = store.get_conversation(asker_id, label_keys=_ASKER_LABEL_KEYS)
        if asked is None:
            return None
        identity_id = (asked.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY)
        if not identity_id:
            return self._runtime.deliverable_session(project, asked)
        if identity_id in retired:
            return None
        identity = roles.get(identity_id) or self._runtime.identities.get_identity(
            project.id, identity_id
        )
        if identity is None:
            return None
        # The asker is loaded already; reuse it when it is the role's live session.
        loaded = asked if asked.id == identity.active_session_id else None
        return self._runtime.live_identity_session(
            project, identity, read_only=True, conversation=loaded
        )

    def _assignee_session(
        self, project: Project, ticket: Ticket, roles: dict[str, ProjectIdentity]
    ) -> str | None:
        value = next(
            (label["value"] for label in ticket.labels if label["key"] == ASSIGNEE_LABEL), None
        )
        session = self._role_session(project, roles.get(assigned_identity(value) or ""))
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
        preferred = list(
            dict.fromkeys(session_id for session_id in commenters if session_id in recent)
        )
        for session_id in preferred:
            if session_id not in excluded:
                session = self._runtime.project_session(project, session_id)
                if session is not None:
                    yield [delivery(session)]
        cursor_key = (event.workspace_id, event.id)
        after = self._candidate_cursors.get(cursor_key)
        remaining = CANDIDATES_PER_PASS
        while remaining > 0:
            page = self._runtime.tickets.ticket_sessions(
                project.id, ticket.id, after=after, newest_first=True, limit=min(50, remaining)
            )
            for link in page.items:
                if link.session_id not in excluded and link.session_id not in recent:
                    session = self._runtime.project_session(project, link.session_id)
                    if session is not None:
                        yield [delivery(session)]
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
        loaded: dict[str, Conversation | None] | None = None,
    ) -> _Plan | int:
        """Hand a ticket moving into review to the Reviewer, or pass an agent's comment
        on it between the Reviewer and the worker."""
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
        reviewer = self._role_session(
            project,
            self._runtime.identities.get_identity(project.id, reviewer_ids[0]),
            loaded,
        )
        author = event.actor.session_id
        if reviewer is not None and author == reviewer.id and moved_in:
            return NOTIFICATION_DIGEST_PENDING
        if moved_in:
            deliveries = [_Delivery(reviewer, review_turn(ticket, stage.name))] if reviewer else []
            return _Plan([deliveries], automatic="ticket_update")
        assert author is not None
        # The other listed reviewers aren't workers. What they write isn't relayed to the
        # first reviewer, just as the first reviewer's own comments aren't.
        also_reviewing = self._reviewer_sessions(project, reviewer_ids[1:], load_roles)
        if author in also_reviewing:
            return NOTIFICATION_DIGEST_PENDING
        if not self._relay_allowed(event):
            return NOTIFICATION_DIGEST_PENDING
        text = str(event.payload.get("text") or "")
        if reviewer is None or author != reviewer.id:
            turn = relay_turn(ticket, author, text, to_reviewer=True)
            return _Plan([[_Delivery(reviewer, turn)]] if reviewer is not None else [], relay=True)
        comments = self._runtime.tickets.recent_events(
            project.id, ticket.id, "comment", before=event.position, limit=_RECENT_COMMENTS
        )
        turn = relay_turn(ticket, author, text, to_reviewer=False)
        roles = load_roles()
        router = self._role_session(
            project, roles.get(effective_router(settings, list(roles)) or "")
        )
        excluded = {reviewer.id, router.id if router is not None else None, *also_reviewing}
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
    ) -> set[str]:
        """The live sessions of the listed reviewers *identity_ids*. Nothing is read when
        there are none, as in a project with a single reviewer."""
        if not identity_ids:
            return set()
        roles = load_roles()
        sessions = [
            self._role_session(project, roles.get(identity_id)) for identity_id in identity_ids
        ]
        return {session.id for session in sessions if session is not None}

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
