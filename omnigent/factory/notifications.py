"""Deliver ticket activity from the notification outbox to the agents it's for.

Every ticket event is written ``PENDING``. :class:`FactoryNotifications` reads pending
events in pages across workspaces and settles each one:

- A person's comment goes to the roles it ``@``-mentions, or else to one responder
  (:func:`~omnigent.factory.responder.responder_order`), with the project's router last.
- A move into the project's review stage hands the ticket to its Reviewer, the first
  one when the project names several. While the ticket is there, an agent's comment
  passes between that Reviewer and the worker. The other reviewers aren't workers, so
  their comments aren't passed on and the Reviewer's comments don't go to them.
- Anything else waits for the router's digest (``DIGEST``).

Activity from a session with a level cap records the cap, and its turns act at that
cap. They go only to sessions capped as low (see :func:`session_takes_capped_turn`).
An event that none of its sessions can take is ``SKIPPED`` once, with a warning, and
stays on its ticket.

Each project's events are read in their workspace and as the project's owner, and only
while Factory is on for that owner and the project has turned it on. Each turn acts as
the event's author, at the level they hold when it's delivered: a comment never lets
the agent that gets it do more than its author could. An author who has lost access
gets the event ``SKIPPED``. Other projects'
events are ``SKIPPED``, so they never fill a page. Worker handoffs become answerable
before delivery and remain retryable until settled. Turns use stable event/session
keys, so retries after a crash or on another server do not duplicate delivery.

The worker recovers pending events at startup and periodically, and ticket writes
and turn ends wake it sooner. Every pass checks the deployment-wide gate before
reading the outbox, so a disabled worker reads nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from itertools import chain, groupby
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import workspace_scope
from omnigent.db.envelope import (
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopeWorkspaceError,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.asks import ASK_EVENT, needs_human
from omnigent.factory.assignees import ASSIGNEE_LABEL, assigned_identity
from omnigent.factory.background import BackgroundScopeUnavailableError, background_scope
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
    comment_turn,
    relay_turn,
    responder_order,
    review_turn,
)
from omnigent.factory.stages import project_stages, review_stage
from omnigent.factory.ticket_store import (
    NOTIFICATION_AWAITING_WORKER,
    NOTIFICATION_DIGEST,
    NOTIFICATION_HANDOFF_PENDING,
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    NOTIFICATION_SKIPPED,
    PendingNotification,
    Ticket,
    TicketEvent,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.identity_store import ProjectIdentity
    from omnigent.factory.runtime import FactoryRuntime

_logger = logging.getLogger(__name__)

#: Most outbox pages one pass reads; the next pass continues where it stopped.
PAGES_PER_PASS = 8
#: Seconds before a pass retries events it couldn't deliver yet.
RETRY_SECONDS = 30.0
#: An event nobody could take for this long goes to the router's digest instead.
PENDING_MAX_AGE_SECONDS = 24 * 3600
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


@dataclass(frozen=True)
class TurnActor:
    """Whom a delivered turn acts as.

    :param user_id: The person who wrote the event, or the user the agent that wrote
        it runs as; ``None`` on a single-user server.
    :param level_cap: The most the turn may do in the project, one of :data:`LEVEL_CAPS`,
        such as ``LEVEL_EDIT`` for a message from someone outside it; ``None`` leaves the
        user's own level. A capped turn is never its project's owner. It is delivered
        only to a session whose own cap is the same or lower (see
        :func:`session_takes_capped_turn`), and the session's cap is what the tools apply.
    """

    user_id: str | None
    level_cap: int | None = None


def turn_level(runtime: FactoryRuntime, project: Project, actor: TurnActor) -> int | None:
    """The level *actor*'s turn acts at in *project* now: the user's current level,
    lowered to the cap when one is set. ``None`` once the user has no access."""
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


def session_takes_capped_turn(session_cap: str | None, turn_cap: int) -> bool:
    """Whether a session whose own level cap is written as *session_cap* may take a turn
    capped at *turn_cap*.

    It may only when its cap can be read and is the same as the turn's or lower, so the
    turn's tool calls never act above the turn's cap. A session without a cap, such as
    the owner's Lead, takes no capped turn.
    """
    if session_cap is None:
        return False
    try:
        return read_level_cap(session_cap) <= turn_cap
    except OmnigentError:
        return False


def tool_turn(user_id: str | None, actor: Mapping[str, str] | None) -> TurnActor:
    """The turn a tool call acts for: *user_id*, capped at the level that the call's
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


