"""Owner-private, project-scoped ticket APIs. There is intentionally no delete route."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.exc import StatementError

from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import shared_read_scope
from omnigent.db.workspace_cache import WorkspaceScopedCache, WorkspaceScopedSet
from omnigent.entities.project_routing import LEAD_NAME
from omnigent.entities.project_ticket import (
    INTAKE_REQUESTER_PREFIX,
    LABEL_KEYS_MAX,
    TICKET_EVENT_POSITION_MAX,
    TICKET_PAGE_MAX,
    AddTicketOutputs,
    CommentOnTicket,
    CreateTicket,
    FileIntakeTicket,
    ImportPullRequest,
    LandTicketRequest,
    LinkRelatedTicket,
    LinkTicketSession,
    MarkTicketSeen,
    RevertDraftRequest,
    SetTicketOwner,
    TicketActor,
    TicketEventKind,
    TicketLabel,
    TicketLabelKeys,
    TicketStageId,
    UpdateTicket,
    UpdateTicketStages,
    parse_ticket_number,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.policies.builder import load_session_usage_and_tree
from omnigent.runtime.project_ticket_instructions import (
    FINAL_UPDATE_REMINDER,
    PROJECT_TICKET_WORK_INSTRUCTION,
)
from omnigent.server import (
    github_pr_intake,
    github_pr_status,
    product_approval,
    project_deploy_status,
    project_release,
    running_commit,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    RESERVED_USER_LOCAL,
    AuthProvider,
)
from omnigent.server.persona_mentions import (
    Mention,
    MentionRateLimiter,
    PersonaMentionTargets,
    deliver_mentions,
    find_mentions,
    outside_code,
    person_aliases,
    project_team,
    split_mentions,
)
from omnigent.server.project_kpis import (
    LANDED_COMMIT_LABELS,
    day_of,
    day_start,
    landed_commit,
    landed_stage_ids,
    ticket_times,
)
from omnigent.server.project_landing import RISK_OK_LABEL, could_supersede, is_pure_rebase
from omnigent.server.project_line_stats import (
    LINE_STATS_BATCH_MAX,
    MissingLineStats,
    RecordedLineStats,
    RecordLineStats,
)
from omnigent.server.project_reliability import settings as reliability_settings
from omnigent.server.project_router import router_session_ids
from omnigent.server.project_status_cache import project_status_cache
from omnigent.server.project_status_spend import project_total_cents
from omnigent.server.role_side_chat import refuse_role_side_chat
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes._sessions.common import (
    _session_running_since,
    _session_status_cache,
)
from omnigent.server.routes._sessions.helpers import (
    _permission_level_from_grants,
    _resolve_harness,
)
from omnigent.server.routes.scheduled_task_permissions import (
    refuse_agent_without_source,
    request_from_agent,
)
from omnigent.server.session_orchestration import require_named_source_private
from omnigent.server.session_reads import SessionReader, request_session_reads
from omnigent.server.single_flight import AsyncSharedBuilds
from omnigent.server.slack_responder import responder_write_guard
from omnigent.server.ticket_responder import assignee_name
from omnigent.server.ticket_review import (
    APPROVED_LABEL,
    RouteLimiter,
    approval_can_be_superseded,
    approval_keys,
    approving_reviewer_ids,
    check_approval_change,
    find_reviewer,
    is_approval_label,
    is_approver_session,
    is_reviewer_session,
    label_value,
    other_repository_approvals,
    reviewer_handoff_message,
    superseding_sha,
    to_reviewer_message,
    to_worker_message,
)
from omnigent.server.ticket_stall import (
    BoardStall,
    WorkerState,
    card_stall_after,
    in_working_stage,
    ticket_stall,
    ticket_wait,
    ticket_working,
    wait_clock,
)
from omnigent.server.ticket_summary import TicketSummarizer, build_ticket_summarizer
from omnigent.server.usage_events import (
    COST_EVENT,
    note_ticket_acted,
    record_usage_event,
    usage_event_store,
)
from omnigent.stores import AgentStore, ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.conversation_store import SessionActivity
from omnigent.stores.project_ticket_store import ProjectTicketStore, TicketActivitySessions
from omnigent.telemetry.surface import resolve_client_surface, resolve_sign_off_client
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes


@contextmanager
def _storage_errors() -> Iterator[None]:
    try:
        yield
    except StatementError as exc:
        if not isinstance(exc.orig, ValueError):
            raise
        raise OmnigentError(
            "Ticket content exceeds its storage limit", code=ErrorCode.INVALID_INPUT
        ) from exc


def trailing_window_start(days: int) -> str:
    """First UTC day of a trailing window of *days* days ending today, as ``"YYYY-MM-DD"``."""
    from omnigent.db.utils import now_epoch

    today = datetime.fromtimestamp(now_epoch(), tz=UTC).date()
    return (today - timedelta(days=days - 1)).isoformat()


def linked_sessions_cost(
    session_ids: list[str], conversations: ConversationStore
) -> dict[str, Any]:
    """
    Sum the recorded cost of *session_ids*, each including its sub-agent subtree.

    A linked session spawned inside another linked session is already in its
    ancestor's subtree, so it is listed but not added again. A session with no
    priced turn reports ``cost_usd: None`` rather than ``0``.
    """
    linked = set(session_ids)
    rows: list[dict[str, Any]] = []
    total = 0.0
    unpriced = 0
    for session_id in session_ids:
        usage, tree = load_session_usage_and_tree(session_id, conversations)
        parents = {conv.id: conv.parent_conversation_id for conv in tree}
        ancestor = parents.get(session_id)
        nested = False
        while ancestor is not None:
            if ancestor in linked:
                nested = True
                break
            ancestor = parents.get(ancestor)
        cost: float | None = None
        if "total_cost_usd" in usage:
            try:
                cost = float(usage["total_cost_usd"])
            except (TypeError, ValueError):
                cost = None
        if cost is None:
            unpriced += 1
        elif not nested:
            total += cost
        rows.append({"session_id": session_id, "cost_usd": cost, "nested": nested})
    return {
        "cost_usd": total,
        "session_count": len(session_ids),
        "unpriced_sessions": unpriced,
        "sessions": rows,
    }


def attributed_ticket_spend(
    project_id: str,
    ticket_id: str,
    created_at: int,
    linked: list[str],
    *,
    user_id: str | None,
    tickets: ProjectTicketStore,
    conversations: ConversationStore,
    usage: Any,
    today_utc: str,
) -> dict[str, int]:
    """Each root session's micro-dollars of spend credited to the ticket, all time.

    The same per-turn rules as telemetry's spend by ticket
    (:func:`~omnigent.server.project_spend_attribution.ticket_credits`), so a long-running
    session that works several tickets gives each only the turns spent on it. A session-day
    is credited from that session and day alone, so only the ticket's own days (from its
    creation) and the root sessions that acted on it or are linked to it are read.

    :param linked: Sessions linked to the ticket, credited even without ticket events.
    :param usage: The usage-event store, or ``None`` when turn costs aren't logged.
    :returns: Root session ID to micro-dollars, for roots credited anything.
    """
    from omnigent.server.project_spend_attribution import (
        finished_at,
        finished_spans,
        ticket_spend_by_root,
    )

    since_day = day_of(created_at)
    since = day_start(since_day)
    activity = tickets.session_ticket_events(project_id, user_id=user_id, since_epoch=since)
    links = tickets.ticket_session_links(project_id, user_id=user_id)
    # Which sessions logged turn costs; only the ticket's root families' turns are read below.
    costed = (
        set()
        if usage is None
        else usage.sessions_with_events(project_id, COST_EVENT, since_epoch=since)
    )
    sessions = {session_id for _, session_id, _ in [*activity, *links]} | set(linked) | costed
    root_of = conversations.get_root_conversation_ids(sorted(sessions)) if sessions else {}

    def root(session_id: str) -> str:
        return root_of.get(session_id, session_id)

    touched = {root(session_id) for session_id in linked}
    touched.update(root(s) for t, s, _ in [*activity, *links] if t == ticket_id)
    if not touched:
        return {}
    rows = [
        (root_id, day, micros, "")
        for root_id, day, micros in conversations.list_project_daily_costs(
            uuid_to_bytes(project_id).hex(), since_day, today_utc
        )
        if root_id in touched
    ]
    # Turns only split recorded spend, so without spend rows there's nothing to read.
    family = [session_id for session_id in costed if root(session_id) in touched]
    turns = (
        usage.session_micros(project_id, COST_EVENT, since_epoch=since, session_ids=family)
        if usage is not None and rows and family
        else []
    )
    histories = tickets.stage_histories(project_id, user_id=user_id)
    return ticket_spend_by_root(
        ticket_id,
        rows,
        root_of,
        [event for event in activity if root(event[1]) in touched],
        [link for link in links if root(link[1]) in touched],
        finished_at(histories),
        turns,
        finished_spans(histories),
    )


@dataclass(frozen=True)
class _CardActivity:
    """A page of cards' linked sessions, their activity and agents: the same for every viewer."""

    links: dict[str, TicketActivitySessions]
    sessions: dict[str, SessionActivity]
    identities: dict[str, tuple[str, str | None, str | None]]


# One build of card activity serves every viewer of the same tickets until a ticket write
# or a role change; the time limit bounds staleness from other server processes and
# session-only changes.
_CARD_ACTIVITY_MAX = 512
_CARD_ACTIVITY_TTL_S = 3.0
# A version is (ticket writes, role changes) for the project.
_CardVersion = tuple[int, int]
_card_activity: OrderedDict[tuple[Any, ...], tuple[_CardVersion, float, _CardActivity]] = (
    OrderedDict()
)
_card_activity_lock = threading.Lock()


def _kept_card_activity(key: tuple[Any, ...], version: _CardVersion) -> _CardActivity | None:
    with _card_activity_lock:
        kept = _card_activity.get(key)
        if kept is None or kept[0] != version or kept[1] <= time.monotonic():
            return None
        _card_activity.move_to_end(key)
        return kept[2]


# Builds in progress by (key, version), so viewers whose lanes went stale together, as
# every viewer's does after a ticket write, wait for one build instead of each running it.
# custom-lint: disable-next=workspace-scoped-cache -- keys start with the workspace id
_card_activity_builds: AsyncSharedBuilds[_CardActivity] = AsyncSharedBuilds()


def _keep_card_activity(
    key: tuple[Any, ...], version: _CardVersion, activity: _CardActivity
) -> None:
    with _card_activity_lock:
        _card_activity[key] = (version, time.monotonic() + _CARD_ACTIVITY_TTL_S, activity)
        _card_activity.move_to_end(key)
        while len(_card_activity) > _CARD_ACTIVITY_MAX:
            _card_activity.popitem(last=False)


