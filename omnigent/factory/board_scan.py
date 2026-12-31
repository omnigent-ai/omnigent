"""Rotate through active boards and remind the router about stalled or untriaged work."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

import httpx
from cachetools import LRUCache
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError
from omnigent.debug_logging import debug_event
from omnigent.entities import Conversation, Project
from omnigent.factory.asks import Ask, is_merge_ask_for
from omnigent.factory.assignees import Roles, project_roles
from omnigent.factory.background import (
    OwnedProjects,
    ResolveProjects,
    background_scope,
    project_owner_scope,
)
from omnigent.factory.beta.waits import ConditionWaits, _decode, evaluate_wait
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.stages import project_stages
from omnigent.factory.stall import (
    UNTIMED_WAIT_QUIET_SECONDS,
    agent_label,
    assignee_person,
    assignee_role,
    genuine_activity,
    needs_link,
    parse_wait,
    positive_minutes,
    stall_rules,
    stall_watched,
    system_event,
    untimed_wait_watched,
    without_holds,
)
from omnigent.factory.ticket_outputs import linked_pull_requests
from omnigent.factory.ticket_store import EventActor, PendingNotification, ScanEvent, Ticket
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.server import github_pr_status
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

_logger = logging.getLogger(__name__)
SCAN_SECONDS = 60
REMINDERS_PER_PASS = 10
SCAN_LEASE = "factory-board-stall-scan"
SYSTEM_ACTOR = uuid.uuid5(uuid.NAMESPACE_URL, "omnigent:board-stall-scanner").hex
#: The most linked pull requests whose state one tick reads per project.
MERGE_CHECKS_PER_TICK = 10
CONDITION_WAIT_PR_CHECKS_PER_TICK = 10
#: How long before the scan reads the same pull request's state again.
MERGE_REREAD_SECONDS = 300.0
#: How long one tick waits for GitHub before moving on.
MERGE_READ_DEADLINE_S = 10.0
#: Only merges this recent wake a role, so old merges don't wake every active ticket.
MERGED_RECENT_SECONDS = 24 * 3600
SYSTEM_MESSAGE_PREFIX = (
    "Automatic board check: the board stall scanner wrote this message. "
    "The project owner did not write this message.\n"
)
UNTIMED_WAIT_NOTE = (
    'The "waiting" label has no ISO time with a zone. Replace it with a label that starts with '
    "an ISO time with a zone, then the note, so the scanner can remind you when it is due."
)


def reminder_id(
    workspace: int, project: str, ticket: str, generation: str, *, kind: str = "stall"
) -> str:
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"board-{kind}-v1:{workspace}:{project}:{ticket}:{generation}"
    ).hex


def _log_merged(project_id: str, ticket_id: str, url: str, merged_at: object) -> None:
    """Log a merge once, when its reminder's fixed id first saves, keyed like KPIs' PRs."""
    try:
        # Imported here so loading the server doesn't load the beta package.
        from omnigent.factory.beta.pr_metrics import pr_key

        key = pr_key(url)
    except (ImportError, ValueError) as exc:
        # Telemetry never stops the scan's remaining reminders; the error type keeps the URL out.
        _logger.warning(
            "Board scan couldn't key a merged PR for telemetry: %s", type(exc).__name__
        )
        return
    _logger.info(
        "Factory ticket PR merged",
        extra=debug_event(
            "factory_pr_merged",
            project_id=project_id,
            ticket_id=ticket_id,
            pr_key=key,
            merged_at=merged_at,
        ),
    )


async def _public_credential(_user_id: str | None) -> tuple[str, str | None]:
    return github_pr_status.PUBLIC_SCOPE, None


def _label_snapshot(event: ScanEvent) -> list[Any] | None:
    payload = event.payload or {}
    changes = payload.get("changes", {})
    labels = (
        payload.get("labels")
        if event.kind == "created"
        else (changes.get("labels") if isinstance(changes, dict) else None)
    )
    return labels if isinstance(labels, list) else None


def wait_origin(events: list[ScanEvent], raw: str) -> ScanEvent | None:
    """Identify a proven transition into this wait within the bounded activity window."""
    if any(event.payload_unreadable for event in events):
        return None
    # Without the earlier label snapshot in these twenty events, use the router fallback.
    known = False
    previous = None
    origin = None
    for event in reversed(events):
        labels = _label_snapshot(event)
        if not isinstance(labels, list):
            continue
        current = next(
            (
                label.get("value", "")
                for label in labels
                if isinstance(label, dict) and label.get("key") == "waiting"
            ),
            None,
        )
        if current == raw and (event.kind == "created" or (known and previous != raw)):
            origin = event
        elif current != raw:
            origin = None
        previous, known = current, True
    return origin


def seconds_or_off(value: object, default: float) -> float | None:
    """*value* as a positive number of seconds, ``None`` (off) when negative, else *default*.

    A deployment turns a loop off with a finite negative value. Zero, NaN, infinities and
    non-numbers keep *default*, so an unset or malformed hook never stops the loop.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    seconds = float(value)
    if not math.isfinite(seconds) or seconds == 0:
        return default
    return None if seconds < 0 else seconds


