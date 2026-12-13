"""Rotate through active boards and remind the router about stalled or untriaged work."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any

import httpx
from cachetools import LRUCache
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError
from omnigent.entities import Conversation, Project
from omnigent.factory.assignees import Roles, assigned_identity, assigned_person, project_roles
from omnigent.factory.background import background_scope
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.stages import project_stages, review_stage
from omnigent.factory.ticket_outputs import linked_pull_requests
from omnigent.factory.ticket_store import EventActor, PendingNotification, ScanEvent, Ticket
from omnigent.server import github_pr_status
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

_logger = logging.getLogger(__name__)
SCAN_SECONDS = 60
SCAN_LEASE = "factory-board-stall-scan"
SYSTEM_ACTOR = uuid.uuid5(uuid.NAMESPACE_URL, "omnigent:board-stall-scanner").hex
#: The most linked pull requests whose state one tick reads per project.
MERGE_CHECKS_PER_TICK = 10
#: How long before the scan reads the same pull request's state again.
MERGE_REREAD_SECONDS = 300.0
#: How long one tick waits for GitHub before moving on.
MERGE_READ_DEADLINE_S = 10.0
#: Only merges this recent wake a role, so old merges don't wake every review ticket.
MERGED_RECENT_SECONDS = 24 * 3600
SYSTEM_MESSAGE_PREFIX = (
    "Automatic board check: the board stall scanner wrote this message. "
    "The project owner did not write this message.\n"
)


def reminder_id(
    workspace: int, project: str, ticket: str, generation: str, *, kind: str = "stall"
) -> str:
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"board-{kind}-v1:{workspace}:{project}:{ticket}:{generation}"
    ).hex


async def _public_credential(_user_id: str | None) -> tuple[str, str | None]:
    return github_pr_status.PUBLIC_SCOPE, None


def system_event(event: PendingNotification) -> bool:
    """An agent identity writing without an acting session is a system writer."""
    return event.actor.agent_id is not None and event.actor.session_id is None


def parse_wait(ticket: Ticket) -> tuple[str, float, str] | None:
    """Read a waiting timestamp with an explicit timezone and its optional note."""
    for label in ticket.labels:
        if label["key"] != "waiting":
            continue
        raw = label.get("value", "")
        when, _, note = raw.strip().partition(" ")
        try:
            parsed = datetime.fromisoformat(when)
            # Never guess the setter's timezone; retain ambiguous waits for correction.
            if parsed.tzinfo is not None:
                return raw, parsed.timestamp(), note.strip()
        except (ValueError, OverflowError):
            pass
    return None


def wait_origin(events: list[ScanEvent], raw: str) -> ScanEvent | None:
    """Identify a proven transition into this wait within the bounded activity window."""
    if any(event.payload_unreadable for event in events):
        return None
    # Without the earlier label snapshot in these twenty events, use the router fallback.
    known = False
    previous = None
    origin = None
    for event in reversed(events):
        payload = event.payload or {}
        changes = payload.get("changes", {})
        labels = (
            payload.get("labels")
            if event.kind == "created"
            else (changes.get("labels") if isinstance(changes, dict) else None)
        )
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


class BoardScan:
    def __init__(
        self,
        runtime: FactoryRuntime,
        owner_scope: Callable[[str | None], AbstractContextManager[object]],
        digest_writes: Callable[[], bool],
        router: Callable[[Project], Conversation | None],
        *,
        enabled: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        github_transport: httpx.AsyncBaseTransport | None = None,
        github_credential: Callable[[str | None], Awaitable[tuple[str, str | None]]] | None = None,
    ) -> None:
        self._runtime = runtime
        self._owner_scope = owner_scope
        self._digest_writes = digest_writes
        self._router = router
        self._enabled = enabled
        self._clock = clock
        self._monotonic = monotonic
        self._holder = uuid.uuid4().hex
        self._next_at = 0.0
        self._project_after: tuple[int, str] | None = None
        self._cycles: dict[tuple[int, str], tuple[str | None, str]] = {}
        self._finished_after: dict[tuple[int, str], str | None] = {}
        self._github_transport = github_transport
        self._github_credential = github_credential or _public_credential
        # Merged links this process already reminded about; the event id is the durable dedupe.
        self._merge_reminded: LRUCache[tuple[int, str, str, str], bool] = LRUCache(4096)
        # Each PR's last read by account: when, and the status, which every project reuses.
        self._merge_read: LRUCache[tuple[str, str], tuple[float, dict[str, Any] | None]] = (
            LRUCache(4096)
        )
        # Each project's own rotation through its review tickets.
        self._merge_cursor: dict[tuple[int, str], str | None] = {}

    def _open(self) -> bool:
        return self._enabled() and self._runtime.background_enabled() and self._digest_writes()

    async def maybe_scan(self, *, leased: bool, renew: Callable[[], bool] | None = None) -> None:
        """Use the notification election, or take a separate lease for sharded ticks."""
        if not await asyncio.to_thread(self._open) or self._monotonic() < self._next_at:
            return
        self._next_at = self._monotonic() + SCAN_SECONDS
        deadline = self._monotonic() + 90
        try:
            if leased:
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
            for workspace, project_id in keys[:4]:
                if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                    return
                try:
                    with background_scope(workspace):
                        await self._project(workspace, project_id, deadline)
                except Exception:
                    _logger.warning(
                        "Board stall scan deferred project %s", project_id, exc_info=True
                    )
                self._project_after = (workspace, project_id)
            if len(keys) <= 4:
                self._project_after = None
        except (SQLAlchemyError, ValueError, EnvelopeCipherUnavailableError):
            _logger.warning("Board stall scan unavailable", exc_info=True)

    async def _project(self, workspace: int, project_id: str, deadline: float) -> None:
        project = await asyncio.to_thread(self._runtime.project, project_id)
        if project is None:
            self._cycles.pop((workspace, project_id), None)
            self._finished_after.pop((workspace, project_id), None)
            return
        scope = await asyncio.to_thread(self._owner_scope, project.user_id)
        with scope:
            if not await asyncio.to_thread(self._runtime.project_active, project):
                return
            raw = project.config.get("reliability")
            settings = raw if isinstance(raw, dict) else {}
            if settings.get("enabled") is False:
                return
            thresholds = settings.get("stage_minutes")
            thresholds = thresholds if isinstance(thresholds, dict) else {}
            stall_minutes = settings.get("stall_minutes", 30)
            if (
                not isinstance(stall_minutes, (int, float))
                or isinstance(stall_minutes, bool)
                or not stall_minutes > 0
            ):
                stall_minutes = 30
            configured = await asyncio.to_thread(factory_settings, project.config)
            stage_list = project_stages(configured)
            board = stage_list.stages
            stages = {
                stage.id: stage.name
                for stage in board
                if not stage.is_complete and thresholds.get(stage.id) not in (0, False)
            }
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
            after, ceiling = self._cycles.get((workspace, project_id), (None, ""))
            attempts = deferred = untriageable = unwritten_waits = 0
            invalid_waits = 0
            unreadable_tickets: list[int | None] = []
            active_attempted = router_loaded = False
            router_session = None
            resume_after = after
            # Merge reminders go only to tickets in the project's review stage.
            review_at = review_stage(configured, stage_list)
            review = (
                {review_at.id: review_at.name}
                if review_at is not None and not review_at.is_complete
                else {}
            )
            for page_index in range(6):
                finished = page_index == 0
                if not finished and (not scan_stages or attempts >= 10):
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
                    and parse_wait(ticket) is None
                    for ticket in page.items
                )
                # Without an `agent` label, a person's ticket needs a linked agent session.
                link_ids = (
                    []
                    if finished
                    else [ticket.id for ticket in page.items if self._needs_link(ticket, stages)]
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
                            self._eligible(ticket, stages, roles.names)
                            or ticket.id in linked
                            or self._triage_candidate(ticket, initial.id if initial else None)
                        )
                    )
                    or ((wait := parse_wait(ticket)) is not None and wait[1] <= self._clock())
                ]
                activity = (
                    await asyncio.to_thread(
                        self._runtime.tickets.scan_ticket_activity,
                        project_id,
                        [ticket.id for ticket in candidates],
                        payload_ticket_ids=[
                            ticket.id for ticket in candidates if parse_wait(ticket)
                        ],
                    )
                    if candidates
                    else {}
                )
                for ticket in candidates:
                    events = sorted(
                        activity.get(ticket.id, []), key=lambda event: event.position, reverse=True
                    )
                    if any(event.payload_unreadable for event in events):
                        unreadable_tickets.append(ticket.number)
                    wait = parse_wait(ticket)
                    if wait is not None:
                        if attempts >= 10:
                            break
                        if (
                            not await asyncio.to_thread(self._open)
                            or self._monotonic() >= deadline
                        ):
                            return
                        origin = wait_origin(events, wait[0])
                        setter = origin.actor.session_id if origin else None
                        target = (
                            await asyncio.to_thread(
                                self._runtime.project_session, project, setter, label_keys=()
                            )
                            if setter
                            else None
                        )
                        if target is None:
                            if not router_loaded:
                                router_session = await asyncio.to_thread(self._router, project)
                                router_loaded = True
                            target = router_session
                        if target is None:
                            continue
                        attempts += 1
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
                        saved = await asyncio.to_thread(
                            self._runtime.tickets.append_scan_reminder,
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
                            recipient=target.id,
                        )
                        unwritten_waits += not saved
                        continue
                    triage = self._triage_candidate(ticket, initial.id if initial else None)
                    genuine = (
                        self._triage_created(events)
                        if triage
                        else next((event for event in events if not system_event(event)), None)
                    )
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
                    event_id = reminder_id(
                        workspace,
                        project_id,
                        ticket.id,
                        genuine.id,
                        kind="untriaged" if triage else "stall",
                    )
                    minutes = (
                        triage_minutes
                        if triage
                        else thresholds.get(ticket.stage_id, stall_minutes)
                    )
                    minutes = (
                        minutes
                        if isinstance(minutes, (int, float))
                        and not isinstance(minutes, bool)
                        and minutes > 0
                        else stall_minutes
                    )
                    age = self._clock() - genuine.created_at
                    if (
                        age < minutes * 60
                        or any(event.id == event_id for event in events)
                        or attempts >= 10
                    ):
                        continue
                    if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                        return
                    attempts += 1
                    active_attempted = True
                    resume_after = f"{ticket.created_at}:{ticket.id}"
                    text = (
                        self._triage_message(ticket, scan_stages[ticket.stage_id], age)
                        if triage
                        else (
                            f'"{ticket.title[:80]}" has stalled for {int(age // 60)} minutes. '
                            f"Assignee: {self._assignee_name(ticket, roles.names)}; "
                            f"stage: {stages[ticket.stage_id]}. "
                            "Please check the work and decide the next step."
                        )
                    )
                    await asyncio.to_thread(
                        self._runtime.tickets.append_scan_reminder,
                        ticket,
                        event_id=event_id,
                        actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                        text=SYSTEM_MESSAGE_PREFIX + text,
                    )
                if finished:
                    if attempts < 10:
                        self._finished_after[(workspace, project_id)] = page.next_cursor
                    continue
                after = page.next_cursor
                if after is None:
                    self._cycles.pop((workspace, project_id), None)
                    break
                self._cycles[(workspace, project_id)] = (after, ceiling)
            if attempts >= 10 and active_attempted:
                after = resume_after
                self._cycles[(workspace, project_id)] = (after, ceiling)
            if attempts < 10 and review:
                # Merge reminders share the tick's ten-write budget with stall reminders.
                attempts += await self._merge_wakes(
                    workspace, project, review, roles, 10 - attempts, deadline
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

    async def _merge_wakes(
        self,
        workspace: int,
        project: Project,
        review: dict[str, str],
        roles: Roles,
        writes: int,
        deadline: float,
    ) -> int:
        """Remind review tickets' roles once about a newly merged linked PR.

        Each tick reads one page of review tickets after its own cursor, at most
        :data:`MERGE_CHECKS_PER_TICK` of their link lists and as many PR states, in one
        batch as the project owner's GitHub account, and writes at most *writes*
        reminders. It returns how many it wrote, and never moves or completes a ticket.
        """
        if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
            return 0
        credential, token = await self._github_credential(project.user_id)
        if credential == github_pr_status.PUBLIC_SCOPE:
            # Unauthenticated reads would spend the ticket page's shared hourly allowance.
            return 0
        if github_pr_status.account_paused(credential, self._monotonic()):
            return 0
        scope = (workspace, project.id)
        page = await asyncio.to_thread(
            self._runtime.tickets.scan_ticket_page,
            project.id,
            list(review),
            after=self._merge_cursor.get(scope),
        )
        self._merge_cursor[scope] = page.next_cursor
        link_ids = [ticket.id for ticket in page.items if self._needs_link(ticket, review)]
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
            if self._role(ticket) not in roles.retired
            and (self._eligible(ticket, review, roles.names) or ticket.id in linked)
        ]
        if not wanted:
            return 0
        with_links = await asyncio.to_thread(
            self._runtime.tickets.scan_output_tickets, project.id, [ticket.id for ticket in wanted]
        )
        ordered = [ticket for ticket in wanted if ticket.id in with_links]
        if not ordered:
            return 0
        now = self._monotonic()
        pending: dict[str, list[Ticket]] = {}
        reused: dict[str, list[Ticket]] = {}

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
            due = []
            for url, _ in linked_pull_requests(
                ((event.position, event.payload) for event in outputs), 20
            ):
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
            return 0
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
            return 0
        for url, listed in reused.items():
            pending.setdefault(url, []).extend(listed)
        written = 0
        router: Conversation | None = None
        router_loaded = False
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
                if written >= writes:
                    return written
                if not await asyncio.to_thread(self._open) or self._monotonic() >= deadline:
                    return written
                target = await asyncio.to_thread(self._assignee_session, project, ticket, roles)
                if target is None:
                    if not router_loaded:
                        router = await asyncio.to_thread(self._router, project)
                        router_loaded = True
                    target = router
                if target is None:
                    continue
                event_id = reminder_id(workspace, project.id, ticket.id, url, kind="merged")
                saved = await asyncio.to_thread(
                    self._runtime.tickets.append_scan_reminder,
                    ticket,
                    event_id=event_id,
                    actor=EventActor(user_id=project.user_id, agent_id=SYSTEM_ACTOR),
                    text=SYSTEM_MESSAGE_PREFIX
                    + f'T-{ticket.number} "{ticket.title[:80]}": PR {url} merged. '
                    "Before closing, confirm its merged head matches this ticket's approved "
                    "SHA and that nothing else on the ticket is still open.",
                    recipient=target.id,
                )
                written += saved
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
        return written

    def _recent(self, merged_at: object) -> bool:
        """A merge from the last day, so old merges don't wake every review ticket at once."""
        if not isinstance(merged_at, str):
            return False
        try:
            when = datetime.fromisoformat(merged_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return False
        return self._clock() - when <= MERGED_RECENT_SECONDS

    def _assignee_session(
        self, project: Project, ticket: Ticket, roles: Roles
    ) -> Conversation | None:
        """The assigned role's live session, while it still works as that role here."""
        role_id = self._role(ticket)
        if not role_id or role_id in roles.retired:
            return None
        identity = self._runtime.identities.get_identity(project.id, role_id)
        if identity is None:
            return None
        session = self._runtime.project_session(project, identity.active_session_id)
        if session is None or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != role_id:
            return None
        return session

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

    @staticmethod
    def _role(ticket: Ticket) -> str:
        return next(
            (
                assigned_identity(label.get("value")) or ""
                for label in ticket.labels
                if label.get("key") == "assignee"
            ),
            "",
        )

    @classmethod
    def _eligible(cls, ticket: Ticket, stages: dict[str, str], roles: Mapping[str, str]) -> bool:
        return (
            ticket.stage_id in stages
            and (cls._role(ticket) in roles or cls._agent_handled(ticket))
            and not any(label.get("key") in ("waiting", "needs-human") for label in ticket.labels)
        )

    @staticmethod
    def _person(ticket: Ticket) -> str:
        """The email of a person assignee, or empty for a role, a legacy name or none."""
        value = next(
            (label.get("value") for label in ticket.labels if label.get("key") == "assignee"), ""
        )
        return assigned_person(value) or ""

    @staticmethod
    def _agent_label(ticket: Ticket) -> str:
        value = next(
            (label.get("value") for label in ticket.labels if label.get("key") == "agent"), ""
        )
        return value if isinstance(value, str) else ""

    @classmethod
    def _agent_handled(cls, ticket: Ticket) -> bool:
        """A person's ticket whose `agent` label records that their own agent works it."""
        return bool(cls._person(ticket)) and bool(cls._agent_label(ticket))

    @classmethod
    def _needs_link(cls, ticket: Ticket, stages: dict[str, str]) -> bool:
        """A person's unlabelled ticket that qualifies only with a linked agent session."""
        return (
            ticket.stage_id in stages
            and bool(cls._person(ticket))
            and not cls._agent_label(ticket)
            and not any(label.get("key") in ("waiting", "needs-human") for label in ticket.labels)
        )

    @classmethod
    def _assignee_name(cls, ticket: Ticket, roles: Mapping[str, str]) -> str:
        role = roles.get(cls._role(ticket))
        if role is not None:
            return role
        agent = cls._agent_label(ticket)
        reason = f"agent: {agent[:80]}" if agent else "a linked agent session"
        return f"{cls._person(ticket)} ({reason})"