# The harness of each agent bundle, for card agents: a bundle's location names one version of it,
# so an updated agent is read afresh. A bundle that fails to resolve, such as a missing one, is
# kept as such only briefly, so it isn't retried on every card yet recovers on its own.
_CARD_HARNESS_MAX = 1024
_CARD_HARNESS_FAILURE_TTL_S = 60.0
_card_harnesses: OrderedDict[tuple[str, str, str | None], tuple[str | None, float]] = OrderedDict()
_card_harnesses_lock = threading.Lock()


def _card_harness(row: Any, agent: Any, *, agent_cache: Any, agents_by_id: Any) -> str | None:
    """*row*'s harness as :func:`_resolve_harness` gives it, resolved once per agent bundle."""
    if row.harness_override:
        return row.harness_override
    key = (agent.id, agent.bundle_location, row.sub_agent_name)
    now = time.monotonic()
    with _card_harnesses_lock:
        kept = _card_harnesses.get(key)
        if kept is not None and kept[1] > now:
            _card_harnesses.move_to_end(key)
            return kept[0]
    harness = _resolve_harness(row, agent_cache=agent_cache, agents_by_id=agents_by_id)
    expires_at = float("inf") if harness is not None else now + _CARD_HARNESS_FAILURE_TTL_S
    with _card_harnesses_lock:
        _card_harnesses[key] = (harness, expires_at)
        _card_harnesses.move_to_end(key)
        while len(_card_harnesses) > _CARD_HARNESS_MAX:
            _card_harnesses.popitem(last=False)
    return harness


def _has_running_agents(
    session_ids: list[str], sessions: dict[str, SessionActivity], *, has_more: bool
) -> bool | None:
    unknown = has_more
    for session_id in session_ids:
        activity = sessions.get(session_id)
        if activity is None or activity.archived is None:
            unknown = True
            continue
        if activity.archived:
            continue
        # Use this linked session's own turn, without project or child rollups.
        status = _session_status_cache.get(session_id, activity.live_status)
        if status == "running":
            return True
        if status not in ("idle", "waiting", "failed"):
            unknown = True
    return None if unknown else False


_logger = logging.getLogger(__name__)

# Approval prompts shown on one ticket; more stay in the Inbox.
TICKET_APPROVALS_MAX = 5