@dataclass(frozen=True)
class _Plan:
    """Who gets an event: each tier goes to all its sessions, stopping at the first
    tier one of them takes."""

    tiers: Iterable[list[_Delivery] | None] = field(default_factory=list)
    automatic: str | None = None
    relay: bool = False


def _commenters(comments: Sequence[TicketEvent]) -> list[str]:
    """The agent sessions that wrote *comments*, in their order."""
    return [comment.actor.session_id for comment in comments if comment.actor.session_id]


class FactoryNotifications:
    """The outbox delivery worker for one server.

    :param runtime: The server's Factory runtime.
    :param deliver: Hands a turn to a session.
    :param owner_scope: Binds a project owner's account scope.
    """

    def __init__(
        self,
        runtime: FactoryRuntime,
        deliver: DeliverTurn,
        *,
        owner_scope: Callable[[str | None], AbstractContextManager[object]] = (
            owner_account_scope
        ),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._runtime = runtime
        self._deliver = deliver
        self._owner_scope = owner_scope
        self._clock = clock
        self._cursor: str | None = None
        self._candidate_cursors: OrderedDict[tuple[int, str], str] = OrderedDict()
        self._relays: dict[tuple[int, str, str], deque[tuple[str, float]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stops: list[Callable[[], None]] = []
        self._enabled: Callable[[], bool] = lambda: True

    def start(self, *, turn_end_enabled: Callable[[], bool]) -> None:
        """Recover pending work; *turn_end_enabled* is Factory's deployment-wide flag."""
        self._enabled = turn_end_enabled
        self._loop = asyncio.get_running_loop()
        self._stops = [
            self._runtime.on_ticket_events(lambda _change: self.wake()),
            self._runtime.on_turn_end(lambda _end: self.wake(), enabled=turn_end_enabled),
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

    async def _run(self) -> None:
        while True:
            try:
                await self.run_pass()
            except Exception:
                _logger.exception("Could not deliver Factory ticket activity")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), RETRY_SECONDS)
            self._wake.clear()

    async def run_pass(self) -> bool:
        """Settle up to :data:`PAGES_PER_PASS` pages of pending events.

        :returns: Whether events are left that a later pass may deliver.
        """
        again = False
        for _ in range(PAGES_PER_PASS):
            if not await asyncio.to_thread(self._enabled):
                return False
            page = await asyncio.to_thread(
                self._runtime.tickets.pending_notifications,
                (NOTIFICATION_PENDING, NOTIFICATION_HANDOFF_PENDING),
                after=self._cursor,
            )
            for (workspace_id, project_id), events in groupby(
                page.items, key=lambda event: (event.workspace_id, event.project_id)
            ):
                again |= await self._project_events(workspace_id, project_id, list(events))
            self._cursor = page.next_cursor
            if self._cursor is None:
                return again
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
            if self._clock() - event.created_at >= PENDING_MAX_AGE_SECONDS:
                await self._settle_all([event], NOTIFICATION_DIGEST)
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
                await self._settle_all(events, NOTIFICATION_SKIPPED)
                return False
            try:
                decoded = await asyncio.to_thread(
                    self._runtime.tickets.notification_events, events
                )
            except SQLAlchemyError:
                _logger.warning("Notification storage unavailable for project %s", project_id)
                return await self._expire_unopened(events)
            again = False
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
                if state is None and self._clock() - event.created_at >= PENDING_MAX_AGE_SECONDS:
                    state = NOTIFICATION_DIGEST
                if state is None:
                    again = True
                else:
                    await self._settle_all([event], state)
            return again

    async def _settle_all(self, events: Sequence[PendingNotification], state: int) -> None:
        for event in events:
            self._candidate_cursors.pop((event.workspace_id, event.id), None)
            await asyncio.to_thread(
                self._runtime.tickets.set_notification_state,
                event,
                state,
                expected=(NOTIFICATION_PENDING, NOTIFICATION_HANDOFF_PENDING),
            )

    async def _event(self, project: Project, event: TicketEvent) -> int | None:
        """Deliver *event*; its new state, or ``None`` while nobody could take it."""
        plan = await asyncio.to_thread(self._plan, project, event)
        if isinstance(plan, int):
            return plan
        from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL

        # Activity from a capped session's turn acts at that session's cap wherever it goes.
        actor = TurnActor(event.actor.user_id, level_cap=event.actor.level_cap)
        if await asyncio.to_thread(turn_level, self._runtime, project, actor) is None:
            _logger.warning(
                "Not delivering ticket event %s of project %s: its author no longer has "
                "access to the project",
                event.id,
                project.id,
            )
            return NOTIFICATION_SKIPPED
        # Sessions that can't take the event's cap, such as an uncapped Lead, and whether
        # any session that can was offered the event.
        refused: list[str] = []
        offered = False
        tiers = iter(plan.tiers)
        while (tier := await asyncio.to_thread(lambda: next(tiers, None))) is not None:
            if actor.level_cap is not None:
                # The delivery would refuse them anyway; leaving them out keeps the
                # event from waiting on them and being retried.
                takers: list[_Delivery] = []
                for delivery in tier:
                    session_cap = delivery.session.labels.get(_TURN_LEVEL_CAP_LABEL)
                    if session_takes_capped_turn(session_cap, actor.level_cap):
                        takers.append(delivery)
                    else:
                        refused.append(delivery.session.id)
                tier = takers
            offered = offered or bool(tier)
            if (
                event.kind == "comment"
                and event.actor.session_id is None
                and any(delivery.worker for delivery in tier)
            ):
                handoff_started = await asyncio.to_thread(
                    self._runtime.tickets.set_notification_state,
                    event,
                    NOTIFICATION_HANDOFF_PENDING,
                    expected=(NOTIFICATION_PENDING, NOTIFICATION_HANDOFF_PENDING),
                    worker_session_ids=[
                        delivery.session.id for delivery in tier if delivery.worker
                    ],
                )
                if not handoff_started:
                    return None
            taken: list[_Delivery] = []
            pending = False
            for delivery in tier:
                accepted = await self._deliver(
                    delivery.session,
                    delivery.text,
                    actor=actor,
                    stable_id=delivery_id(event, delivery.session.id),
                    automatic=plan.automatic,
                )
                if accepted is None:
                    pending = True
                elif accepted:
                    taken.append(delivery)
                    if plan.relay:
                        self._record_relay(event)
            # Another replica may own a preferred responder or a mentioned role.
            # Keep the event pending; stable delivery IDs deduplicate the accepted turns.
            if pending:
                return None
            if taken:
                person = event.kind == "comment" and event.actor.session_id is None
                worker = person and any(delivery.worker for delivery in taken)
                return NOTIFICATION_AWAITING_WORKER if worker else NOTIFICATION_QUEUED
        if refused and not offered:
            # A later pass would refuse them again. The event stays on the ticket, where
            # people and roles read it in their own turns.
            _logger.warning(
                "Not delivering ticket event %s of project %s: a session with a level cap "
                "wrote it, and none of the sessions it's for (%s) has a cap as low",
                event.id,
                project.id,
                ", ".join(refused),
            )
            return NOTIFICATION_SKIPPED
        return None

    # ── Planning, on a worker thread ────────────────────────────────────────

    def _plan(self, project: Project, event: TicketEvent) -> _Plan | int:
        if event.kind not in ("comment", "updated"):
            return NOTIFICATION_DIGEST
        ticket = self._runtime.tickets.get_ticket(project.id, event.ticket_id)
        if ticket is None:
            return NOTIFICATION_SKIPPED
        if event.kind == "comment" and event.actor.session_id is None:
            return self._person_comment(project, ticket, event)
        return self._review(project, ticket, event)

    def _roles(self, project: Project) -> dict[str, ProjectIdentity]:
        retired = retired_identities(factory_settings(project.config))
        page = self._runtime.identities.list_identities(project.id, limit=IDENTITY_PAGE_MAX)
        return {role.id: role for role in page.items if role.id not in retired}

    def _role_session(self, project: Project, role: ProjectIdentity | None) -> Conversation | None:
        """The role's session while it still works as the role in this project."""
        if role is None:
            return None
        session = self._runtime.project_session(project, role.active_session_id)
        if session is None or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != role.id:
            return None
        return session

    def _person_comment(self, project: Project, ticket: Ticket, event: TicketEvent) -> _Plan:
        roles = self._roles(project)
        settings = factory_settings(project.config)
        router_role = roles.get(effective_router(settings, list(roles)) or "")
        router = self._role_session(project, router_role)
        text = str(event.payload.get("text") or "")
        author = event.actor.user_id

        def delivery(session: Conversation, why: str) -> _Delivery:
            worker = router is None or session.id != router.id
            return _Delivery(session, comment_turn(ticket, author, text, why), worker)

        mentioned = mentioned_roles(text, {role.id: role.name for role in roles.values()})
        if mentioned:
            sessions = [self._role_session(project, roles[role_id]) for role_id in mentioned]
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
        return _Plan(chain(tiers, workers, fallback))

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

    def _review(self, project: Project, ticket: Ticket, event: TicketEvent) -> _Plan | int:
        """Hand a ticket moving into review to the Reviewer, or pass an agent's comment
        on it between the Reviewer and the worker."""
        settings = factory_settings(project.config)
        stage = review_stage(settings, project_stages(settings))
        reviewer_ids = reviewer_identities(settings)
        if stage is None or not reviewer_ids:
            return NOTIFICATION_DIGEST
        changes = event.payload.get("changes")
        moved_to = changes.get("stage_id") if isinstance(changes, dict) else None
        moved_in = event.kind == "updated" and moved_to == stage.id
        if not moved_in and (event.kind != "comment" or ticket.stage_id != stage.id):
            return NOTIFICATION_DIGEST
        reviewer = self._role_session(
            project, self._runtime.identities.get_identity(project.id, reviewer_ids[0])
        )
        author = event.actor.session_id
        if reviewer is not None and author == reviewer.id and moved_in:
            return NOTIFICATION_DIGEST
        if moved_in:
            deliveries = [_Delivery(reviewer, review_turn(ticket, stage.name))] if reviewer else []
            return _Plan([deliveries], automatic="ticket_update")
        assert author is not None
        # The other listed reviewers aren't workers. What they write isn't relayed to the
        # first reviewer, just as the first reviewer's own comments aren't.
        also_reviewing = self._reviewer_sessions(project, reviewer_ids[1:])
        if author in also_reviewing:
            return NOTIFICATION_DIGEST
        if not self._relay_allowed(event):
            return NOTIFICATION_DIGEST
        text = str(event.payload.get("text") or "")
        if reviewer is None or author != reviewer.id:
            turn = relay_turn(ticket, author, text, to_reviewer=True)
            return _Plan([[_Delivery(reviewer, turn)]] if reviewer is not None else [], relay=True)
        comments = self._runtime.tickets.recent_events(
            project.id, ticket.id, "comment", before=event.position, limit=_RECENT_COMMENTS
        )
        turn = relay_turn(ticket, author, text, to_reviewer=False)
        roles = self._roles(project)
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

    def _reviewer_sessions(self, project: Project, identity_ids: Sequence[str]) -> set[str]:
        """The live sessions of the listed reviewers *identity_ids*. Nothing is read when
        there are none, as in a project with a single reviewer."""
        if not identity_ids:
            return set()
        roles = self._roles(project)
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