class BoardScanDelivery(Protocol):
    """Resolve only live sessions belonging to the project and its owner."""

    async def resolve_sessions(
        self, project: Project, session_ids: Sequence[str]
    ) -> Mapping[str, str | None]:
        """Map live session ids to their role id, or None for a live session without a role."""
        ...

    async def deliver(
        self, project: Project, session_ids: Sequence[str], reminder: TurnDeliveryRequest
    ) -> Literal["delivered", "retry", "refused"]:
        """Recheck the recipient and accept the turn once under reminder.stable_id."""
        ...


@dataclass
class _ReminderBudget:
    remaining: int = REMINDERS_PER_PASS


class _ScanSessions:
    """One project's routing snapshot. Local reads stay lazy without a delivery hook."""

    def __init__(
        self,
        runtime: FactoryRuntime,
        project: Project,
        roles: Roles,
        router: Callable[[Project], Conversation | None],
        delivery: BoardScanDelivery | None,
    ) -> None:
        self._runtime = runtime
        self._project = project
        self._roles = roles
        self._router = router
        self._delivery = delivery
        self._router_loaded = False
        self._router_id: str | None = None
        self._checked: set[str] = set()
        self._live: dict[str, str | None] = {}

    async def resolve(self, setters: Sequence[str] = ()) -> None:
        """Batch role sessions and any additional wait setters, including negative answers."""
        if self._delivery is None:
            return
        requested = set(setters)
        if not self._checked:
            requested.update(session for session in self._roles.sessions.values() if session)
        requested.difference_update(self._checked)
        if requested:
            live = await self._delivery.resolve_sessions(self._project, sorted(requested))
            self._live.update((key, live[key]) for key in requested if key in live)
            self._checked.update(requested)

    async def setter(self, session_id: str) -> str | None:
        if self._delivery is not None:
            return session_id if session_id in self._live else None
        session = await asyncio.to_thread(
            self._runtime.project_session, self._project, session_id, label_keys=()
        )
        return session.id if session else None

    async def router(self) -> str | None:
        if self._delivery is not None:
            return await self.role(self._roles.router)
        if not self._router_loaded:
            session = await asyncio.to_thread(self._router, self._project)
            self._router_id = session.id if session else None
            self._router_loaded = True
        return self._router_id

    async def role(self, role_id: str | None) -> str | None:
        if not role_id or role_id in self._roles.retired or role_id not in self._roles.names:
            return None
        session_id = self._roles.sessions.get(role_id)
        if not session_id:
            return None
        if self._delivery is not None:
            if session_id not in self._checked:
                await self.resolve()
            return session_id if self._live.get(session_id) == role_id else None
        session = await asyncio.to_thread(
            self._runtime.project_session,
            self._project,
            session_id,
            label_keys=(PROJECT_IDENTITY_LABEL_KEY,),
        )
        if session is None or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != role_id:
            return None
        return session.id