def _pending_approvals(session_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Each session's parked approval prompts, from the in-process index.

    A sub-agent's prompt is mirrored into its parent's list, so a role's Task
    agents' prompts show under the role's session too.
    """
    from omnigent.runtime import pending_elicitations

    counts = pending_elicitations.counts_for(list(dict.fromkeys(session_ids)))
    return {
        session_id: pending_elicitations.snapshot_for(session_id)
        for session_id, count in counts.items()
        if count
    }


def _prompt_text(event: dict[str, Any]) -> str:
    """A parked prompt's message and tool call as one string, to look for ticket IDs in."""
    return json.dumps(event.get("params"), default=str)


def _is_blocking(event: dict[str, Any]) -> bool:
    """False for a prompt the agent keeps working past, such as a Codex async question."""
    params = event.get("params")
    return not (isinstance(params, dict) and params.get("is_blocking") is False)


def _ticket_prompts(
    ticket_id: str,
    session_ids: list[str],
    prompts: dict[str, list[tuple[dict[str, Any], str]]],
    only_ticket: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Split the linked sessions' prompts into ones about the ticket and paused sessions.

    Every prompt of a session working on just this ticket is about it, such as a
    worker asking to push its branch. For a session on several tickets, like a role,
    a prompt is about the ticket when its tool call or message names the ticket's
    ID, as every ticket tool acting on it does. The rest, such as a role editing its
    scheduled task, stay in that session's chat and the Inbox; the ticket only lists
    the sessions they keep paused.

    :param only_ticket: The one ticket ID of each session linked to exactly one.
    """
    names = (ticket_id, str(uuid.UUID(hex=ticket_id)))
    about: list[dict[str, Any]] = []
    paused: list[str] = []
    for session_id in dict.fromkeys(session_ids):
        own = only_ticket.get(session_id) == ticket_id
        for event, text in prompts.get(session_id, ()):
            if own or any(name in text for name in names):
                about.append({"session_id": session_id, "event": event})
            elif _is_blocking(event) and session_id not in paused:
                paused.append(session_id)
    return about[:TICKET_APPROVALS_MAX], paused


# Intake tickets one project may file on another project's board per rolling hour.
INTAKE_TICKETS_PER_HOUR = 10


def intake_description(source_name: str, sender: str | None, description: str) -> str:
    """Prefix an intake ticket's description with where it came from."""
    on_behalf = f" on behalf of {sender}" if sender else ""
    note = (
        f"> **From the {source_name} project.** Filed by one of its agents{on_behalf}. "
        "This project's own rules and approvals apply."
    )
    return f"{note}\n\n{description}".rstrip()


_mention_limiter = MentionRateLimiter()
_mention_tasks: WorkspaceScopedSet[asyncio.Task[None]] = WorkspaceScopedSet()
# A ticket rarely has more; it bounds GitHub reads per view.
_PULL_REQUEST_STATUS_MAX = 20


def _spawn_mention_delivery(
    request: Request,
    targets: PersonaMentionTargets,
    project: Any,
    ticket: dict[str, Any],
    text: str,
    mentions: list[Mention],
    who: TicketActor,
) -> None:
    """Wake each cc'd persona in the background, so posting never waits on a restore."""
    app = request.app
    notifications = getattr(app.state, "project_ticket_notifications", None)
    if notifications is None:
        return
    if not mentions:
        return

    async def deliver(session_id: str, stable_id: str, message: str) -> bool:
        # An agent's mention is routine; a person's wakes the role at once.
        return await notifications.deliver_to_session(
            app,
            project,
            session_id,
            stable_id=stable_id,
            text=message,
            routine=who.session_id is not None,
        )

    async def run() -> None:
        wanted = mentions
        # A human comment already wakes the router through the ticket update itself.
        if who.session_id is None:
            from omnigent.server.project_router import project_router

            router_id = (await project_router(app, project)).identity_id
            wanted = [entry for entry in mentions if entry.id != router_id]
            if not wanted:
                return
        # A person's comment with mentions goes only to the named identities, linked or not.
        outcomes = await deliver_mentions(
            project,
            ticket,
            text,
            wanted,
            event_id=f"{ticket['id']}:{ticket['comment_count']}",
            author_session_id=who.session_id,
            open_session=lambda mention: targets.open(request, project, mention),
            deliver=deliver,
            limiter=_mention_limiter,
        )
        _logger.info("Ticket %s mentions: %s", ticket["id"], outcomes)

    task = asyncio.create_task(run(), name=f"ticket-mentions-{ticket['id']}")
    _mention_tasks.add(task)
    task.add_done_callback(_mention_tasks.discard)


# How long an answer waits for its asker before Nudge is offered, and how often it may be.
NUDGE_AFTER_SECONDS = 600

_review_limiter = RouteLimiter()
# Reviewer rounds since the ticket last entered Review, for the escalation reminder.
_review_rounds: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
# Tickets whose next Reviewer round only re-approves a pure rebase, so it isn't counted.
_rebase_only_rounds: WorkspaceScopedSet[str] = WorkspaceScopedSet()


def _count_review_round(ticket_id: str) -> None:
    if ticket_id in _rebase_only_rounds:
        _rebase_only_rounds.discard(ticket_id)
        return
    _review_rounds[ticket_id] = _review_rounds.get(ticket_id, 0) + 1


def _stable_id(*parts: object) -> str:
    return hashlib.sha256(":".join(str(part) for part in parts).encode()).hexdigest()[:32]


async def _assignee_session(
    request: Request, targets: PersonaMentionTargets, project: Any, ticket: dict[str, Any]
) -> str | None:
    """The session of the role named by the ticket's ``assignee`` label, restored if lost."""
    wanted = assignee_name(ticket.get("labels"))
    if wanted is None:
        return None
    role = next(
        (
            persona
            for persona in await targets.personas(project)
            if persona.name.casefold() == wanted.casefold()
        ),
        None,
    )
    return None if role is None else await targets.open(request, project, role)


def _spawn_review_routing(
    request: Request,
    targets: PersonaMentionTargets,
    project: Any,
    reviewer: Mention,
    ticket: dict[str, Any],
    text: str | None,
    who: TicketActor,
    *,
    entered_review: bool,
    author_is_reviewer: bool,
) -> None:
    """Carry a ticket in Review between its worker and the Reviewer, in the background."""
    app = request.app
    notifications = getattr(app.state, "project_ticket_notifications", None)
    if notifications is None or who.session_id is None:
        return
    if not entered_review and not text:
        return

    async def deliver(session_id: str, stable_id: str, message: str) -> bool:
        # Review traffic comes from an agent's comment or stage move, so it is routine.
        return await notifications.deliver_to_session(
            app, project, session_id, stable_id=stable_id, text=message, routine=True
        )

    async def run() -> None:
        if not _review_limiter.allow(ticket["id"]):
            _logger.warning("Review routing paused for ticket %s: too many turns", ticket["id"])
            return
        event = f"{ticket['id']}:{ticket['comment_count']}:{ticket.get('updated_at')}"
        if entered_review:
            _review_rounds[ticket["id"]] = 0
            _rebase_only_rounds.discard(ticket["id"])
            session_id = await targets.open(request, project, reviewer)
            if session_id and session_id != who.session_id:
                message = reviewer_handoff_message(ticket, text, who.session_id)
                await deliver(session_id, _stable_id("review-handoff", event), message)
            return
        assert text is not None
        if author_is_reviewer:
            _count_review_round(ticket["id"])
            linked = await asyncio.to_thread(
                notifications.tickets.ticket_session_ids, project.id, ticket["id"]
            )
            skipped = {who.session_id, *await router_session_ids(request.app, project)}
            workers = [session_id for session_id in linked if session_id not in skipped]
            if not workers:
                # A role that filed its own ticket isn't linked to it, so the verdict goes to
                # the role the ticket is assigned to, as a person's comment does.
                assignee = await _assignee_session(request, targets, project, ticket)
                if assignee is not None and assignee not in skipped:
                    workers = [assignee]
            message = to_worker_message(ticket, text)
            for session_id in workers:
                await deliver(
                    session_id, _stable_id("review-to-worker", event, session_id), message
                )
            return
        session_id = await targets.open(request, project, reviewer)
        if session_id and session_id != who.session_id:
            rounds = _review_rounds.get(ticket["id"], 0)
            message = to_reviewer_message(ticket, text, who.session_id, rounds)
            await deliver(session_id, _stable_id("review-to-reviewer", event), message)

    async def guarded() -> None:
        try:
            await run()
        except Exception:
            _logger.warning("Could not route review traffic for %s", ticket["id"], exc_info=True)

    task = asyncio.create_task(guarded(), name=f"ticket-review-{ticket['id']}")
    _mention_tasks.add(task)
    task.add_done_callback(_mention_tasks.discard)


# A ticket update with only these fields is a comment, which a role's side chat may post.
_TICKET_COMMENT_FIELDS = frozenset({"comment", "audience"})


def create_ticket_numbers_router(
    store: ProjectTicketStore, *, auth_provider: AuthProvider | None = None
) -> APIRouter:
    """Short ticket links: find a ticket by its number in any project the caller can read."""
    router = APIRouter(prefix="/tickets")

    @router.get("/numbers/{ticket_ref}")
    async def find_any_ticket_by_number(request: Request, ticket_ref: str) -> dict[str, Any]:
        """Find a ticket by its number, written ``T-412``, ``#412`` or ``412``, for a link.

        Returns ``{"id", "project_id", "number"}``. A 404 covers a number no ticket has and
        one in a project the caller can't read, so a number reveals nothing about projects
        the caller can't see. Agents look numbers up on their own project's board instead.
        """
        if request_from_agent(request) or ORCHESTRATION_SOURCE_HEADER in request.headers:
            raise OmnigentError(
                "Agents look up ticket numbers on their own project's board",
                code=ErrorCode.FORBIDDEN,
            )
        user_id = require_user(request, auth_provider)
        number = parse_ticket_number(ticket_ref)
        if number is None:
            raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
        return await asyncio.to_thread(store.resolve_number, number, user_id=user_id)

    return router


def create_project_tickets_router(
    store: ProjectTicketStore,
    conversations: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    permissions: PermissionStore | None = None,
    agents: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    projects: ProjectStore | None = None,
) -> APIRouter:
    # A Slack thread's responder reads tickets but writes nothing, comments included.
    router = APIRouter(
        prefix="/projects/{project_id}/tickets",
        dependencies=[
            Depends(
                responder_write_guard(
                    conversations,
                    "Changing tickets",
                    projects=projects,
                    open_reads="thread_ticket",
                )
            )
        ],
    )

    def _require_private_source(
        request: Request, user_id: str | None, reads: SessionReader
    ) -> None:
        """The private-source check, its session and grant reads on one connection."""
        with shared_read_scope():
            require_named_source_private(request, user_id, reads, permissions)

    async def actor(
        request: Request,
        project_id: str,
        coordination: str | None = None,
        *,
        acting: bool | None = None,
    ) -> TicketActor:
        """The caller; *coordination* names a write a role's side chat may not make.

        A person's write (any method but GET, unless *acting* says otherwise) counts toward
        the app's daily active people.
        """
        user_id = require_user(request, auth_provider)
        raw_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        if raw_source is None:
            refuse_agent_without_source(request, "Ticket tools")
            if acting if acting is not None else request.method != "GET":
                note_ticket_acted(request.app, request, user_id, project_id)
            return TicketActor(user_id, client=resolve_sign_off_client(request.headers))
        if coordination is not None:
            await asyncio.to_thread(
                refuse_role_side_chat,
                request,
                action=coordination,
                user_id=user_id,
                conversations=conversations,
                projects=projects,
            )
        # The request's guards share one read of the calling session.
        reads = request_session_reads(request, conversations)
        await asyncio.to_thread(_require_private_source, request, user_id, reads)
        try:
            source_id = uuid_to_bytes(raw_source).hex()
            project = uuid_to_bytes(project_id).hex()
        except InvalidUuidError as exc:
            raise OmnigentError(
                "Invalid calling session or project", code=ErrorCode.FORBIDDEN
            ) from exc
        source = await asyncio.to_thread(reads.get_conversation, source_id)
        if source is None or source.project_id != project or source.archived:
            raise OmnigentError(
                "Ticket tools are scoped to their calling session's project",
                code=ErrorCode.FORBIDDEN,
            )
        return TicketActor(user_id, source.id, source.agent_id)

    async def check_owner_change(request: Request, who: TicketActor, owner_id: str | None) -> None:
        """Before an agent changes a ticket's owner, prove the request came from its session.

        A person may change it as any project member can. An agent's request must name its
        calling session and come from that session's own runner, with a runner token the
        server accepts, as other agent writes on a person's behalf must. Anything less is
        refused.
        """
        if owner_id is None or not request_from_agent(request):
            return
        source = await asyncio.to_thread(
            lambda: require_agent_origin(
                request,
                action="Agent changes to a ticket's owner",
                owner=who.user_id or RESERVED_USER_LOCAL,
                auth_provider=auth_provider,
                conversation_store=conversations,
                permission_store=permissions,
                required=True,
            )
        )
        if source is None or source != who.session_id:
            raise OmnigentError(
                "Agent changes to a ticket's owner require the calling session",
                code=ErrorCode.FORBIDDEN,
            )

    async def load_project(request: Request, project_id: str, who: TicketActor) -> Any:
        """The project as the caller sees it, with its owner and config."""
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        try:
            normalized = uuid_to_bytes(project_id).hex()
        except InvalidUuidError:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND) from None
        project = (
            await asyncio.to_thread(notifications.projects.get, normalized, user_id=who.user_id)
            if notifications is not None
            else None
        )
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        return project

    async def refuse_owner_label_change(
        request: Request,
        project_id: str,
        before_labels: list[dict[str, Any]] | None,
        after_labels: list[dict[str, Any]],
        who: TicketActor,
    ) -> None:
        """Sign-off labels are a person's own edit, and only the right person's.

        - ``owner-ok``: the owner only, never an agent.
        - ``risk-ok``: the owner or any product approver, the requester included.
        - ``product-ok``: a product approver only, never an agent.
        - ``approved`` and other repositories' ``approved-<repo>``: people other than the
          owner are refused (the Reviewer's session is checked separately).
        - ``kind``: the orchestrator, a reviewer persona, the owner or a product approver,
          so a worker or member can't relabel a feature as a fix.
        """
        keys = (
            *approval_keys(before_labels, after_labels),
            RISK_OK_LABEL,
            github_pr_intake.OWNER_OK_LABEL,
            product_approval.PRODUCT_OK_LABEL,
            product_approval.KIND_LABEL,
        )
        changed = [
            key
            for key in keys
            if label_value(after_labels, key) != label_value(before_labels, key)
        ]
        if not changed:
            return
        is_agent = who.session_id is not None or who.agent_id is not None
        sign_offs = [
            key
            for key in changed
            if key
            in (RISK_OK_LABEL, github_pr_intake.OWNER_OK_LABEL, product_approval.PRODUCT_OK_LABEL)
        ]
        if is_agent and sign_offs:
            ask = "ask them on the ticket with needs-human"
            if product_approval.PRODUCT_OK_LABEL in sign_offs:
                project = await load_project(request, project_id, who)
                ask = (
                    "ask them on the ticket with needs-human; only these people can add "
                    f"`{product_approval.PRODUCT_OK_LABEL}`: "
                    f"{', '.join(product_approval.approver_list(project))}"
                )
            raise OmnigentError(
                f"Only a person can set {', '.join(f'`{key}`' for key in sign_offs)}; {ask}",
                code=ErrorCode.FORBIDDEN,
            )
        project = await load_project(request, project_id, who)
        approvers = product_approval.product_approvers(project)
        if product_approval.KIND_LABEL in changed:
            if is_agent:
                from omnigent.server.project_router import router_session_id

                context = await review_context(request, project_id, who)
                router = await router_session_id(request.app, project, restore=False)
                allowed = who.session_id is not None and (
                    who.session_id == router
                    or (context is not None and context[3])
                    or await is_approving_session(request, project_id, who)
                )
            else:
                allowed = product_approval.lists_user(approvers, who.user_id)
            if not allowed:
                raise OmnigentError(
                    "Only the project's router (its Lead by default), a Reviewer persona or a "
                    "product approver can set `kind`",
                    code=ErrorCode.FORBIDDEN,
                )
            kind = product_approval.ticket_kind(after_labels)
            if kind is not None and kind not in product_approval.KINDS:
                raise OmnigentError(
                    f"`kind` must be one of {', '.join(product_approval.KINDS)}",
                    code=ErrorCode.INVALID_INPUT,
                )
        if is_agent:
            return
        if product_approval.PRODUCT_OK_LABEL in changed and not product_approval.lists_user(
            approvers, who.user_id
        ):
            raise OmnigentError(
                product_approval.approver_refusal(project), code=ErrorCode.FORBIDDEN
            )
        if RISK_OK_LABEL in changed and not product_approval.lists_user(
            product_approval.risk_ok_givers(project), who.user_id
        ):
            raise OmnigentError(
                product_approval.risk_ok_refusal(project), code=ErrorCode.FORBIDDEN
            )
        owner_only = [
            key
            for key in changed
            if is_approval_label(key) or key == github_pr_intake.OWNER_OK_LABEL
        ]
        if owner_only and project.user_id != who.user_id:
            raise OmnigentError(
                f"Only the project owner can set {', '.join(f'`{key}`' for key in owner_only)}",
                code=ErrorCode.FORBIDDEN,
            )

    async def check_approval_labels(
        request: Request,
        project_id: str,
        who: TicketActor,
        before_labels: list[dict[str, Any]] | None,
        after_labels: list[dict[str, Any]],
    ) -> tuple[PersonaMentionTargets, Any, Mention, bool] | None:
        """Refuse an approval that only a reviewer persona or the owner may give.

        Every approval counts: ``approved`` and another repository's ``approved-<repo>``.
        Creating a ticket goes through this too, with no labels before, so a ticket
        can't start out approved by anyone else.

        :returns: The review context when an approval changes, else ``None``.
        """
        context = None
        may_approve: bool | None = None
        for key in approval_keys(before_labels, after_labels):
            approved_after = label_value(after_labels, key)
            approved_before = label_value(before_labels, key)
            if approved_after is None or approved_after == approved_before:
                continue
            if context is None:
                context = await review_context(request, project_id, who)
            if may_approve is None:
                may_approve = await is_approving_session(request, project_id, who)
            check_approval_change(
                approved_before,
                approved_after,
                author_session_id=who.session_id,
                author_is_reviewer=may_approve,
            )
        return context

    async def is_approving_session(request: Request, project_id: str, who: TicketActor) -> bool:
        """Whether *who* is a session of a persona the project lets approve changes."""
        targets: PersonaMentionTargets | None = getattr(
            request.app.state, "persona_mention_targets", None
        )
        if targets is None or who.session_id is None:
            return False
        project, personas = await project_team(targets, project_id, who.user_id)
        approvers = approving_reviewer_ids(project.config, personas)
        if not approvers:
            return False
        reads = request_session_reads(request, conversations)
        conversation = await asyncio.to_thread(reads.get_conversation, who.session_id)
        return is_approver_session(conversation, approvers)

    async def review_context(
        request: Request, project_id: str, who: TicketActor
    ) -> tuple[PersonaMentionTargets, Any, Mention, bool] | None:
        """The project's Reviewer and whether *who* is its session, or None without one."""
        targets: PersonaMentionTargets | None = getattr(
            request.app.state, "persona_mention_targets", None
        )
        if targets is None:
            return None
        project, personas = await project_team(targets, project_id, who.user_id)
        reviewer = find_reviewer(personas)
        if reviewer is None:
            return None
        reads = request_session_reads(request, conversations)
        conversation = (
            await asyncio.to_thread(reads.get_conversation, who.session_id)
            if who.session_id is not None
            else None
        )
        return targets, project, reviewer, is_reviewer_session(conversation, reviewer)

    async def after_review_activity(
        request: Request,
        project_id: str,
        ticket: dict[str, Any],
        text: str | None,
        who: TicketActor,
        *,
        previous_stage_id: str | None,
        context: tuple[PersonaMentionTargets, Any, Mention, bool] | None,
    ) -> dict[str, Any]:
        """Clear a superseded approval and route Review traffic; returns the latest ticket.

        :param previous_stage_id: The ticket's stage before this write, so a move into the
            project's review stage hands it to the Reviewer.
        """
        if who.session_id is None:
            return ticket
        context = context or await review_context(request, project_id, who)
        if context is None:
            return ticket
        targets, project, reviewer, author_is_reviewer = context
        board = await asyncio.to_thread(store.stages, project_id, user_id=who.user_id)
        review_stage = board["review_stage_id"]
        in_review = review_stage is not None and ticket.get("stage_id") == review_stage
        entered_review = in_review and previous_stage_id != review_stage
        approved = label_value(ticket.get("labels"), APPROVED_LABEL)
        newer = (
            None
            if author_is_reviewer
            else superseding_sha(text, approved, other_repository_approvals(ticket.get("labels")))
        )
        # A listed reviewer persona citing another commit doesn't withdraw an approval either.
        if newer is not None and await is_approving_session(request, project_id, who):
            newer = None
        if newer is not None:
            assert approved is not None
            stage_ids = [stage["id"] for stage in board["stages"]]
            if not approval_can_be_superseded(
                ticket.get("stage_id"), stage_ids, review_stage
            ) or not await asyncio.to_thread(could_supersede, project.config, approved, newer):
                newer = None
        if newer is not None:
            assert approved is not None
            rebase_only = await asyncio.to_thread(is_pure_rebase, project.config, approved, newer)
            if rebase_only:
                _rebase_only_rounds.add(ticket["id"])
            kept = [
                TicketLabel(**label)
                for label in ticket.get("labels") or []
                if label.get("key") != APPROVED_LABEL
            ]
            with _storage_errors():
                ticket = await asyncio.to_thread(
                    store.update,
                    project_id,
                    ticket["id"],
                    UpdateTicket(
                        labels=kept,
                        comment=(
                            f"Approval cleared: commit `{newer}` supersedes the approved "
                            f"`{approved}`. "
                            + (
                                "It is the identical patch rebased, so the landing queue "
                                "carries the approval; re-review is optional and doesn't "
                                "count as a review round."
                                if rebase_only
                                else "The Reviewer re-reviews it. If it's a commit in another "
                                "repository, the Reviewer approves it as "
                                f"`{APPROVED_LABEL}-<repo>` and restores this approval."
                            )
                        ),
                    ),
                    who,
                )
        if in_review:
            _spawn_review_routing(
                request,
                targets,
                project,
                reviewer,
                ticket,
                text,
                who,
                entered_review=entered_review,
                author_is_reviewer=author_is_reviewer,
            )
        return ticket

    def wake(request: Request) -> None:
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        if notifications is not None:
            notifications.wake()

    async def check_session(who: TicketActor, project_id: str, session_id: str) -> str:
        try:
            session_id = uuid_to_bytes(session_id).hex()
        except InvalidUuidError as exc:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND) from exc
        await require_access(who.user_id, session_id, LEVEL_EDIT, permissions, conversations)
        target = await asyncio.to_thread(conversations.get_conversation, session_id)
        if target is None or target.project_id != uuid_to_bytes(project_id).hex():
            raise OmnigentError(
                "Ticket and session must belong to the same project",
                code=ErrorCode.INVALID_INPUT,
            )
        return session_id

    async def visible_sessions(who: TicketActor, session_ids: list[str]) -> list[str]:
        if permissions is None or not session_ids:
            return session_ids
        levels = await session_levels(who, session_ids)
        return [sid for sid in session_ids if sid in levels]

    def reads_session_levels(who: TicketActor, session_ids: list[str]) -> bool:
        """Whether :func:`read_session_levels` reads the database for these sessions."""
        return permissions is not None and bool(session_ids) and who.user_id is not None

    async def session_levels(who: TicketActor, session_ids: list[str]) -> dict[str, int]:
        """The viewer's level on each session they can see; unseen ones are absent."""
        if not reads_session_levels(who, session_ids):
            return read_session_levels(who, session_ids)
        return await asyncio.to_thread(read_session_levels, who, session_ids)

    def read_session_levels(who: TicketActor, session_ids: list[str]) -> dict[str, int]:
        """:func:`session_levels` for a worker thread."""
        if permissions is None or not session_ids:
            return dict.fromkeys(session_ids, LEVEL_OWNER)
        if who.user_id is None:
            return {}
        access = permissions.session_access(who.user_id, session_ids)
        # Members of a shared project see every session filed in it.
        via_project = access.project_levels
        levels: dict[str, int] = {}
        for sid in session_ids:
            granted = _permission_level_from_grants(
                who.user_id, access.grants.get(sid, []), access.is_admin
            )
            level = max(via_project.get(sid, 0), granted or 0)
            if sid in via_project or granted is not None:
                levels[sid] = level
        return levels

    def card_version(project_id: str) -> _CardVersion:
        # Role names come from the "roles" input, which a role or Lead change clears
        # without any ticket write.
        return (
            store.ticket_version(project_id),
            project_status_cache.generation(project_id, "roles"),
        )

    async def card_activity(
        project_id: str, ticket_ids: list[str], who: TicketActor
    ) -> _CardActivity:
        """
        Every linked session of these tickets, with its activity and agent, for any viewer.

        Kept until the project's next ticket write or role change, and for a few seconds at
        most. Callers have already checked *who*'s access to the project, and filter by
        session access.
        """
        version = card_version(project_id)
        key = (current_workspace_id(), uuid_to_bytes(project_id).hex(), tuple(sorted(ticket_ids)))
        kept = _kept_card_activity(key, version)
        if kept is not None:
            return kept
        # Another viewer's failed build, perhaps on its own access, means building our own.
        return await _card_activity_builds.run(
            (key, version),
            lambda: build_card_activity(project_id, ticket_ids, who, key, version),
        )

    async def build_card_activity(
        project_id: str,
        ticket_ids: list[str],
        who: TicketActor,
        key: tuple[Any, ...],
        version: _CardVersion,
    ) -> _CardActivity:
        project = uuid_to_bytes(project_id).hex()

        def read() -> _CardActivity:
            # The links, their sessions' activity and their agents over one connection.
            with shared_read_scope():
                links = store.activity_sessions(project_id, ticket_ids, user_id=who.user_id)
                session_ids = sorted({sid for link in links.values() for sid in link.session_ids})
                sessions = conversations.get_session_activity(session_ids)
                rows = conversations.get_session_agents(session_ids)
                known_agents = (
                    agents.get_many(list({row.agent_id for row in rows.values() if row.agent_id}))
                    if agents is not None
                    else {}
                )
                # The same for every member until a role or the Lead changes, which clears it.
                personas = (
                    project_status_cache.get_or_compute(
                        project, "roles", None, lambda: _persona_names(project)
                    )
                    if rows
                    else {}
                )
            # Outside the scope: resolving a harness may load an agent's bundle from storage.
            return _CardActivity(links, sessions, identities(rows, known_agents, personas))

        def identities(
            rows: dict[str, Any], known_agents: dict[str, Any], personas: dict[str, str]
        ) -> dict[str, tuple[str, str | None, str | None]]:
            return {
                session_id: (
                    row.sub_agent_name or known_agents[row.agent_id].name,
                    _card_harness(
                        row,
                        known_agents[row.agent_id],
                        agent_cache=agent_cache,
                        agents_by_id=known_agents,
                    ),
                    personas.get(session_id) or personas.get(row.identity_id or ""),
                )
                for session_id, row in rows.items()
                if row.project_id == project
                and row.agent_id is not None
                and row.agent_id in known_agents
            }

        def _persona_names(project: str) -> dict[str, str]:
            """Persona names keyed by identity id, plus the Lead's current and former sessions."""
            if projects is None:
                return {}
            team = projects.get_team(project, user_id=who.user_id)
            if team is None:
                return {}
            record, identities = team
            names = {identity.id: identity.name for identity in identities}
            for session_id in [*record.retired_main_session_ids, record.main_session_id]:
                if session_id:
                    names[session_id] = LEAD_NAME
            return names

        activity = await asyncio.to_thread(read)
        # A build that spans a ticket write or role change may predate it, so it isn't kept.
        if card_version(project_id) == version:
            _keep_card_activity(key, version, activity)
        return activity

    async def enrich(
        project_id: str,
        tickets: list[dict[str, Any]],
        who: TicketActor,
        *,
        board: BoardStall | None = None,
    ) -> None:
        """Add agents, running state and seen state; with *board*, the stall and working fields."""
        if not tickets:
            return
        shared = await card_activity(project_id, [ticket["id"] for ticket in tickets], who)
        links = shared.links
        linked_ids = sorted({sid for link in links.values() for sid in link.session_ids})
        # Seen state belongs to the person viewing the board, not to agents reading tickets.
        reads_unseen = who.session_id is None

        def read_viewer_state() -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
            # Each viewer sees only the linked sessions they may open, and their own unread
            # marks: both over one connection.
            with shared_read_scope():
                levels = read_session_levels(who, linked_ids)
                unseen = (
                    store.unseen_activity(
                        project_id, [ticket["id"] for ticket in tickets], user_id=who.user_id
                    )
                    if reads_unseen
                    else {}
                )
            return levels, unseen

        levels, unseen = (
            await asyncio.to_thread(read_viewer_state)
            if reads_unseen or reads_session_levels(who, linked_ids)
            else read_viewer_state()
        )
        sessions = {sid: shared.sessions[sid] for sid in levels if sid in shared.sessions}
        metadata = {sid: shared.identities[sid] for sid in levels if sid in shared.identities}
        # Approvals parked on a ticket's linked sessions, so the ticket and its card
        # show them; a person looking at the ticket never has to find the role's chat.
        # Only from sessions this person may answer in: a prompt carries the request's
        # details, and answering needs edit on the session.
        approvals = (
            _pending_approvals([sid for sid, level in levels.items() if level >= LEVEL_EDIT])
            if who.session_id is None
            else {}
        )
        prompts = {
            sid: [(event, _prompt_text(event)) for event in events]
            for sid, events in approvals.items()
        }
        # A worker on one ticket asks only about that ticket's work.
        single = (
            await asyncio.to_thread(
                store.session_tickets, sorted(prompts)[:TICKET_PAGE_MAX], user_id=who.user_id
            )
            if prompts
            else {}
        )
        only_ticket = {sid: link["ticket_id"] for sid, link in single.items()}
        for ticket in tickets:
            ticket.update(unseen.get(ticket["id"], {}))
            linked = links[ticket["id"]]
            ticket["has_running_agents"] = _has_running_agents(
                linked.session_ids, sessions, has_more=linked.has_more
            )
            ticket["pending_approvals"], ticket["paused_sessions"] = _ticket_prompts(
                ticket["id"], linked.session_ids, prompts, only_ticket
            )
            distinct = dict.fromkeys(
                metadata[sid] for sid in linked.session_ids if sid in metadata
            )
            ticket["agents"] = [
                {"agent_name": name, "harness": harness, "persona": persona}
                for name, harness, persona in distinct
            ]
            ticket["agents_has_more"] = linked.has_more
            if board is not None:
                workers = [
                    WorkerState(
                        status=_session_status_cache.get(sid, sessions[sid].live_status),
                        updated_at=int(sessions[sid].updated_at or 0),
                        name=(metadata[sid][2] or metadata[sid][0]) if sid in metadata else "",
                        running_since=_session_running_since.get(sid),
                    )
                    for sid in linked.session_ids
                    if sid not in board.router_session_ids
                    and sid in sessions
                    and not sessions[sid].archived
                ]
                known = not linked.has_more and all(
                    sid in board.router_session_ids
                    or (sid in sessions and sessions[sid].archived is not None)
                    for sid in linked.session_ids
                )
                wait = (
                    ticket_wait(ticket, board.project)
                    if in_working_stage(board.stages, ticket["stage_id"])
                    else None
                )
                ticket["wait"] = wait_clock(wait, ticket, workers) if wait else None
                ticket["stall"] = (
                    None
                    if ticket["wait"] is not None
                    else ticket_stall(
                        ticket,
                        card_stall_after(
                            board.stages,
                            ticket["stage_id"],
                            board.settings,
                            getattr(board.project, "config", None),
                        ),
                        workers,
                        workers_known=known,
                    )
                )
                ticket["working"] = ticket_working(workers)

    def add_ticket_times(project_id: str, page: dict[str, Any], user_id: str | None) -> None:
        """Set each row's ``completed_at`` and ``landed_at`` from one history read."""
        rows = page["data"]
        if not rows:
            return
        histories = store.stage_histories(
            project_id, user_id=user_id, ticket_ids=[row["id"] for row in rows]
        )
        team = projects.get_team(project_id, user_id=user_id) if projects is not None else None
        record = team[0] if team else None
        times = ticket_times(histories, page["stages"], (record.config if record else None) or {})
        for row in rows:
            row.update(times.get(row["id"], {"completed_at": None, "landed_at": None}))

    async def board_stall(
        request: Request, page: dict[str, Any], team: tuple[Any, list[Any]] | None
    ) -> BoardStall | None:
        """The project's stall settings and router sessions, for a page of board cards.

        *team* is the page's project and roles, read with the page.
        """
        if team is None:
            return None
        project, identities = team
        return BoardStall(
            stages=page.get("stages") or [],
            settings=reliability_settings(project.config),
            router_session_ids=frozenset(
                await router_session_ids(request.app, project, identities)
            ),
            project=project,
        )

    @router.get("")
    async def list_tickets(
        request: Request,
        project_id: str,
        stage_id: TicketStageId | None = None,
        after: str | None = None,
        limit: int = Query(50, ge=1, le=100),
        include_guidance: bool = False,
        mine: bool = Query(
            False,
            description=(
                "Only tickets the caller owns: ones handed to them, and ones they requested "
                "that weren't handed to someone else."
            ),
        ),
        completed_since: int | None = Query(
            None,
            ge=0,
            description=(
                "Only tickets now in a completed stage that last entered it at or after this "
                "Unix time, e.g. what finished in the last 24 hours."
            ),
        ),
        include_times: bool = Query(
            False,
            description="Add each row's completed_at and landed_at; implied by completed_since.",
        ),
        updated_since: int | None = Query(
            None,
            ge=0,
            description=(
                "Only tickets that changed (a comment, label, stage move or edit) at or after "
                "this Unix time, in every stage, completed ones included."
            ),
        ),
    ) -> dict[str, Any]:
        """List a page of tickets.

        Each ticket's ``latest_comment`` is its newest comment by a person or for the
        human (``text``, ``user_id``, ``session_id``, ``by_person``, ``position``,
        ``created_at``), or null. Unlike ``latest_update``, stage moves and label edits
        don't replace it. With ``include_times`` (or ``completed_since``), ``completed_at``
        and ``landed_at`` come from one stage-history read for the page: its latest move
        into a completed stage, and into the landed stage or later, while it's still there;
        else null. Board lanes don't ask, so they skip that read.
        """
        who = await actor(request, project_id)
        finished = (
            None
            if completed_since is None
            else await asyncio.to_thread(
                store.completed_since, project_id, completed_since, user_id=who.user_id
            )
        )
        # Agents read the list as data and never draw cards, so they skip the stall lookup.
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        teams = notifications.projects if notifications is not None else None
        draws_cards = who.session_id is None

        def read_page() -> tuple[dict[str, Any], tuple[Any, list[Any]] | None]:
            # The page and the board's team over one connection. The page reads first:
            # its kept copy is checked against a version read before its transaction starts.
            with shared_read_scope():
                page = store.list(
                    project_id,
                    user_id=who.user_id,
                    stage_id=stage_id,
                    after=after,
                    limit=limit,
                    owned_by=who.user_id if mine else None,
                    ticket_ids=finished,
                    updated_since=updated_since,
                )
                team = (
                    teams.get_team(page["data"][0]["project_id"], user_id=who.user_id)
                    if draws_cards and teams is not None and page["data"]
                    else None
                )
            return page, team

        page, team = await asyncio.to_thread(read_page)
        if include_times or completed_since is not None:
            await asyncio.to_thread(add_ticket_times, project_id, page, who.user_id)
        # Project sessions already carry this guidance in their instructions.
        if include_guidance and who.session_id is not None:
            page["agent_guidance"] = PROJECT_TICKET_WORK_INSTRUCTION
        board = await board_stall(request, page, team) if draws_cards else None
        await enrich(project_id, page["data"], who, board=board)
        return page

    async def text_mentions(
        targets: PersonaMentionTargets, project_id: str, who: TicketActor, text: str
    ) -> tuple[Any, list[Mention], list[dict[str, str]]]:
        """The personas *text* @mentions and the people it cc's, with the project."""
        project = await targets.project(project_id, who.user_id)
        personas = await targets.personas(project)
        # Only people cc people; agents ask a person with needs-human instead.
        people = (
            await targets.people(project)
            if targets.people is not None and who.session_id is None and who.agent_id is None
            else []
        )
        candidates = [
            *personas,
            *person_aliases([p for p in people if p != who.user_id], personas),
        ]
        # A name quoted in code is described, not addressed: it wakes and cc's nobody.
        mentions, cc = split_mentions(find_mentions(outside_code(text), candidates))
        return project, mentions, cc

    @router.post("", status_code=201)
    async def create_ticket(
        request: Request, project_id: str, body: CreateTicket
    ) -> dict[str, Any]:
        who = await actor(request, project_id, "Creating tickets")
        await check_owner_change(request, who, body.owner_id)
        labels = [label.model_dump() for label in body.labels]
        await refuse_owner_label_change(request, project_id, [], labels, who)
        await check_approval_labels(request, project_id, who, [], labels)
        targets: PersonaMentionTargets | None = getattr(
            request.app.state, "persona_mention_targets", None
        )
        project = None
        mentions: list[Mention] = []
        cc: list[dict[str, str]] = []
        if targets is not None and "@" in body.description:
            project, mentions, cc = await text_mentions(targets, project_id, who, body.description)
        requester = await asyncio.to_thread(
            requester_for_create, request, project_id, body.requested_by, who.user_id
        )
        with _storage_errors():
            ticket = await asyncio.to_thread(
                store.create,
                project_id,
                body,
                who,
                requested_by=requester,
                mentions=[{"id": entry.id, "name": entry.name} for entry in mentions],
                cc=cc,
            )
        await record_usage_event(
            request.app,
            "ticket.filed",
            project_id=project_id,
            user_id=None if who.session_id else (who.user_id or RESERVED_USER_LOCAL),
            session_id=who.session_id,
            surface="agent" if who.session_id else resolve_client_surface(request.headers),
            subject_id=ticket["id"],
        )
        wake(request)
        if targets is not None and project is not None and mentions:
            _spawn_mention_delivery(
                request, targets, project, ticket, body.description, mentions, who
            )
        return ticket

    def requester_for_create(
        request: Request, project_id: str, named: str | None, caller: str | None
    ) -> str | None:
        """Who a new ticket credits as its requester; ``None`` credits the caller.

        The owner's agent filing work for someone else, such as a split of their
        ticket, may name a member, so that member's approval gates apply. Only the
        owner's agents may: a member naming the owner would skip the owner-only
        exemption from product approval. A person can only file as themselves.
        """
        if named is None or named == caller:
            return None
        if ORCHESTRATION_SOURCE_HEADER not in request.headers:
            raise OmnigentError(
                "Only an agent filing someone else's work can name its requester",
                code=ErrorCode.FORBIDDEN,
            )
        if projects is None:
            raise OmnigentError("Requesters can't be named here", code=ErrorCode.INVALID_INPUT)
        project = projects.get(project_id, user_id=caller)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        members = {
            project.user_id,
            *(share.user_id for share in projects.list_shares(project.id, user_id=caller)),
        }
        if caller != project.user_id:
            raise OmnigentError(
                "Only the project owner's agents can file a ticket for someone else",
                code=ErrorCode.FORBIDDEN,
            )
        if named not in members:
            raise OmnigentError(
                f"{named!r} isn't a member of the project, so it can't be the requester",
                code=ErrorCode.INVALID_INPUT,
            )
        return named

    @router.post("/intake", status_code=201)
    async def file_intake_ticket(
        request: Request, project_id: str, body: FileIntakeTicket
    ) -> dict[str, Any]:
        """File a ticket on this board from an agent session in another project.

        For a project shared with the person whose session calls: owner or member.
        The ticket starts in the first stage with no labels, ``requested_by`` is
        ``project:<source project id>`` so this project's own gates apply, and the
        response returns only the new ticket's ID, title and stage. Each source project
        may file :data:`INTAKE_TICKETS_PER_HOUR` per hour on one board.
        """
        user_id = require_user(request, auth_provider)
        raw_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        if raw_source is None:
            raise OmnigentError(
                "Intake tickets come from an agent session in another project; "
                "people file tickets on the board",
                code=ErrorCode.FORBIDDEN,
            )
        await asyncio.to_thread(
            refuse_role_side_chat,
            request,
            action="Filing tickets in another project",
            user_id=user_id,
            conversations=conversations,
            projects=projects,
        )
        await asyncio.to_thread(
            require_named_source_private, request, user_id, conversations, permissions
        )
        try:
            source_id = uuid_to_bytes(raw_source).hex()
            target_id = uuid_to_bytes(project_id).hex()
        except InvalidUuidError:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND) from None
        source = await asyncio.to_thread(conversations.get_conversation, source_id)
        if source is None or source.archived or not source.project_id:
            raise OmnigentError(
                "File this session into a project before filing tickets elsewhere",
                code=ErrorCode.FORBIDDEN,
            )
        if source.project_id == target_id:
            raise OmnigentError(
                "This is your own project's board; use sys_ticket_create",
                code=ErrorCode.INVALID_INPUT,
            )
        source_project = (
            await asyncio.to_thread(projects.get, source.project_id, user_id=user_id)
            if projects is not None
            else None
        )
        if source_project is None:
            raise OmnigentError(
                "The calling session's project is not available", code=ErrorCode.FORBIDDEN
            )
        requested_by = INTAKE_REQUESTER_PREFIX + source_project.id
        since = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
        with _storage_errors():
            recent = await asyncio.to_thread(
                store.count_requested_since, target_id, requested_by, since, user_id=user_id
            )
        if recent >= INTAKE_TICKETS_PER_HOUR:
            raise OmnigentError(
                f"{source_project.name} already filed {recent} tickets on this board in the "
                f"last hour (limit {INTAKE_TICKETS_PER_HOUR}); try again later",
                code=ErrorCode.QUEUE_FULL,
            )
        create = CreateTicket(
            title=body.title,
            description=intake_description(source_project.name, user_id, body.description),
        )
        # A person-shaped actor: the sender's session gets no reply channel into this board.
        with _storage_errors():
            ticket = await asyncio.to_thread(
                store.create,
                target_id,
                create,
                TicketActor(user_id),
                requested_by=requested_by,
                source={
                    "project_id": source_project.id,
                    "project_name": source_project.name,
                    "session_id": source.id,
                },
            )
        wake(request)
        return {
            "object": "project.intake_ticket",
            "id": ticket["id"],
            "project_id": target_id,
            "title": ticket["title"],
            "stage_id": ticket["stage_id"],
        }

    @router.post("/import-pr", status_code=201)
    async def import_pull_request(
        request: Request, project_id: str, body: ImportPullRequest
    ) -> dict[str, Any]:
        """File an outside GitHub PR as a ticket, read-only; re-importing returns the same ticket.

        The ticket's requester is ``github:<login>``, which puts it in the outside-author
        landing tier. A recorded ``record`` replaces the GitHub read for dry runs.
        """
        who = await actor(request, project_id, "Importing pull requests")
        owner, repo, number = github_pr_intake.parse_pr_url(body.url)
        pr_key = f"{owner}/{repo}#{number}"
        after: str | None = None
        for _ in range(50):
            page = await asyncio.to_thread(
                store.list, project_id, user_id=who.user_id, after=after, limit=100
            )
            for row in page.get("data", []):
                if any(
                    label.get("key") == github_pr_intake.PR_LABEL and label.get("value") == pr_key
                    for label in row.get("labels") or []
                ):
                    return {**row, "imported": False}
            if not page.get("has_more"):
                break
            after = page.get("last_id")
        record = body.record or await asyncio.to_thread(
            github_pr_intake.fetch_pr, owner, repo, number
        )
        fields = github_pr_intake.ticket_from_pr(body.url, record)
        create = CreateTicket(
            title=fields["title"],
            description=fields["description"],
            labels=[TicketLabel(**label) for label in fields["labels"]],
        )
        with _storage_errors():
            ticket = await asyncio.to_thread(
                store.create, project_id, create, who, requested_by=fields["requested_by"]
            )
            await asyncio.to_thread(
                store.comment,
                project_id,
                ticket["id"],
                CommentOnTicket(
                    text=f"Imported {pr_key} by `{fields['requested_by']}` (outside-author tier).",
                    outputs=[{"type": "pull_request", "url": fields["url"]}],
                    audience="agents",
                ),
                who,
            )
        wake(request)
        return {**ticket, "imported": True}

    @router.get("/label-keys", response_model=TicketLabelKeys)
    async def ticket_label_keys(
        request: Request,
        project_id: str,
        limit: int = Query(LABEL_KEYS_MAX, ge=1, le=LABEL_KEYS_MAX),
    ) -> dict[str, Any]:
        """The label keys the project's tickets use, by key, each with its value count."""
        who = await actor(request, project_id)
        with _storage_errors():
            keys, has_more = await asyncio.to_thread(
                store.label_keys, project_id, user_id=who.user_id, limit=limit
            )
        return {
            "data": [{"key": key, "value_count": count} for key, count in keys],
            "has_more": has_more,
        }

    @router.get("/stages")
    async def ticket_stages(
        request: Request, project_id: str, include_usage: bool = False
    ) -> dict[str, Any]:
        who = await actor(request, project_id)
        return await asyncio.to_thread(
            store.stages, project_id, user_id=who.user_id, include_usage=include_usage
        )

    @router.put("/stages")
    async def update_ticket_stages(
        request: Request, project_id: str, body: UpdateTicketStages
    ) -> dict[str, Any]:
        who = await actor(request, project_id, "Changing the board's stages")
        with _storage_errors():
            configuration = await asyncio.to_thread(store.update_stages, project_id, body, who)
        wake(request)
        return configuration

    def require_project_agent(who: TicketActor) -> None:
        if who.session_id is None:
            raise OmnigentError(
                "Only an agent session in this project records line counts",
                code=ErrorCode.FORBIDDEN,
            )

    def landed_shas(project: Any, user_id: str | None) -> list[str]:
        """Landed SHAs of tickets now at or past the landed stage, not in a cancelled one."""
        stages = store.stages(project.id, user_id=user_id)["stages"]
        landed = landed_stage_ids(project.config or {}, stages)
        if not landed:
            return []
        found = []
        for stage_id, values in store.label_values(
            project.id, LANDED_COMMIT_LABELS, user_id=user_id
        ).values():
            commit = landed_commit(values)
            if commit and stage_id in landed:
                found.append(commit)
        return sorted(set(found))

    @router.get("/line-stats/missing", response_model=MissingLineStats)
    async def missing_line_stats(
        request: Request,
        project_id: str,
        limit: int = Query(LINE_STATS_BATCH_MAX, ge=1, le=LINE_STATS_BATCH_MAX),
        after: str | None = Query(
            None,
            pattern=r"^[0-9a-f]{40}$",
            description="Only commits sorting after this SHA, to page past ones the "
            "caller's git doesn't have.",
        ),
    ) -> dict[str, Any]:
        """Landed commits whose line counts aren't recorded yet, in SHA order, at most *limit*.

        For the agent tool that computes them with git on its host.
        """
        who = await actor(request, project_id)
        require_project_agent(who)
        project = await load_project(request, project_id, who)

        def missing() -> dict[str, Any]:
            shas = [
                sha for sha in landed_shas(project, who.user_id) if after is None or sha > after
            ]
            known = store.commit_line_stats(project.id, shas, user_id=who.user_id)
            todo = [sha for sha in shas if sha not in known]
            return {"shas": todo[:limit], "remaining": max(0, len(todo) - limit)}

        return await asyncio.to_thread(missing)

    @router.post("/line-stats", response_model=RecordedLineStats)
    async def record_line_stats(
        request: Request, project_id: str, body: RecordLineStats
    ) -> dict[str, Any]:
        """Record git line counts for this project's landed commits; known ones are kept.

        Only an agent session in this project may call it, for SHAs on this project's
        tickets.
        """
        who = await actor(request, project_id)
        require_project_agent(who)
        project = await load_project(request, project_id, who)

        def record() -> dict[str, Any]:
            allowed = store.ticket_commit_shas(project.id, user_id=who.user_id)
            unknown = sorted({row.sha for row in body.stats} - allowed)
            if unknown:
                raise OmnigentError(
                    f"Not a commit on this project's tickets: {', '.join(unknown[:5])}",
                    code=ErrorCode.INVALID_INPUT,
                )
            recorded = store.record_commit_line_stats(
                project.id,
                [row.model_dump() for row in body.stats],
                user_id=who.user_id,
                allowed_shas=allowed,
            )
            if recorded:
                project_status_cache.invalidate(project.id, ("tickets",))
            return {"recorded": recorded}

        return await asyncio.to_thread(record)

    @router.get("/search")
    async def search_tickets(
        request: Request,
        project_id: str,
        q: str = Query(..., min_length=1, max_length=200, description="Words to find."),
        after: str | None = None,
        limit: int = Query(20, ge=1, le=100),
    ) -> dict[str, Any]:
        """Find the project's tickets holding every word of *q*, most recently updated first.

        Matches titles, descriptions, label keys and values, ticket ID prefixes, and each
        ticket's newest comments, case-insensitively. A page reads a bounded number of
        tickets, so it can hold fewer than *limit* matches, or none, with ``has_more``
        still true: pass ``last_id`` as *after* to keep searching older tickets.
        """
        who = await actor(request, project_id)
        return await asyncio.to_thread(
            store.search, project_id, q, user_id=who.user_id, after=after, limit=limit
        )

    @router.get("/numbers/{ticket_ref}")
    async def find_ticket_by_number(
        request: Request, project_id: str, ticket_ref: str
    ) -> dict[str, Any]:
        """Find this board's ticket by its number, written ``T-412``, ``#412`` or ``412``.

        Returns ``{"id", "project_id", "number"}``, or 404 when no ticket on this board has it.
        """
        who = await actor(request, project_id)
        number = parse_ticket_number(ticket_ref)
        if number is None:
            raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
        return await asyncio.to_thread(
            store.resolve_number, number, user_id=who.user_id, project_id=project_id
        )

    @router.get("/summary")
    async def ticket_summary(
        request: Request,
        project_id: str,
        created_after: int | None = Query(None, ge=0),
        responses: bool = Query(True, description="False omits the human-request counts."),
    ) -> dict[str, Any]:
        who = await actor(request, project_id)
        return await asyncio.to_thread(
            store.summary,
            project_id,
            user_id=who.user_id,
            created_after=created_after,
            include_responses=responses,
        )

    @router.get("/cost")
    async def project_cost(
        request: Request, project_id: str, days: int = Query(7, ge=1, le=366)
    ) -> dict[str, Any]:
        """Spend by the project's sessions and sub-agents over the trailing *days* UTC days."""
        who = await actor(request, project_id)
        # Reading the stages checks the caller can see this project.
        await asyncio.to_thread(store.stages, project_id, user_id=who.user_id)
        since = trailing_window_start(days)
        today = trailing_window_start(1)
        # The status summary's spend definition, so sub-agents count for their root's project.
        cents = await asyncio.to_thread(
            project_total_cents, conversations, project_id, since, today
        )
        return {"cost_usd": cents / 100, "days": days, "since_day_utc": since}

    @router.get("/push-prefix")
    async def push_prefix(request: Request, project_id: str) -> dict[str, Any]:
        """The longest pushable prefix of the landing branch's unpushed commits, by ticket."""
        who = await actor(request, project_id)
        project = await load_project(request, project_id, who)
        with _storage_errors():
            return await project_release.project_push_prefix(project, store, who.user_id)

    @router.get("/deploy-status")
    async def deploy_status(request: Request, project_id: str) -> dict[str, Any]:
        """The commit this server runs, tickets landed but not running yet, and drift."""
        who = await actor(request, project_id)
        project = await load_project(request, project_id, who)
        with _storage_errors():
            return await project_deploy_status.project_deploy_status(project, store, who.user_id)

    @router.get("/sign-offs")
    async def sign_offs(
        request: Request,
        project_id: str,
        days: int = Query(30, ge=1, le=366),
        client: Literal["board", "cli", "unknown", "not_recorded"] | None = Query(
            None, description="Only sign-offs from this app; `unknown` lists the ones to check."
        ),
        limit: int = Query(100, ge=1, le=100),
    ) -> dict[str, Any]:
        """People's sign-offs over the trailing *days*, with the app each came from.

        A read-only audit: a sign-off from an unknown app may have been sent with a
        person's sign-in by something other than the board or the command-line tool.
        Apps name themselves, so this is a hint, not proof.
        """
        from omnigent.db.utils import now_epoch

        who = await actor(request, project_id)
        since = now_epoch() - days * 86400
        with _storage_errors():
            return await asyncio.to_thread(
                store.sign_offs,
                project_id,
                user_id=who.user_id,
                since=since,
                client=client,
                limit=limit,
            )

    async def answer_receipt(
        project_id: str, ticket_id: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """The viewer's latest answer here and its receipt, with the asking session's status."""
        receipt = await asyncio.to_thread(store.my_answer, project_id, ticket_id, user_id=user_id)
        asker = receipt.get("asker_session_id") if receipt else None
        if receipt is not None and asker is not None:
            conversation = await asyncio.to_thread(conversations.get_conversation, asker)
            # The relay-observed turn status; None when the session never reported one.
            receipt["asker_status"] = conversation.live_status if conversation else None
        return receipt

    @router.post("/{ticket_id}/nudge")
    async def nudge(request: Request, project_id: str, ticket_id: str) -> dict[str, Any]:
        """Re-deliver the viewer's unanswered answer to the session that asked.

        Allowed once ``NUDGE_AFTER_SECONDS`` have passed since the answer with no reply,
        and at most once per that window. Returns ``{"delivered": bool, "reason"?: str}``.
        """
        from omnigent.db.utils import now_epoch

        who = await actor(request, project_id)
        if who.session_id is not None:
            raise OmnigentError("Only a person can nudge", code=ErrorCode.FORBIDDEN)
        receipt = await answer_receipt(project_id, ticket_id, who.user_id)
        if receipt is None or receipt["delivery"] == "replied":
            return {"delivered": False, "reason": "nothing to nudge"}
        if now_epoch() - receipt["answered_at"] < NUDGE_AFTER_SECONDS:
            return {"delivered": False, "reason": "too soon"}
        asker = receipt["asker_session_id"]
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        if asker is None or notifications is None:
            return {"delivered": False, "reason": "no session to nudge"}
        project = await load_project(request, project_id, who)
        ticket = await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        window = now_epoch() // NUDGE_AFTER_SECONDS
        delivered = await notifications.deliver_to_session(
            request.app,
            project,
            asker,
            stable_id=hashlib.sha256(
                f"nudge:{ticket_id}:{receipt['position']}:{window}".encode()
            ).hexdigest()[:32],
            text=(
                f"Nudge on ticket {ticket_id} ({ticket['title']}): a person answered your "
                f"question at activity position {receipt['position']} and is waiting for you "
                f"to pick it up. Their answer: {receipt['text']}"
            ),
        )
        return (
            {"delivered": bool(delivered)}
            if delivered
            else {
                "delivered": False,
                "reason": "the session couldn't take it",
            }
        )

    @router.get("/{ticket_id}")
    async def get_ticket(
        request: Request, project_id: str, ticket_id: str, include_guidance: bool = False
    ) -> dict[str, Any]:
        who = await actor(request, project_id)
        ticket = await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        if who.session_id is None:
            ticket["my_answer"] = await answer_receipt(project_id, ticket_id, who.user_id)
        if include_guidance and who.session_id is not None:
            ticket["agent_guidance"] = PROJECT_TICKET_WORK_INSTRUCTION
        # The only people whose `product-ok` counts, so agents ask them and nobody else.
        with contextlib.suppress(OmnigentError):
            project = await load_project(request, project_id, who)
            ticket["product_approvers"] = product_approval.approver_list(project)
            # One-click approvals: the sign-offs this person may give the open ask.
            if who.session_id is None:
                ticket["sign_offs"] = product_approval.sign_offs_for(project, ticket, who.user_id)
                # Every sign-off still owed and who gives it, shown beside a plain question.
                ticket["pending_sign_offs"] = product_approval.pending_sign_off_approvers(
                    project, ticket.get("labels"), ticket.get("requested_by")
                )
            # Whether the landed commit is in the code this server runs; absent if unknown.
            shipped = await asyncio.to_thread(running_commit.ship_status, project.config, ticket)
            if shipped is not None:
                ticket["ship_status"] = shipped
        await enrich(project_id, [ticket], who)
        return ticket

    @router.patch("/{ticket_id}")
    async def update_ticket(
        request: Request, project_id: str, ticket_id: str, body: UpdateTicket
    ) -> dict[str, Any]:
        changed = {
            name for name in body.model_fields_set if getattr(body, name) not in (None, False)
        }
        comment_only = changed <= _TICKET_COMMENT_FIELDS
        who = await actor(request, project_id, None if comment_only else "Editing tickets")
        await check_owner_change(request, who, body.owner_id)
        before = await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        context = None
        # The same permission checks for a full list or for adds/removes, on what they change.
        try:
            proposed = body.labels_after(before.get("labels"))
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        if proposed is not None:
            await refuse_owner_label_change(
                request,
                project_id,
                before.get("labels"),
                proposed,
                who,
            )
        if proposed is not None:
            context = await check_approval_labels(
                request, project_id, who, before.get("labels"), proposed
            )
        with _storage_errors():
            ticket = await asyncio.to_thread(store.update, project_id, ticket_id, body, who)
        ticket = await after_review_activity(
            request,
            project_id,
            ticket,
            body.comment,
            who,
            previous_stage_id=before.get("stage_id"),
            context=context,
        )
        # A needs-human ask reaches its responders as a ticket request in their Inbox
        # (GET /v1/inbox/ticket-requests), not through the asking session.
        if who.session_id is not None and body.stage_id is not None:
            current = await asyncio.to_thread(
                store.get, project_id, ticket_id, user_id=who.user_id
            )
            if current["needs_final_update"]:
                ticket["next_step"] = FINAL_UPDATE_REMINDER
        wake(request)
        return ticket

    @router.put("/{ticket_id}/owner")
    async def set_ticket_owner(
        request: Request, project_id: str, ticket_id: str, body: SetTicketOwner
    ) -> dict[str, Any]:
        """Hand the ticket to another person: the project's owner or a shared member.

        Any member who can edit tickets may. This is the board's control, for people;
        agents send ``owner_id`` on the ticket edit instead. The ticket's ``owner_id``
        defaults to its requester. Returns the ticket.
        """
        if ORCHESTRATION_SOURCE_HEADER in request.headers or (
            RUNNER_TUNNEL_TOKEN_HEADER in request.headers
        ):
            raise OmnigentError(
                "Only a person can change a ticket's owner", code=ErrorCode.FORBIDDEN
            )
        who = await actor(request, project_id)
        with _storage_errors():
            ticket = await asyncio.to_thread(
                store.set_owner, project_id, ticket_id, body.owner_id, who
            )
        wake(request)
        return ticket

    @router.put("/{ticket_id}/read-state")
    async def mark_seen(
        request: Request, project_id: str, ticket_id: str, body: MarkTicketSeen
    ) -> dict[str, Any]:
        # Opening a ticket marks it read; that's viewing, not acting.
        who = await actor(request, project_id, acting=False)
        return await asyncio.to_thread(
            store.mark_seen, project_id, ticket_id, body, user_id=who.user_id
        )

    @router.post("/{ticket_id}/land", include_in_schema=False)
    async def land(
        request: Request, project_id: str, ticket_id: str, body: LandTicketRequest
    ) -> dict[str, Any]:
        """Queue a Reviewer-approved commit for the landing queue; refusals are 409s."""
        who = await actor(request, project_id, "Landing")
        queue = getattr(request.app.state, "project_landing", None)
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        if queue is None or notifications is None:
            raise OmnigentError(
                "The landing queue is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        project = await asyncio.to_thread(
            notifications.projects.get, uuid_to_bytes(project_id).hex(), user_id=who.user_id
        )
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        with _storage_errors():
            return await queue.submit(project, ticket_id, body.sha, who, dry_run=body.dry_run)

    @router.post("/{ticket_id}/revert-draft", include_in_schema=False)
    async def revert_draft(
        request: Request, project_id: str, ticket_id: str, body: RevertDraftRequest
    ) -> dict[str, Any]:
        """Draft revert commits for a landed ticket on a new branch; never moves a branch."""
        who = await actor(request, project_id, "Drafting a revert")
        project = await load_project(request, project_id, who)
        found = await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        ticket = found.get("ticket", found)
        with _storage_errors():
            return await project_release.project_revert_draft(
                project, store, who.user_id, ticket["id"], body.shas
            )

    def summarizer(request: Request) -> TicketSummarizer:
        state = request.app.state
        existing = getattr(state, "ticket_summarizer", None)
        if existing is None:
            existing = build_ticket_summarizer()
            state.ticket_summarizer = existing
        return existing

    def refuse_agent_summary(request: Request) -> None:
        # Summaries spend the operator's model budget; agents read the ticket itself.
        if ORCHESTRATION_SOURCE_HEADER in request.headers or (
            RUNNER_TUNNEL_TOKEN_HEADER in request.headers
        ):
            raise OmnigentError(
                "Ticket summaries are for people; agents read the ticket directly",
                code=ErrorCode.FORBIDDEN,
            )

    def all_events(project_id: str, ticket_id: str, user_id: str | None) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        after = -1
        while True:
            page = store.events(
                project_id, ticket_id, user_id=user_id, after=after, limit=TICKET_PAGE_MAX
            )
            events.extend(page["data"])
            if not page.get("has_more") or not page["data"]:
                return events
            after = int(page["data"][-1]["position"])

    def role_names(project_id: str, user_id: str | None) -> dict[str, str]:
        """Session ID -> role name, so the summary says who did what."""
        if projects is None:
            return {}
        project = projects.get(project_id, user_id=user_id)
        if project is None:
            return {}
        names = {
            identity.active_session_id: identity.name
            for identity in projects.list_identities(project_id, user_id=user_id)
            if identity.active_session_id
        }
        for session_id in (project.main_session_id, *project.retired_main_session_ids):
            if session_id:
                names[session_id] = LEAD_NAME
        return names

    @router.get("/{ticket_id}/summary")
    async def get_ticket_summary(
        request: Request, project_id: str, ticket_id: str
    ) -> dict[str, Any]:
        """The last summary of the ticket's history, if one is cached; never calls a model.

        ``stale`` is true when activity followed it. ``available`` says whether
        this server can summarize at all.
        """
        refuse_agent_summary(request)
        who = await actor(request, project_id)
        ticket = await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        engine = summarizer(request)
        latest = engine.latest(ticket["id"])
        stale = False
        if latest is not None:
            newer = await asyncio.to_thread(
                store.events,
                project_id,
                ticket["id"],
                user_id=who.user_id,
                after=latest.through_position,
                limit=1,
            )
            stale = bool(newer["data"])
        return {
            "object": "project.ticket.summary",
            "available": engine.available,
            "summary": latest.as_dict(cached=True) if latest is not None else None,
            "stale": stale,
        }

    @router.post("/{ticket_id}/summary")
    async def summarize_ticket(
        request: Request, project_id: str, ticket_id: str
    ) -> dict[str, Any]:
        """Summarize the ticket's history for the caller, reusing the cached one when unchanged.

        Shown only to the person who asked; nothing is posted to the ticket.
        """
        refuse_agent_summary(request)
        who = await actor(request, project_id)
        ticket = await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        events = await asyncio.to_thread(all_events, project_id, ticket["id"], who.user_id)
        names = await asyncio.to_thread(role_names, project_id, who.user_id)
        summary, cached = await summarizer(request).summarize(
            ticket["id"], events, names, user_key=who.user_id or "local"
        )
        return {
            "object": "project.ticket.summary",
            "available": True,
            "summary": summary.as_dict(cached=cached),
            "stale": False,
        }

    @router.post("/{ticket_id}/comments", status_code=201)
    async def comment(
        request: Request, project_id: str, ticket_id: str, body: CommentOnTicket
    ) -> dict[str, Any]:
        who = await actor(request, project_id)
        targets: PersonaMentionTargets | None = getattr(
            request.app.state, "persona_mention_targets", None
        )
        project = mentions = None
        cc: list[dict[str, str]] = []
        if targets is not None and body.kind == "comment" and "@" in body.text:
            project, mentions, cc = await text_mentions(targets, project_id, who, body.text)
        with _storage_errors():
            ticket = await asyncio.to_thread(
                store.comment,
                project_id,
                ticket_id,
                body,
                who,
                mentions=[{"id": entry.id, "name": entry.name} for entry in mentions or []],
                cc=cc,
            )
        wake(request)
        if targets is not None and project is not None and mentions:
            _spawn_mention_delivery(request, targets, project, ticket, body.text, mentions, who)
        if body.kind == "comment":
            ticket = await after_review_activity(
                request,
                project_id,
                ticket,
                body.text,
                who,
                previous_stage_id=ticket.get("stage_id"),
                context=None,
            )
        return ticket

    @router.post("/{ticket_id}/outputs", status_code=201)
    async def add_outputs(
        request: Request, project_id: str, ticket_id: str, body: AddTicketOutputs
    ) -> dict[str, Any]:
        """Add attachments, such as a link a person pinned, without a comment."""
        who = await actor(request, project_id)
        with _storage_errors():
            ticket = await asyncio.to_thread(
                store.add_outputs, project_id, ticket_id, body.outputs, who
            )
        wake(request)
        return ticket

    @router.get("/{ticket_id}/events")
    async def events(
        request: Request,
        project_id: str,
        ticket_id: str,
        after: int = Query(-1, ge=-1),
        before: int | None = Query(
            None,
            ge=0,
            le=TICKET_EVENT_POSITION_MAX,
            description=(
                "Read backwards: the newest events before this position, oldest first, with "
                "has_more saying older ones remain. Pass the maximum to read the latest page."
            ),
        ),
        limit: int = Query(50, ge=1, le=100),
        kind: TicketEventKind | None = None,
    ) -> dict[str, Any]:
        who = await actor(request, project_id)
        return await asyncio.to_thread(
            store.events,
            project_id,
            ticket_id,
            user_id=who.user_id,
            after=after,
            before=before,
            limit=limit,
            kind=kind,
        )

    @router.get("/{ticket_id}/pull-requests")
    async def pull_requests(request: Request, project_id: str, ticket_id: str) -> dict[str, Any]:
        """Live GitHub state and CI of the ticket's pull request outputs, read-only.

        A PR GitHub won't show is left out, so the client keeps a plain link.
        """
        who = await actor(request, project_id)
        urls: list[str] = []
        after = -1
        while True:
            page = await asyncio.to_thread(
                store.events,
                project_id,
                ticket_id,
                user_id=who.user_id,
                after=after,
                limit=100,
                kind="output",
            )
            for event in page["data"]:
                payload = event.get("payload") or {}
                url = payload.get("url")
                if payload.get("type") == "pull_request" and isinstance(url, str):
                    if url not in urls:
                        urls.append(url)
            if not page.get("has_more") or len(urls) >= _PULL_REQUEST_STATUS_MAX:
                break
            after = page["last_position"]
        statuses = await asyncio.gather(
            *(
                asyncio.to_thread(github_pr_status.pull_request_status, url)
                for url in urls[:_PULL_REQUEST_STATUS_MAX]
            )
        )
        return {"data": [status for status in statuses if status is not None]}

    @router.get("/{ticket_id}/sessions")
    async def sessions(
        request: Request,
        project_id: str,
        ticket_id: str,
        after: str | None = None,
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        who = await actor(request, project_id)
        return await asyncio.to_thread(
            store.sessions, project_id, ticket_id, user_id=who.user_id, after=after, limit=limit
        )

    @router.get("/{ticket_id}/cost")
    async def ticket_cost(request: Request, project_id: str, ticket_id: str) -> dict[str, Any]:
        """The ticket's all-time agent spend: each turn's cost, sub-agents included, credited
        to the ticket it worked on (as telemetry's spend by ticket), not whole sessions.

        ``sessions`` lists the visible sessions credited or linked, each with its share;
        ``cost_usd`` also counts credited sessions the caller can't see. A linked session
        with no priced turn reports ``cost_usd: None`` and counts in ``unpriced_sessions``.
        """
        who = await actor(request, project_id)
        ticket = await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        linked: list[str] = []
        after: str | None = None
        while True:
            page = await asyncio.to_thread(
                store.sessions,
                project_id,
                ticket_id,
                user_id=who.user_id,
                after=after,
                limit=100,
            )
            linked.extend(row["session_id"] for row in page["data"])
            if not page["has_more"]:
                break
            after = page["last_id"]
        from omnigent.db.utils import now_epoch
        from omnigent.server.project_status_spend import micros_to_cents

        by_root = await asyncio.to_thread(
            attributed_ticket_spend,
            project_id,
            ticket_id,
            int(ticket["created_at"]),
            linked,
            user_id=who.user_id,
            tickets=store,
            conversations=conversations,
            usage=usage_event_store(request.app),
            today_utc=day_of(now_epoch()),
        )
        listed = list(dict.fromkeys([*sorted(by_root, key=lambda s: -by_root[s]), *linked]))
        visible = set(await visible_sessions(who, listed))
        linked_cost = await asyncio.to_thread(
            linked_sessions_cost, [s for s in linked if s in visible], conversations
        )
        unpriced = {
            row["session_id"] for row in linked_cost["sessions"] if row["cost_usd"] is None
        }
        return {
            "cost_usd": micros_to_cents(sum(by_root.values())) / 100,
            "session_count": len(listed),
            "unpriced_sessions": len(unpriced),
            "sessions": [
                {
                    "session_id": session_id,
                    "cost_usd": None
                    if session_id in unpriced and session_id not in by_root
                    else micros_to_cents(by_root.get(session_id, 0)) / 100,
                    "nested": False,
                }
                for session_id in listed
                if session_id in visible
            ],
        }

    @router.post("/{ticket_id}/sessions")
    async def link_session(
        request: Request, project_id: str, ticket_id: str, body: LinkTicketSession
    ) -> dict[str, Any]:
        who = await actor(request, project_id, "Linking sessions to tickets")
        await asyncio.to_thread(store.get, project_id, ticket_id, user_id=who.user_id)
        session_id = await check_session(who, project_id, body.session_id)
        with _storage_errors():
            result = await asyncio.to_thread(
                store.link_session,
                project_id,
                ticket_id,
                session_id,
                body.action,
                who,
                involvement=body.involvement,
            )
        wake(request)
        return result

    @router.get("/{ticket_id}/related")
    async def related_tickets(
        request: Request,
        project_id: str,
        ticket_id: str,
        after: str | None = None,
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        who = await actor(request, project_id)
        return await asyncio.to_thread(
            store.related, project_id, ticket_id, user_id=who.user_id, after=after, limit=limit
        )

    @router.post("/{ticket_id}/related")
    async def link_related_ticket(
        request: Request,
        project_id: str,
        ticket_id: str,
        body: LinkRelatedTicket,
    ) -> dict[str, Any]:
        who = await actor(request, project_id, "Linking tickets")
        with _storage_errors():
            result = await asyncio.to_thread(
                store.link_ticket, project_id, ticket_id, body.related_ticket_id, body.action, who
            )
        wake(request)
        return result

    return router