class BoardScan:
    def __init__(
        self,
        runtime: FactoryRuntime,
        owner_scope: Callable[[str | None], AbstractContextManager[object]] | None,
        digest_writes: Callable[[], bool],
        router: Callable[[Project], Conversation | None],
        *,
        enabled: Callable[[], bool] = lambda: True,
        owned_projects: OwnedProjects | None = None,
        delivery: BoardScanDelivery | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        github_transport: httpx.AsyncBaseTransport | None = None,
        github_credential: Callable[[str | None], Awaitable[tuple[str, str | None]]] | None = None,
        scan_interval: Callable[[], float] | None = None,
    ) -> None:
        self._runtime = runtime
        self._owner_scope = owner_scope
        self._scan_interval = scan_interval
        self._digest_writes = digest_writes
        self._router = router
        self._enabled = enabled
        self._owned_projects = owned_projects
        self._delivery = delivery
        self._clock = clock
        runtime.backlog.enabled = self._open
        self._monotonic = monotonic
        self._holder = uuid.uuid4().hex
        self._next_at = 0.0
        self._project_after: tuple[int, str] | None = None
        self._cycles: dict[tuple[int, str], tuple[str | None, str, set[str]]] = {}
        self._finished_after: dict[tuple[int, str], str | None] = {}
        self._github_transport = github_transport
        self._github_credential = github_credential or _public_credential
        # Merged links this process already reminded about; the event id is the durable dedupe.
        self._merge_reminded: LRUCache[tuple[int, str, str, str], bool] = LRUCache(4096)
        # Each PR's last read by account: when, and the status, which every project reuses.
        self._merge_read: LRUCache[tuple[str, str], tuple[float, dict[str, Any] | None]] = (
            LRUCache(4096)
        )
        # Each project's own rotation through its active tickets.
        self._merge_cursor: dict[tuple[int, str], str | None] = {}
        self._condition_cursor: dict[tuple[int, str], str | None] = {}

    async def _seconds_between_scans(self) -> float | None:
        """The scan interval, read off the event loop: ``None`` is off, a failed read is 60 s."""
        if self._scan_interval is None:
            return SCAN_SECONDS
        try:
            return seconds_or_off(await asyncio.to_thread(self._scan_interval), SCAN_SECONDS)
        except Exception:
            _logger.warning("Could not read the Factory board scan interval", exc_info=True)
            return SCAN_SECONDS

    async def _append_reminder(self, ticket: Ticket, **fields: Any) -> bool:
        """Append a reminder off the event loop and, once saved, wake open panels on it."""

        def append() -> bool:
            saved = self._runtime.tickets.append_scan_reminder(ticket, **fields)
            if saved:
                # On the worker too: the hint takes the runtime's thread lock.
                self._runtime.ticket_activity_hinted(ticket.project_id, (ticket.id,))
            return saved

        return await asyncio.to_thread(append)

    def _open(self) -> bool:
        return self._enabled() and self._runtime.background_enabled() and self._digest_writes()

    async def maybe_scan(
        self,
        *,
        leased: bool,
        renew: Callable[[], bool] | None = None,
        resolve: ResolveProjects | None = None,
    ) -> None:
        """Scan the pod's slice or use the existing election without project ownership."""
        if not await asyncio.to_thread(self._open) or self._monotonic() < self._next_at:
            return
        seconds = await self._seconds_between_scans()
        # Off: check the setting again after the built-in interval.
        self._next_at = self._monotonic() + (SCAN_SECONDS if seconds is None else seconds)
        if seconds is None:
            return
        deadline = self._monotonic() + 90
        try:
            if self._owned_projects is not None:
                if resolve is None:
                    resolve = self._runtime.project_ownership.for_tick(self._owned_projects)
            elif leased:
                if not self._runtime.beta_ready():
                    _logger.warning("Board stall scan deferred: lease storage unavailable")
                    return
                with workspace_scope(DEFAULT_WORKSPACE_ID):
                    saved = await asyncio.to_thread(
                        self._runtime.beta.acquire_lease, SCAN_LEASE, self._holder, 120
                    )
                if saved is None:
                    return
            elif renew is not None and not await asyncio.to_thread(renew):
                return
            if not await asyncio.to_thread(self._open):
                return
            keys = await asyncio.to_thread(
                self._runtime.tickets.scan_project_keys, self._project_after
            )
            candidates = keys[:4]
            owned = None
            if resolve is not None:
                if not await asyncio.to_thread(self._open):
                    return
                owned = (await resolve([project_id for _, project_id in candidates])).owned
            budget = _ReminderBudget()
            for workspace, project_id in candidates:
                if (
                    not budget.remaining
                    or not await asyncio.to_thread(self._open)
                    or self._monotonic() >= deadline
                ):
                    return
                self._project_after = (workspace, project_id)
                if owned is not None and project_id not in owned:
                    continue
                try:
                    with background_scope(workspace):
                        await self._project(workspace, project_id, deadline, budget)
                except Exception as exc:
                    # Session lookup failures may contain private hook data.
                    _logger.warning(
                        "Board stall scan deferred project %s (%s)",
                        project_id,
                        type(exc).__name__,
                        exc_info=self._delivery is None,
                        extra=debug_event("factory_stall_scan_deferred", project_id=project_id),
                    )
            if len(keys) <= 4:
                self._project_after = None
        except (SQLAlchemyError, ValueError, EnvelopeCipherUnavailableError):
            _logger.warning(
                "Board stall scan unavailable",
                exc_info=True,
                extra=debug_event("factory_stall_scan_unavailable"),
            )

    async def _project(
        self, workspace: int, project_id: str, deadline: float, budget: _ReminderBudget
    ) -> None:
        project = await asyncio.to_thread(self._runtime.project, project_id)
        if project is None:
            self._cycles.pop((workspace, project_id), None)
            self._finished_after.pop((workspace, project_id), None)
            return
        # The owner hook if supplied, else the owner's tickets-store generation, as the outbox.
        scope = await project_owner_scope(self._runtime, project, self._owner_scope)
        with scope:
            if not await asyncio.to_thread(self._runtime.project_active, project):
                return
            raw = project.config.get("reliability")
            settings = raw if isinstance(raw, dict) else {}
            if settings.get("enabled") is False:
                return  # Before opening the sealed settings, as reminders are off.
            configured = await asyncio.to_thread(factory_settings, project.config)
            stage_list = project_stages(configured)
            board = stage_list.stages
            rules = stall_rules(project.config, board)
            if not rules.enabled:
                return
            triage_minutes = settings.get("triage_minutes", 5)
            triage_minutes = (
                max(0, triage_minutes)
                if isinstance(triage_minutes, (int, float))
                and not isinstance(triage_minutes, bool)
                else 5
            )
            initial = board[0] if triage_minutes > 0 and not board[0].is_complete else None
            scan_stages = {stage.id: stage.name for stage in board if not stage.is_complete}
            finished_stages = [stage.id for stage in board if stage.is_complete]
            roles = await asyncio.to_thread(project_roles, self._runtime.identities, project)
            after, ceiling, unseen_stalls = self._cycles.get(
                (workspace, project_id), (None, "", None)
            )
            if unseen_stalls is None:
                unseen_stalls = {
                    key[2]
                    for key in self._runtime.backlog.stalls
                    if key[:2] == (workspace, project_id)
                }
            sessions = _ScanSessions(self._runtime, project, roles, self._router, self._delivery)
            deferred = untriageable = unwritten_waits = 0
            invalid_waits = 0
            unreadable_tickets: list[int | None] = []
            active_attempted = follow_up_loaded = False
            follow_up_router = None
            resume_after = after
            for page_index in range(6):
                finished = page_index == 0
                if not finished and (not scan_stages or not budget.remaining):
                    break
                if finished and not finished_stages:
                    continue
                if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                    break
                page = await asyncio.to_thread(
                    self._runtime.tickets.scan_ticket_page,
                    project_id,
                    finished_stages if finished else list(scan_stages),
                    after=self._finished_after.get((workspace, project_id)) if finished else after,
                )
                if not finished and not ceiling and page.items:
                    first = page.items[0]
                    ceiling = f"{first.created_at}:{first.id}"
                invalid_waits += sum(
                    any(label["key"] == "waiting" for label in ticket.labels)
                    and parse_wait(ticket.labels) is None
                    and not stall_watched(
                        ticket.labels,
                        ticket.stage_id,
                        rules.watched,
                        roles.names,
                        linked=False,
                        prose_wait_ok=ticket.stage_id == board[0].id,
                    )
                    for ticket in page.items
                )
                # A role's untimed wait past the first stage stays quiet until a day of silence.
                untimed = (
                    set()
                    if finished
                    else {
                        ticket.id
                        for ticket in page.items
                        if untimed_wait_watched(
                            ticket.labels, ticket.stage_id, board[0].id, rules.watched, roles.names
                        )
                    }
                )
                # Without an `agent` label, a person's ticket needs a linked agent session.
                link_ids = (
                    []
                    if finished
                    else [
                        ticket.id
                        for ticket in page.items
                        if needs_link(ticket.labels, ticket.stage_id, rules.watched)
                    ]
                )
                linked = (
                    await asyncio.to_thread(
                        self._runtime.tickets.scan_linked_tickets, project_id, link_ids
                    )
                    if link_ids
                    else set()
                )
                candidates = [
                    ticket
                    for ticket in page.items
                    if (
                        not finished
                        and (
                            stall_watched(
                                ticket.labels,
                                ticket.stage_id,
                                rules.watched,
                                roles.names,
                                linked=ticket.id in linked,
                                prose_wait_ok=(
                                    ticket.stage_id == board[0].id
                                    and parse_wait(ticket.labels) is None
                                ),
                            )
                            or self._triage_candidate(ticket, initial.id if initial else None)
                            or ticket.id in untimed
                        )
                    )
                    or (
                        (wait := parse_wait(ticket.labels)) is not None
                        and wait[1] <= self._clock()
                    )
                ]
                eligible = {
                    ticket.id
                    for ticket in candidates
                    if not finished and parse_wait(ticket.labels) is None
                }
                for ticket in page.items:
                    unseen_stalls.discard(ticket.id)
                    if ticket.id not in eligible:
                        self._runtime.backlog.observe(
                            project_id, ticket.id, None, "", False, self._clock()
                        )
                activity = (
                    await asyncio.to_thread(
                        self._runtime.tickets.scan_ticket_activity,
                        project_id,
                        [ticket.id for ticket in candidates],
                        payload_ticket_ids=[
                            ticket.id
                            for ticket in candidates
                            if ticket.id not in untimed
                            and any(label["key"] == "waiting" for label in ticket.labels)
                        ],
                    )
                    if candidates
                    else {}
                )
                for events in activity.values():
                    events.sort(key=lambda event: event.position, reverse=True)
                waits = {ticket.id: parse_wait(ticket.labels) for ticket in candidates}
                origins = {
                    ticket_id: wait_origin(activity.get(ticket_id, []), wait[0])
                    for ticket_id, wait in waits.items()
                    if wait is not None
                }
                if origins and self._delivery is not None:
                    if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                        return
                    await sessions.resolve(
                        [
                            origin.actor.session_id
                            for origin in origins.values()
                            if origin and origin.actor.session_id
                        ]
                    )
                for ticket in candidates:
                    events = activity.get(ticket.id, [])
                    if any(event.payload_unreadable for event in events):
                        unreadable_tickets.append(ticket.number)
                    wait = waits[ticket.id]
                    if wait is not None:
                        if not budget.remaining:
                            break
                        if (
                            not await asyncio.to_thread(self._open)
                            or self._monotonic() >= deadline
                        ):
                            return
                        origin = origins[ticket.id]
                        setter = origin.actor.session_id if origin else None
                        target = await sessions.setter(setter) if setter else None
                        if target is None:
                            target = await sessions.router()
                        if target is None:
                            continue
                        budget.remaining -= 1
                        cursor = f"{ticket.created_at}:{ticket.id}"
                        if finished:
                            self._finished_after[(workspace, project_id)] = cursor
                        else:
                            resume_after = cursor
                            active_attempted = True
                        setter_name = setter or (
                            origin.actor.user_id if origin else "an unknown setter"
                        )
                        quoted_note = json.dumps(wait[2][:500], ensure_ascii=False)
                        saved = await self._append_reminder(
                            ticket,
                            event_id=reminder_id(
                                workspace,
                                project_id,
                                ticket.id,
                                origin.id if origin else f"unknown:{ticket.next_event_position}",
                                kind="wait",
                            ),
                            actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                            text=(
                                SYSTEM_MESSAGE_PREFIX
                                + f'T-{ticket.number} "{ticket.title[:80]}" is due.\n'
                                + f"Note from {setter_name}: {quoted_note}"
                            ),
                            waiting=wait[0],
                            recipient=target,
                            remote=self._delivery is not None,
                        )
                        unwritten_waits += not saved
                        continue
                    triage = self._triage_candidate(ticket, initial.id if initial else None)
                    prose_wait = next(
                        (
                            label.get("value", "")
                            for label in ticket.labels
                            if label["key"] == "waiting"
                        ),
                        None,
                    )
                    genuine = self._triage_created(events) if triage else genuine_activity(events)
                    generation = None
                    quiet = ticket.id in untimed
                    if prose_wait is not None and not quiet:
                        # Empty labels and unparseable timestamps are prose waits too.
                        genuine = wait_origin(events, prose_wait)
                        if (
                            genuine is None
                            and events
                            and not any(event.payload_unreadable for event in events)
                        ):
                            # A visible wait snapshot bounds its age even without a proven origin.
                            genuine = next(
                                (
                                    event
                                    for event in reversed(events)
                                    if any(
                                        isinstance(label, dict)
                                        and label.get("key") == "waiting"
                                        and label.get("value", "") == prose_wait
                                        for label in (_label_snapshot(event) or [])
                                    )
                                ),
                                events[-1],
                            )
                            generation = f"prose-wait:{prose_wait}"
                    if genuine is None:
                        if (
                            triage
                            and len(events) == 20
                            and not any(
                                event.kind == "created" and event.position == 0 for event in events
                            )
                        ):
                            untriageable += 1
                        elif not triage and len(events) == 20:
                            deferred += 1
                            _logger.warning(
                                "Board stall scan deferred ticket number %s: system event window",
                                ticket.number,
                            )
                        continue
                    reminder_key = generation or genuine.id
                    digest_id = reminder_id(
                        workspace,
                        project_id,
                        ticket.id,
                        reminder_key,
                        kind="untriaged" if triage else "stall",
                    )
                    role_id = reminder_id(
                        workspace, project_id, ticket.id, reminder_key, kind="stall-role"
                    )
                    follow_up_id = reminder_id(
                        workspace, project_id, ticket.id, reminder_key, kind="stall-follow-up"
                    )
                    minutes = triage_minutes if triage else rules.minutes_for(ticket.stage_id)
                    minutes = positive_minutes(minutes, rules.default_minutes)
                    age = self._clock() - genuine.created_at
                    noted_at = self._runtime.backlog.observe(
                        project_id,
                        ticket.id,
                        roles.sessions.get(assignee_role(ticket.labels)),
                        reminder_key,
                        not triage
                        and age >= max(minutes * 60, UNTIMED_WAIT_QUIET_SECONDS if quiet else 0),
                        self._clock(),
                    )
                    if quiet and age < UNTIMED_WAIT_QUIET_SECONDS:
                        continue
                    # Which key the first reminder used says whether a live role got it.
                    first_reminder = next((event for event in events if event.id == role_id), None)
                    reminded = first_reminder is not None or any(
                        event.id == digest_id for event in events
                    )
                    if (
                        age < minutes * 60
                        or any(event.id == follow_up_id for event in events)
                        or not budget.remaining
                    ):
                        continue
                    # The router follow-up needs a live role's reminder and a silent threshold
                    # after that reminder, not after the genuine activity.
                    if reminded and (
                        first_reminder is None
                        or self._clock() < max(first_reminder.created_at, noted_at) + minutes * 60
                    ):
                        continue
                    if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                        return
                    if reminded:
                        # Read the router once per pass, even when it is offline. Its own memo:
                        # unlike the triage lookup, this one skips a retired router.
                        if not follow_up_loaded:
                            follow_up_router = await sessions.role(roles.router)
                            follow_up_loaded = True
                        target = follow_up_router
                        if target is None:
                            continue
                        event_id = follow_up_id
                    else:
                        assignee = assignee_role(ticket.labels)
                        # An unaddressed digest can expire and block the first real wake.
                        if (
                            not triage
                            and prose_wait is None
                            and not roles.sessions.get(assignee)
                            and not roles.sessions.get(roles.router or "")
                        ):
                            continue
                        target = await sessions.role(assignee)
                        # The router's own reminder stays in its digest key: it heard already.
                        reached_role = target is not None and assignee != roles.router
                        event_id = role_id if reached_role else digest_id
                        # Remote reminders need a frozen recipient before the outbox sends them.
                        if self._delivery is not None and target is None:
                            target = await sessions.router()
                            if target is None:
                                continue
                    budget.remaining -= 1
                    active_attempted = True
                    resume_after = f"{ticket.created_at}:{ticket.id}"
                    if triage:
                        text = self._triage_message(ticket, scan_stages[ticket.stage_id], age)
                    elif reminded:
                        text = (
                            f'"{ticket.title[:80]}" has stalled for {int(age // 60)} minutes, '
                            f"and its assignee {self._assignee_name(ticket, roles.names)} "
                            "has not acted on the earlier reminder. "
                            f"Stage: {rules.watched[ticket.stage_id]}. "
                            "Please check the work and decide the next step."
                        )
                    else:
                        text = (
                            f'"{ticket.title[:80]}" has stalled for {int(age // 60)} minutes. '
                            f"Assignee: {self._assignee_name(ticket, roles.names)}; "
                            f"stage: {rules.watched[ticket.stage_id]}. "
                            "Please check the work and decide the next step."
                        )
                    if quiet:
                        text += " " + UNTIMED_WAIT_NOTE
                    await self._append_reminder(
                        ticket,
                        event_id=event_id,
                        actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                        text=SYSTEM_MESSAGE_PREFIX + text,
                        recipient=target,
                        remote=self._delivery is not None,
                    )
                if finished:
                    if budget.remaining:
                        self._finished_after[(workspace, project_id)] = page.next_cursor
                    continue
                after = page.next_cursor
                if after is None:
                    # A complete active-ticket traversal also proves cached deletions absent.
                    for ticket_id in unseen_stalls:
                        self._runtime.backlog.observe(
                            project_id, ticket_id, None, "", False, self._clock()
                        )
                    unseen_stalls.clear()
                    self._cycles.pop((workspace, project_id), None)
                    break
                self._cycles[(workspace, project_id)] = (after, ceiling, unseen_stalls)
            if not budget.remaining and active_attempted:
                after = resume_after
                self._cycles[(workspace, project_id)] = (after, ceiling, unseen_stalls)
            if budget.remaining:
                await self._condition_wait_wakes(
                    workspace, project, board, roles, sessions, budget, deadline
                )
            if budget.remaining and scan_stages:
                # Merge reminders share the tick's ten-write budget with stall reminders.
                await self._merge_wakes(
                    workspace, project, scan_stages, roles, sessions, budget, deadline
                )
            if (
                after is not None
                or deferred
                or untriageable
                or unwritten_waits
                or unreadable_tickets
                or invalid_waits
            ):
                _logger.warning(
                    "Board stall scan project %s deferred work: "
                    "more tickets=%s, system windows=%d, "
                    "untriageable tickets=%d, unwritten waits=%d, "
                    "unreadable tickets=%s, invalid waits=%d",
                    project_id,
                    after is not None,
                    deferred,
                    untriageable,
                    unwritten_waits,
                    unreadable_tickets,
                    invalid_waits,
                )

    async def _condition_wait_wakes(
        self,
        workspace: int,
        project: Project,
        stages: Any,
        roles: Roles,
        sessions: _ScanSessions,
        budget: _ReminderBudget,
        deadline: float,
    ) -> None:
        """Evaluate one bounded page of waits and share the scanner's reminder budget."""
        if not self._runtime.beta_ready() or not await asyncio.to_thread(self._open):
            return
        if self._monotonic() >= deadline:
            return
        scope = (workspace, project.id)
        page = await asyncio.to_thread(
            self._runtime.beta.list_docs,
            project.id,
            "ticket_wait",
            after=self._condition_cursor.get(scope),
            limit=100,
        )
        self._condition_cursor[scope] = page.next_cursor
        waits = [
            _decode(doc.payload) for doc in page.items if doc.payload.get("status") == "waiting"
        ]
        if not waits:
            return
        urls: dict[str, bool] = {}
        previous_wait_id: str | None = None
        resume_set = False
        for wait in waits:
            if wait["kind"].startswith("pr_"):
                url = wait["target_ref"]
                if url in urls or len(urls) < CONDITION_WAIT_PR_CHECKS_PER_TICK:
                    urls[url] = urls.get(url, False) or wait["kind"] == "pr_checks_settled"
                elif not resume_set and previous_wait_id is not None:
                    self._condition_cursor[scope] = previous_wait_id.encode().hex()
                    resume_set = True
            previous_wait_id = wait["id"]
        statuses: dict[str, dict[str, Any]] = {}
        if urls and self._monotonic() < deadline and await asyncio.to_thread(self._open):
            credential, token = await self._github_credential(project.user_id)
            if credential != github_pr_status.PUBLIC_SCOPE and not github_pr_status.account_paused(
                credential, self._monotonic()
            ):
                for checks in (False, True):
                    selected = [
                        url for url, needs_checks in urls.items() if needs_checks is checks
                    ]
                    if (
                        not selected
                        or self._monotonic() >= deadline
                        or not await asyncio.to_thread(self._open)
                    ):
                        continue
                    try:
                        found = await github_pr_status.pull_request_statuses(
                            selected,
                            scope=credential,
                            token=token,
                            transport=self._github_transport,
                            deadline_s=min(
                                MERGE_READ_DEADLINE_S, max(0.01, deadline - self._monotonic())
                            ),
                            checks=checks,
                            include_metadata=True,
                            public_fallback=False,
                            pause_account=True,
                            now=self._monotonic,
                        )
                        statuses.update((status["url"], status) for status in found)
                    except Exception:
                        _logger.warning(
                            "Board scan could not read condition wait PRs", exc_info=True
                        )
        service = ConditionWaits(self._runtime.beta, project.id)
        stage_map = {stage.id: stage for stage in stages}
        await sessions.resolve(
            [wait["owner_session_id"] for wait in waits if wait.get("owner_session_id")]
        )
        for wait in waits:
            if (
                not budget.remaining
                or self._monotonic() >= deadline
                or not await asyncio.to_thread(self._open)
            ):
                return
            ticket = await asyncio.to_thread(
                self._runtime.tickets.get_ticket, project.id, wait["ticket_id"]
            )
            if ticket is None:
                continue
            target_ticket = None
            if wait["kind"] in {"ticket_done", "ask_answered"}:
                target_ticket = await asyncio.to_thread(
                    self._runtime.tickets.get_ticket, project.id, wait["target_ref"]
                )
            result = evaluate_wait(
                wait,
                now=int(self._clock()),
                pr_status=statuses.get(wait["target_ref"]),
                target_ticket=target_ticket,
                target_stage=stage_map.get(target_ticket.stage_id) if target_ticket else None,
            )
            if result is None:
                continue
            target = (
                await sessions.setter(wait["owner_session_id"])
                if wait.get("owner_session_id")
                else None
            )
            role_id = wait.get("owner_identity_id") or assignee_role(ticket.labels)
            if target is None and role_id not in roles.retired:
                target = await sessions.role(role_id)
            if target is None:
                target = await sessions.router()
            if target is None:
                continue
            outcome, summary = result
            event_id = reminder_id(workspace, project.id, ticket.id, wait["id"], kind="cond-wait")
            saved = await self._append_reminder(
                ticket,
                event_id=event_id,
                actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                text=SYSTEM_MESSAGE_PREFIX
                + f"T-{ticket.number}: condition {wait['kind']} {outcome}: {summary}",
                recipient=target,
                remote=self._delivery is not None,
            )
            if not saved and not await asyncio.to_thread(
                self._runtime.tickets.has_event, project.id, ticket.id, event_id
            ):
                continue
            budget.remaining -= 1
            await asyncio.to_thread(
                service.mark_due,
                wait["id"],
                outcome=outcome,
                summary=summary,
                now=int(self._clock()),
            )

    async def _merge_wakes(
        self,
        workspace: int,
        project: Project,
        active: dict[str, str],
        roles: Roles,
        sessions: _ScanSessions,
        budget: _ReminderBudget,
        deadline: float,
    ) -> None:
        """Remind each active ticket's role once about a newly merged linked PR.

        Each tick reads one page of tickets in the *active* stages after its own cursor, at most
        :data:`MERGE_CHECKS_PER_TICK` of their link lists and as many PR states, in one
        batch as the project owner's GitHub account. Reminders spend the remaining
        scan budget and never move or complete a ticket.
        """
        if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
            return
        credential, token = await self._github_credential(project.user_id)
        if credential == github_pr_status.PUBLIC_SCOPE:
            # Unauthenticated reads would spend the ticket page's shared hourly allowance.
            return
        if github_pr_status.account_paused(credential, self._monotonic()):
            return
        scope = (workspace, project.id)
        page = await asyncio.to_thread(
            self._runtime.tickets.scan_ticket_page,
            project.id,
            list(active),
            after=self._merge_cursor.get(scope),
        )
        self._merge_cursor[scope] = page.next_cursor
        link_ids = [
            ticket.id
            for ticket in page.items
            if needs_link(without_holds(ticket.labels), ticket.stage_id, active)
        ]
        linked = (
            await asyncio.to_thread(
                self._runtime.tickets.scan_linked_tickets, project.id, link_ids
            )
            if link_ids
            else set()
        )
        wanted = [
            ticket
            for ticket in page.items
            if assignee_role(ticket.labels) not in roles.retired
            and (
                stall_watched(
                    without_holds(ticket.labels),
                    ticket.stage_id,
                    active,
                    roles.names,
                    linked=ticket.id in linked,
                )
            )
        ]
        if not wanted:
            return
        with_links = await asyncio.to_thread(
            self._runtime.tickets.scan_output_tickets, project.id, [ticket.id for ticket in wanted]
        )
        ordered = [ticket for ticket in wanted if ticket.id in with_links]
        if not ordered:
            return
        now = self._monotonic()
        pending: dict[str, list[Ticket]] = {}
        reused: dict[str, list[Ticket]] = {}
        ticket_links: dict[str, list[str]] = {}

        def read_at(url: str) -> float:
            return self._merge_read.get((credential, url), (float("-inf"), None))[0]

        for index, ticket in enumerate(ordered):
            if index >= MERGE_CHECKS_PER_TICK or len(pending) >= MERGE_CHECKS_PER_TICK:
                # Resume after the last ticket whose links this tick read.
                last = ordered[index - 1]
                self._merge_cursor[scope] = f"{last.created_at}:{last.id}"
                break
            try:
                outputs = await asyncio.to_thread(
                    self._runtime.tickets.recent_events,
                    project.id,
                    ticket.id,
                    "output",
                    before=ticket.next_event_position,
                )
            except EnvelopeDecodeError:
                _logger.warning("Board scan skipped unreadable links on T-%s", ticket.number)
                continue
            urls = [
                url
                for url, _ in linked_pull_requests(
                    ((event.position, event.payload) for event in outputs), 20
                )
            ]
            # A full output page cannot establish a bare number's repository.
            ticket_links[ticket.id] = urls if len(outputs) < 20 else []
            due = []
            for url in urls:
                if (
                    not github_pr_status.is_github_pull_request(url)
                    or github_pr_status.is_settled(url)
                    or (*scope, ticket.id, url) in self._merge_reminded
                ):
                    continue
                if now - read_at(url) >= MERGE_REREAD_SECONDS:
                    due.append(url)
                else:
                    # Read recently, perhaps for another project: reuse that status for free.
                    reused.setdefault(url, []).append(ticket)
            # Least recently read first, so a ticket with many links reads each in turn.
            due.sort(key=read_at)
            full = False
            for url in due:
                if url not in pending and len(pending) >= MERGE_CHECKS_PER_TICK:
                    full = True
                    break
                pending.setdefault(url, []).append(ticket)
            if full:
                # Read this ticket's other links next tick, unless it alone fills a batch.
                last = ordered[index - 1] if index > 0 else ticket
                self._merge_cursor[scope] = f"{last.created_at}:{last.id}"
                break
        if self._monotonic() >= deadline or not await asyncio.to_thread(self._open):
            return
        statuses = [
            status
            for url in reused
            if (status := self._merge_read[(credential, url)][1]) is not None
        ]
        if pending:
            for url in pending:
                self._merge_read[(credential, url)] = (now, None)
            try:
                fetched = await github_pr_status.pull_request_statuses(
                    list(pending),
                    scope=credential,
                    token=token,
                    transport=self._github_transport,
                    deadline_s=MERGE_READ_DEADLINE_S,
                    checks=False,
                    public_fallback=False,
                    pause_account=True,
                    now=self._monotonic,
                )
            except Exception:
                _logger.warning("Board scan could not read pull request state", exc_info=True)
                fetched = []
            for status in fetched:
                self._merge_read[(credential, status["url"])] = (now, status)
            statuses.extend(fetched)
        if not statuses:
            return
        for url, listed in reused.items():
            pending.setdefault(url, []).extend(listed)
        fresh: dict[str, Ticket] = {}
        links = Counter(ticket.id for listed in pending.values() for ticket in listed)
        for status in statuses:
            url = status["url"]
            state = status.get("state")
            recent = state == "MERGED" and self._recent(status.get("merged_at"))
            # A private repository's PR state never reaches a reminder that members can see.
            public = status.get("public") is True
            if state is not None and (
                state == "CLOSED" or not public or (state == "MERGED" and not recent)
            ):
                github_pr_status.mark_settled(url)
            if not recent or not public:
                continue
            for listed in pending.get(url, []):
                # A reminder written this pass moves the ticket's snapshot on.
                ticket = fresh.get(listed.id, listed)
                if not budget.remaining:
                    return
                if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                    return
                target = await sessions.role(assignee_role(ticket.labels))
                if target is None:
                    target = await sessions.router()
                if target is None:
                    continue
                event_id = reminder_id(workspace, project.id, ticket.id, url, kind="merged")
                saved = await self._append_reminder(
                    ticket,
                    event_id=event_id,
                    actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                    text=SYSTEM_MESSAGE_PREFIX
                    + f'T-{ticket.number} "{ticket.title[:80]}": linked PR {url} merged. '
                    "Verify it delivers this ticket's approved change, then finish any duties "
                    "still open on the ticket. This reminder doesn't move or accept the ticket.",
                    recipient=target,
                    remote=self._delivery is not None,
                    clear_ask=lambda event, url=url, ticket_id=ticket.id: is_merge_ask_for(
                        Ask.from_event(event), url, linked_urls=ticket_links[ticket_id]
                    ),
                )
                budget.remaining -= 1
                if saved:
                    _log_merged(project.id, ticket.id, url, status.get("merged_at"))
                if (
                    saved
                    and links[ticket.id] > 1
                    and (
                        reread := await asyncio.to_thread(
                            self._runtime.tickets.get_ticket, project.id, ticket.id
                        )
                    )
                ):
                    fresh[ticket.id] = reread
                if saved or await asyncio.to_thread(
                    self._runtime.tickets.has_event, project.id, ticket.id, event_id
                ):
                    self._merge_reminded[(*scope, ticket.id, url)] = True

    def _recent(self, merged_at: object) -> bool:
        """A merge from the last day, so old merges don't wake every active ticket at once."""
        if not isinstance(merged_at, str):
            return False
        try:
            when = datetime.fromisoformat(merged_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return False
        return self._clock() - when <= MERGED_RECENT_SECONDS

    @staticmethod
    def _triage_candidate(ticket: Ticket, initial: str | None) -> bool:
        return ticket.stage_id == initial and not any(
            label.get("key") in ("assignee", "waiting", "needs-human") for label in ticket.labels
        )

    @staticmethod
    def _triage_created(events: Sequence[PendingNotification]) -> PendingNotification | None:
        created = next(
            (event for event in events if event.kind == "created" and event.position == 0), None
        )
        if created is None:
            return None
        if created.actor.agent_id is not None or created.actor.session_id is not None:
            return None
        if any(
            not system_event(event)
            and (event.actor.agent_id is not None or event.actor.session_id is not None)
            for event in events
        ):
            return None
        return created

    @staticmethod
    def _triage_message(ticket: Ticket, stage_name: str, age: float) -> str:
        return (
            f"A ticket a person filed is still untriaged in {stage_name}, with no assignee:\n"
            f'- "{ticket.title[:80]}" (`{ticket.id}`), filed {max(1, int(age // 60))} min ago: '
            "no assignee"
            + (
                ""
                if any(label.get("key") == "kind" for label in ticket.labels)
                else " and no kind"
            )
            + "\nTriage it now: set `kind` and `assignee` and open that role's session, "
            "or move it on."
        )

    @classmethod
    def _assignee_name(cls, ticket: Ticket, roles: Mapping[str, str]) -> str:
        role = roles.get(assignee_role(ticket.labels))
        if role is not None:
            return role
        agent = agent_label(ticket.labels)
        reason = f"agent: {agent[:80]}" if agent else "a linked agent session"
        return f"{assignee_person(ticket.labels)} ({reason})"
