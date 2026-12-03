"""Keep a long-lived project orchestrator's context small: compact it, or roll it over.

A long-lived orchestrator's context fills up and slows it down. By default the
automatic check compacts the orchestrator in place: once it is idle, the server
asks its harness to summarize the conversation with focus text naming what must
survive, and then posts a short checkpoint of the server's record of open work
(board, live workers, human asks, recent worker handoffs) into the same session.
Monitors, timers and background jobs keep running because the session does.

A rollover is the fallback where the harness can't compact, and the explicit
action behind the Roll over button and tool. It waits until the orchestrator is
idle, builds a handoff (every unfinished ticket, live workers and helpers, human
asks, recent worker handoffs, owner messages and the orchestrator's last
replies), archives the old session as read-only history, and starts a new main
session through the ordinary create pipeline. The project pointer moves by
compare-and-set only after the new row exists, and the store remembers every
replaced main session so messages addressed to it reach the current orchestrator.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import logging
import os
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from starlette.datastructures import Headers
from starlette.requests import Request

from omnigent.db.workspace_cache import WorkspaceScopedCache, WorkspaceScopedSet
from omnigent.entities.project_ticket import end_stage_ids
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.stores.conversation_store import LEAD_PREDECESSOR_LABEL_KEY, LEAD_SUCCESSOR_LABEL_KEY
from omnigent.util.uuid import normalize_uuid

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.stores import ConversationStore

_logger = logging.getLogger(__name__)

ROLLOVER_EVENT_TYPE = "rollover_orchestrator"
ORCHESTRATOR_ALIAS = "orchestrator"
# Names that address the project's router, the Lead unless the owner chose another.
ROUTER_ALIASES = frozenset({ORCHESTRATOR_ALIAS, "lead"})
SUCCESSOR_LABEL_KEY = LEAD_SUCCESSOR_LABEL_KEY
PREDECESSOR_LABEL_KEY = LEAD_PREDECESSOR_LABEL_KEY
ROLLOVER_CONFIG_KEY = "orchestrator_rollover"

_IDLE_POLL_S = 2.0
_IDLE_POLLS = 2
_WAIT_S = 6 * 60 * 60
_SWITCH_WAIT_S = 120.0
_AUTO_CHECK_S = 60.0
_DEFAULT_AUTO_ITEMS = int(os.environ.get("OMNIGENT_ORCHESTRATOR_ROLLOVER_ITEMS", "1500"))
_DEFAULT_AUTO_CONTEXT_RATIO = float(
    os.environ.get("OMNIGENT_ORCHESTRATOR_ROLLOVER_CONTEXT_RATIO", "0.5")
)
_DEFAULT_AUTO_MODE = "compact"
AUTO_MODES = ("compact", "rollover")
DEFAULT_COMPACT_INSTRUCTIONS = (
    "Keep every open ticket with its stage and next step; every pending human ask or "
    "decision and who it waits on; every promise made to a worker or person; every "
    "branch or SHA waiting for review, verification, landing or pushing; and every "
    "active monitor, timer or background job with what to do when it fires."
)
# How long a requested compaction may take to leave its boundary item.
_COMPACT_BOUNDARY_WAIT_S = 10 * 60
_COMPACT_POLL_S = 5.0
# A compaction's context reading only refreshes on the next turn, so the trigger
# rests this long after one. Still over the threshold within the hour after, the
# compaction didn't help, and the orchestrator rolls over instead.
_COMPACT_COOLDOWN_S = 15 * 60
_COMPACT_RETRY_S = 60 * 60
# The newest compaction boundary the server posted a checkpoint for (or first
# saw), and the session's item count then: items since it drive the item trigger.
COMPACTION_SEEN_ITEM_LABEL = "omnigent.lead_compaction_item"
COMPACTION_SEEN_POSITION_LABEL = "omnigent.lead_compaction_position"
_NO_COMPACTION = "none"
_HANDOFF_MAX_CHARS = 24_000
_NOTES_MAX_CHARS = 8_000


@dataclasses.dataclass(frozen=True)
class _BriefLimits:
    """Character caps for one kind of brief and each of its sections.

    Each section gets a share, so a long board can't crowd out the chat.
    """

    total: int
    board: int
    # The board gives up room to the previous Lead's notes, down to this floor.
    board_min: int
    workers: int
    asks: int
    handoffs: int
    owner: int
    replies: int


_HANDOFF_LIMITS = _BriefLimits(
    total=_HANDOFF_MAX_CHARS,
    board=8_000,
    board_min=1_500,
    workers=3_000,
    asks=2_000,
    handoffs=2_500,
    owner=3_000,
    replies=3_000,
)
# A checkpoint follows a compaction, so it stays short enough not to refill the
# context it freed, and carries only the owner messages still waiting for a reply.
_CHECKPOINT_LIMITS = _BriefLimits(
    total=12_000,
    board=5_000,
    board_min=1_500,
    workers=2_000,
    asks=1_500,
    handoffs=1_500,
    owner=1_000,
    replies=0,
)
_OPEN_TICKETS_MAX = 200
_TICKET_PAGE = 100
_HELPER_SCAN_PAGES = 3
_OWNER_MESSAGES = 6
_LEAD_REPLIES = 3
# Wake-ups the Lead's harness records as user turns, such as background-task results,
# and ticket mention deliveries (see persona_mentions.mention_message); the board
# already carries the tickets those name.
_HARNESS_PREFIXES = (
    "<task-notification>",
    "<system-reminder>",
    "A person addressed you on ticket ",
    "You were cc'd by ",
)
_PEER_PREFIX = "[Message from session "
_TICKET_UPDATE_PREFIX = (
    "Automatic ticket update for project ",
    "Ticket update digest for project ",
)

# Old main session id -> pending rollover task (wait for idle, then switch).
_pending: WorkspaceScopedCache[str, asyncio.Task[None]] = WorkspaceScopedCache()
# Project id -> old main session id while a rollover is pending or switching.
_project_rollovers: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
# Old main session id -> future resolving to the successor id during the switch.
_switching: WorkspaceScopedCache[str, asyncio.Future[str | None]] = WorkspaceScopedCache()
# Main session id -> pending in-place compaction task (wait for idle, then compact).
_pending_compactions: WorkspaceScopedCache[str, asyncio.Task[None]] = WorkspaceScopedCache()
# Main session id -> monotonic time this replica last asked it to compact.
_last_compaction: WorkspaceScopedCache[str, float] = WorkspaceScopedCache()
# (session id, boundary id) pairs being checkpointed now, so none is posted twice.
_checkpointing: WorkspaceScopedSet[tuple[str, str]] = WorkspaceScopedSet()


def rollover_in_progress(project_id: str) -> bool:
    """Whether *project_id*'s orchestrator is waiting to roll over or switching now."""
    return project_id in _project_rollovers


def rollover_pending(session_id: str) -> bool:
    task = _pending.get(session_id)
    return task is not None and not task.done()


def _stores(app: Any) -> tuple[Any, Any, Any, Any]:
    notifications = getattr(app.state, "project_ticket_notifications", None)
    if notifications is None:
        raise OmnigentError("Projects are unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
    return (
        notifications.inputs.conversations,
        notifications.projects,
        notifications.tickets,
        notifications.inputs,
    )


def compaction_pending(session_id: str) -> bool:
    """Whether *session_id* is waiting to compact in place or compacting now."""
    task = _pending_compactions.get(session_id)
    return task is not None and not task.done()


def compaction_blocks_rollover(session_id: str) -> bool:
    """Whether a pending compaction should keep *session_id* from rolling over now.

    The compaction's own fallback, run from its task once it can't compact,
    still rolls over.
    """
    if not compaction_pending(session_id):
        return False
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    return current is not _pending_compactions.get(session_id)


class _AutoSettings(NamedTuple):
    """A project's automatic-trigger settings, from config ``orchestrator_rollover``."""

    enabled: bool
    items: int
    ratio: float
    # "compact" compacts in place and rolls over only as a fallback; "rollover" always rolls over.
    mode: str
    instructions: str


def _rollover_settings(project: Project) -> _AutoSettings:
    raw = project.config.get(ROLLOVER_CONFIG_KEY)
    raw = raw if isinstance(raw, dict) else {}
    enabled = raw.get("enabled", True) is not False
    items = raw.get("items", _DEFAULT_AUTO_ITEMS)
    ratio = raw.get("context_ratio", _DEFAULT_AUTO_CONTEXT_RATIO)
    items = items if isinstance(items, int) and items > 0 else _DEFAULT_AUTO_ITEMS
    ratio = (
        float(ratio)
        if isinstance(ratio, (int, float)) and 0 < ratio <= 1
        else _DEFAULT_AUTO_CONTEXT_RATIO
    )
    mode = raw.get("mode", _DEFAULT_AUTO_MODE)
    mode = mode if mode in AUTO_MODES else _DEFAULT_AUTO_MODE
    instructions = raw.get("compact_instructions")
    instructions = (
        instructions.strip()
        if isinstance(instructions, str) and instructions.strip()
        else DEFAULT_COMPACT_INSTRUCTIONS
    )
    return _AutoSettings(enabled, items, ratio, mode, instructions)


# -- Stable address ---------------------------------------------------------


async def resolve_message_target(
    request: Request, target: str, user_id: str | None
) -> tuple[str, str | None]:
    """
    Resolve a ``session_message`` destination to the project's current router.

    ``orchestrator`` or ``lead`` names the sender's project router: its Lead, or
    the persona the owner chose. A session that is rolling over resolves to its
    successor once the switch finishes. A deleted or archived former Lead resolves
    to the project's current Lead, or its router once the Lead was removed.
    Anything else is returned unchanged.

    :returns: ``(session_id, redirected_from)``; ``redirected_from`` is ``None``
        when the target was not rewritten.
    """
    try:
        conversations, projects, _, _ = _stores(request.app)
    except OmnigentError:
        return target, None
    from omnigent.server.project_router import project_router, router_session_id

    if target.strip().lower() in ROUTER_ALIASES:
        source_id = normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "")
        source = (
            await asyncio.to_thread(conversations.get_conversation, source_id)
            if source_id
            else None
        )
        if source is None or source.project_id is None:
            raise OmnigentError(
                "`orchestrator` needs a sender that belongs to a project",
                code=ErrorCode.INVALID_INPUT,
            )
        project = await asyncio.to_thread(projects.get, source.project_id, user_id=user_id)
        router = (
            await router_session_id(request.app, project, request=request) if project else None
        )
        if project is None or router is None:
            raise OmnigentError("This project has no lead or router", code=ErrorCode.NOT_FOUND)
        resolved = await _await_switch(router)
        return resolved, ORCHESTRATOR_ALIAS
    normalized = normalize_uuid(target)
    if normalized is None:
        return target, None
    if normalized in _switching:
        resolved = await _await_switch(normalized)
        return resolved, (normalized if resolved != normalized else None)
    conv = await asyncio.to_thread(conversations.get_conversation, normalized)
    if conv is not None and not conv.archived:
        return target, None
    project = await _project_for_retired(projects, normalized, user_id, conv)
    if project is not None and project.lead_removed:
        # The Lead is gone by the owner's choice: its old addresses reach the router.
        if not (await project_router(request.app, project)).is_lead:
            router = await router_session_id(request.app, project, request=request)
            if router is not None and router != normalized:
                return router, normalized
    if project is None or project.main_session_id is None or project.main_session_id == normalized:
        if conv is None and project is not None:
            raise OmnigentError(
                "This project's lead was deleted and has no successor yet",
                code=ErrorCode.NOT_FOUND,
            )
        return target, None
    resolved = await _await_switch(project.main_session_id)
    return resolved, normalized


async def _await_switch(session_id: str) -> str:
    future = _switching.get(session_id)
    if future is None:
        return session_id
    with contextlib.suppress(TimeoutError, asyncio.CancelledError):
        successor = await asyncio.wait_for(asyncio.shield(future), timeout=_SWITCH_WAIT_S)
        if successor:
            return successor
    return session_id


async def _project_for_retired(
    projects: Any, session_id: str, user_id: str | None, conv: Conversation | None
) -> Project | None:
    if conv is not None and conv.project_id is not None:
        project = await asyncio.to_thread(projects.get, conv.project_id, user_id=user_id)
        if project is not None and (
            session_id in project.retired_main_session_ids or project.main_session_id == session_id
        ):
            return project
        return None
    for project in await asyncio.to_thread(projects.list, user_id=user_id):
        if session_id in project.retired_main_session_ids or project.main_session_id == session_id:
            return project
    return None


# -- Authorization -----------------------------------------------------------


async def authorize_rollover(
    request: Any,
    user_id: str | None,
    conv: Conversation,
    permission_store: Any,
) -> Project:
    """
    Check that *conv* is a project's active orchestrator and the caller may roll it.

    The owner may roll over any of their projects' orchestrators. An agent may
    roll over only itself, identified by its bound runner and source header.
    """
    from omnigent.server.session_orchestration import (
        require_owned_session,
        require_private_bound_source,
    )

    conversations, projects, _, _ = _stores(request.app)
    if not user_id and permission_store is None:
        raise OmnigentError("Rolling over requires an owner", code=ErrorCode.FORBIDDEN)
    project = (
        await asyncio.to_thread(projects.get, conv.project_id, user_id=user_id)
        if conv.project_id
        else None
    )
    if project is None or project.main_session_id != conv.id or conv.archived:
        raise OmnigentError(
            "Only a project's active orchestrator can roll over", code=ErrorCode.INVALID_INPUT
        )
    headers = getattr(request, "headers", None)
    source_header = headers.get(ORCHESTRATION_SOURCE_HEADER) if headers is not None else None
    runner_header = headers.get(RUNNER_TUNNEL_TOKEN_HEADER) if headers is not None else None
    # A server without sign-in has no user; no grant belongs to "", as none to None.
    caller = user_id or ""
    if source_header:
        source = await asyncio.to_thread(
            require_private_bound_source, request, caller, conversations, permission_store
        )
        if source.id != conv.id:
            raise OmnigentError(
                "Only the orchestrator itself or the owner can roll it over",
                code=ErrorCode.FORBIDDEN,
            )
        return project
    if runner_header or not hasattr(request, "url"):
        raise OmnigentError(
            "Runners must name their source session to roll over", code=ErrorCode.FORBIDDEN
        )
    await asyncio.to_thread(
        require_owned_session, conv.id, caller, conversations, permission_store
    )
    return project


# -- Handoff -----------------------------------------------------------------


def _item_text(item: Any) -> str:
    data = getattr(item, "data", None)
    content = getattr(data, "content", None) or []
    parts = [
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    return "\n".join(part for part in parts if part).strip()


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split()) if limit <= 300 else text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _fit(lines: list[str], budget: int, overflow: Callable[[int], str]) -> list[str]:
    """The leading *lines* that fit in *budget* characters, then a note for the rest."""
    kept: list[str] = []
    used = 0
    for index, line in enumerate(lines):
        if used + len(line) + 1 > budget:
            return [*kept, overflow(len(lines) - index)]
        kept.append(line)
        used += len(line) + 1
    return kept


def _label_text(row: dict[str, Any]) -> str:
    return ", ".join(
        label["key"] + (f": {label['value']}" if label.get("value") else "")
        for label in row.get("labels", [])
    )


async def _unfinished_tickets(
    tickets: Any, project: Project
) -> tuple[list[dict[str, Any]], dict[str, str], list[tuple[str, int]]]:
    """Every unfinished ticket, closest to done first, with each stage's count in order."""
    first = await asyncio.to_thread(tickets.list, project.id, user_id=project.user_id, limit=1)
    stages = first.get("stages", [])
    complete = set(end_stage_ids(stages))
    names = {stage["id"]: stage["name"] for stage in stages}
    totals: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    # Later stages first: those tickets are nearest landing, so a cap never drops them.
    for stage in reversed(stages):
        after: str | None = None
        while True:
            # Finished stages are only counted, so one row is enough to read the total.
            page = await asyncio.to_thread(
                tickets.list,
                project.id,
                user_id=project.user_id,
                stage_id=stage["id"],
                after=after,
                limit=1 if stage["id"] in complete else _TICKET_PAGE,
            )
            if after is None:
                totals[stage["id"]] = int(page.get("total", len(page["data"])))
            if stage["id"] in complete:
                break
            rows += page["data"][: _OPEN_TICKETS_MAX - len(rows)]
            if len(rows) >= _OPEN_TICKETS_MAX or not page.get("has_more"):
                break
            after = page.get("last_id")
            if after is None:
                break
    counts = [(stage["name"], totals.get(stage["id"], 0)) for stage in stages]
    return rows, names, counts


async def _live_workers(
    conversations: Any,
    projects: Any,
    tickets: Any,
    project: Project,
    old: Conversation,
    open_rows: list[dict[str, Any]],
) -> list[str]:
    """The project's live role sessions, the helpers *old* started, and ticket workers."""
    from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY

    found: dict[str, tuple[Conversation, str]] = {}
    on_tickets: dict[str, list[str]] = {}
    involvement: dict[str, str] = {}
    try:
        identities = await asyncio.to_thread(
            projects.list_identities, project.id, user_id=project.user_id
        )
    except OmnigentError:
        identities = []
    roles = {
        identity.active_session_id: identity.name
        for identity in identities
        if identity.active_session_id and identity.active_session_id != old.id
    }
    for session_id, session in (
        await asyncio.to_thread(conversations.get_conversations, list(roles))
    ).items():
        if not session.archived:
            found[session_id] = (session, roles[session_id])
    after: str | None = None
    for _ in range(_HELPER_SCAN_PAGES):
        try:
            page = await asyncio.to_thread(
                conversations.list_conversations,
                limit=100,
                after=after,
                project=project.name,
                project_owner=project.user_id,
                sort_by="updated_at",
            )
        except OmnigentError:
            break
        for session in page.data:
            if (
                session.project_id == project.id
                and not session.archived
                and (session.labels or {}).get(CREATED_BY_SESSION_LABEL_KEY) == old.id
            ):
                found.setdefault(session.id, (session, "helper"))
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id
    for row in open_rows:
        try:
            linked = await asyncio.to_thread(
                tickets.sessions, project.id, row["id"], user_id=project.user_id, limit=10
            )
        except OmnigentError:
            continue
        for entry in linked.get("data", []):
            session_id = entry["session_id"]
            if session_id == old.id:
                continue
            if session_id not in found:
                session = await asyncio.to_thread(conversations.get_conversation, session_id)
                if session is None or session.archived:
                    continue
                found[session_id] = (session, "worker")
            on_tickets.setdefault(session_id, []).append(f"`{row['id'][:8]}`")
            if entry.get("involvement"):
                involvement.setdefault(session_id, entry["involvement"])
    return [
        f"- `{session_id}` {kind} ({session.live_status or 'idle'})"
        + (f" on {', '.join(on_tickets[session_id])}" if session_id in on_tickets else "")
        + f" — {_clip(involvement.get(session_id) or session.title or '', 140)}"
        for session_id, (session, kind) in found.items()
    ]


def _is_harness_turn(item: Any, text: str) -> bool:
    """A wake-up the harness or server posted as a user turn, not a person's words."""
    data = getattr(item, "data", None)
    if getattr(data, "is_meta", False) and not getattr(data, "user_authored", False):
        return True
    return text.startswith((*_TICKET_UPDATE_PREFIX, "[System:", *_HARNESS_PREFIXES))


async def build_handoff(
    app: Any,
    project: Project,
    old: Conversation,
    *,
    notes: str | None,
    reason: str,
    checkpoint: bool = False,
) -> tuple[str, str | None]:
    """
    Compose the new orchestrator's first message, or a compacted one's checkpoint.

    :param reason: Why the rollover happened, e.g. ``"requested"``; a checkpoint
        doesn't say.
    :param checkpoint: Build the short brief posted into the same session after
        it compacted, instead of a successor's handoff. It carries the board,
        live workers, human asks, recent worker handoffs and unanswered owner
        messages, within :data:`_CHECKPOINT_LIMITS`.
    :returns: ``(text, last_item_id)`` where ``last_item_id`` is the newest item
        of *old* that the handoff accounts for.
    """
    conversations, projects, tickets, _ = _stores(app)
    limits = _CHECKPOINT_LIMITS if checkpoint else _HANDOFF_LIMITS
    if checkpoint:
        intro = (
            "Your conversation history was just compacted to free up context. "
            f"You are still the orchestrator for project {project.name!r} ({project.id}) in "
            "the same session; nothing was handed over. Below is the server's current record "
            "of your open work. Check it against your compacted summary and carry on."
        )
    else:
        intro = (
            f"You are the project orchestrator for project {project.name!r} ({project.id}), "
            f"continuing from the previous orchestrator session {old.id}, which was rolled "
            f"over ({reason}) to give you a fresh context. Load the orchestrator skill and "
            "carry on coordinating. The previous conversation is archived as read-only "
            "history; read it with sys_session_get_history if you need detail. Workers that "
            "still address the old session ID, or the alias `orchestrator`, reach you."
        )
    lines: list[str] = [intro, ""]
    notes_text = _clip(notes, _NOTES_MAX_CHARS) if notes and notes.strip() else ""
    if notes_text:
        lines += ["## Notes from the previous orchestrator", notes_text, ""]

    open_rows, names, counts = await _unfinished_tickets(tickets, project)
    lines.append("## Board")
    shown = [f"{name}: {count}" for name, count in counts if count]
    lines.append(", ".join(shown) if shown else "No tickets.")
    ticket_lines: list[str] = []
    human_asks: list[str] = []
    for row in open_rows:
        labels = _label_text(row)
        stage = row.get("stage_id")
        ticket_lines.append(
            f"- `{row['id']}` [{names.get(stage, stage) if isinstance(stage, str) else stage}] "
            f"{_clip(row.get('title', ''), 120)}"
            + (f" — labels: {_clip(labels, 240)}" if labels else "")
            + (
                f" — latest: {_clip(row['latest_update'], 160)}"
                if row.get("latest_update")
                else ""
            )
        )
        ask = next(
            (label for label in row.get("labels", []) if label.get("key") == "needs-human"),
            None,
        )
        if ask is not None:
            human_asks.append(
                f"- `{row['id']}` {_clip(row.get('title', ''), 120)}"
                + (f" — asks: {_clip(ask['value'], 240)}" if ask.get("value") else "")
            )
    if ticket_lines:
        lines.append(f"Unfinished tickets ({len(open_rows)}):")
        lines += _fit(
            ticket_lines,
            max(limits.board_min, limits.board - len(notes_text)),
            lambda rest: f"…and {rest} more unfinished; read them with sys_ticket_list.",
        )
    workers = await _live_workers(conversations, projects, tickets, project, old, open_rows)
    lines += ["", "## Live workers and helpers"] + (
        _fit(workers, limits.workers, lambda rest: f"…and {rest} more.") or ["None."]
    )
    lines += ["", "## Open human requests (needs-human)"] + (
        _fit(human_asks, limits.asks, lambda rest: f"…and {rest} more.") or ["None."]
    )

    page = await asyncio.to_thread(
        conversations.list_items, old.id, limit=300, order="desc", type="message"
    )
    items = list(getattr(page, "data", page) or [])
    last_item_id = items[0].id if items else None
    handoffs: list[str] = []
    owner: list[str] = []
    replies: list[str] = []
    replied = False
    for item in items:
        role = getattr(item.data, "role", None)
        text = _item_text(item)
        if not text:
            continue
        if role == "assistant":
            replied = True
            if len(replies) < _LEAD_REPLIES and len(text) > 40:
                replies.append(text)
            continue
        if text.startswith(_PEER_PREFIX):
            if len(handoffs) < 10:
                handoffs.append(f"- {_clip(text, 600)}")
        elif _is_harness_turn(item, text):
            continue
        elif len(owner) < _OWNER_MESSAGES and not (checkpoint and replied):
            # Newest first: one read before any reply came after the Lead's last reply.
            unanswered = "**Not answered yet:** " if not replied else ""
            owner.append(f"- {unanswered}{_clip(text, 800)}")
    lines += [
        "",
        "## Recent worker handoffs, newest first (check for branches awaiting landing)",
    ] + (_fit(handoffs, limits.handoffs, lambda rest: f"…and {rest} more.") or ["None."])
    owner_heading = (
        "## Owner messages you haven't answered yet, newest first"
        if checkpoint
        else "## Recent owner messages, newest first"
    )
    lines += ["", owner_heading] + (
        _fit(owner, limits.owner, lambda rest: f"…and {rest} more.") or ["None."]
    )
    if replies and limits.replies:
        budget = limits.replies // len(replies)
        lines += [
            "",
            "## The previous orchestrator's last replies, newest first "
            "(carry on with anything it promised)",
        ]
        lines += [f"- {_clip(reply, budget)}" for reply in replies]
    # Kept outside the size cut, so a truncated brief still says how to carry on.
    if checkpoint:
        closing = (
            "Your monitors, timers and background jobs are still running, so don't re-arm "
            "them. Don't redo work the handoffs say is done. If the summary and this record "
            "disagree, trust this record for tickets and asks, and re-read the board with "
            "sys_ticket_list before acting."
        )
    else:
        closing = (
            "Start by re-reading the board with sys_ticket_list and confirming which branches "
            "are still waiting to land. Don't redo work that the handoffs say is done. "
            "Background timers and monitors the previous orchestrator started don't carry "
            "over: re-arm any you still need."
        )
    text = "\n".join(lines)
    limit = limits.total - len(closing) - 2
    if len(text) > limit:
        text = text[: limit - 60] + (
            "\n\n…(checkpoint truncated; read the board with sys_ticket_list)"
            if checkpoint
            else "\n\n…(handoff truncated; see the old session)"
        )
    text = f"{text}\n\n{closing}"
    from omnigent.server.system_turns import system_turn

    return system_turn(text, "Lead checkpoint" if checkpoint else "Lead handoff"), last_item_id


# -- Creating the successor --------------------------------------------------


def _owner_request(app: Any, key: str, template: Any | None = None) -> Request:
    """A request carrying the owner's identity but no agent source, for create."""
    dropped = {
        ORCHESTRATION_SOURCE_HEADER.lower(),
        RUNNER_TUNNEL_TOKEN_HEADER.lower(),
        "idempotency-key",
        "content-length",
        "content-type",
    }
    headers: list[tuple[bytes, bytes]] = []
    scope_template = getattr(template, "scope", None) or {}
    for name, value in scope_template.get("headers", []):
        if name.decode("latin-1").lower() not in dropped:
            headers.append((name, value))
    headers.append((b"idempotency-key", key.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": scope_template.get("scheme", "http"),
        "path": "/v1/sessions",
        "raw_path": b"/v1/sessions",
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": scope_template.get("client", ("127.0.0.1", 0)),
        "server": scope_template.get("server", ("127.0.0.1", 0)),
        "app": app,
        "state": {},
    }
    for extra in ("user", "auth"):
        if extra in scope_template:
            scope[extra] = scope_template[extra]
    return Request(scope)


def carried_over_session_choices(previous: Any, config: dict[str, Any]) -> dict[str, Any]:
    """The old Lead's model, effort and harness to keep, where the project sets none.

    A default the project sets (for example the Lead's model chosen in Team) wins,
    so the new Lead picks it up instead of inheriting its predecessor's.
    """
    if previous is None:
        return {}
    return {
        field: value
        for field, config_key, value in (
            ("model_override", "model", previous.model_override),
            ("reasoning_effort", "effort", previous.reasoning_effort),
            ("harness_override", "harness", previous.harness_override),
        )
        if value and field not in config and config_key not in config
    }


async def start_fresh_main_session(
    app: Any,
    project: Project,
    *,
    user_id: str | None,
    expected_main_session_id: str | None,
    first_message: str | None = None,
    reason: str = "heal",
    template_request: Any | None = None,
    previous: Conversation | None = None,
    nonce: str | None = None,
) -> str:
    """
    Start a new main session for *project*, replacing *expected_main_session_id*.

    Uses the ordinary create pipeline, so the pointer moves by compare-and-set
    only after the new row exists. The current main must be absent, missing or
    archived. A fresh idempotency key avoids the deterministic initial-creation ID.
    *first_message* is enqueued ahead of any pending ticket updates.

    :returns: The new session's id.
    :raises OmnigentError: ``CONFLICT`` if the main session changed meanwhile.
    """
    from omnigent.server.project_main_session import (
        default_project_agent_id,
        project_session_payload,
    )

    create = getattr(app.state, "project_session_create", None)
    if create is None:
        raise OmnigentError("Sessions are unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
    _, _, _, inputs = _stores(app)
    key = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"omnigent:main-rollover:{project.id}:{expected_main_session_id}:{reason}:"
        f"{nonce or uuid.uuid4().hex}",
    ).hex
    request = _owner_request(app, key, template_request)
    base: dict[str, Any] = {
        "project_id": project.id,
        "title": "Lead",
        "agent_id": project.config.get("agent_id") or (previous.agent_id if previous else None),
        "project_main_session": True,
        "expected_main_session_id": expected_main_session_id,
    }
    base.update(carried_over_session_choices(previous, project.config))
    payload = await project_session_payload(request, project, base)
    if not payload.get("agent_id"):
        payload["agent_id"] = await default_project_agent_id(
            request, getattr(app.state, "agent_store", None), payload.get("host_id")
        )

    async def queue_first_message(new_id: str) -> None:
        # Runs after the bind but before launch, so the first turn starts with it
        # even when ticket updates were queued the moment the pointer moved.
        if first_message:
            await _enqueue_message(
                app, inputs, new_id, first_message, user_id, first=True, deliver=False
            )

    created = await create(request, user_id, payload, queue_first_message)
    session_id = getattr(created, "id", None) or getattr(created, "session_id", None)
    if not isinstance(session_id, str):
        raise OmnigentError("Session creation failed", code=ErrorCode.INTERNAL_ERROR)
    if first_message:
        await inputs.deliver_pending(app, session_id)
    return session_id


async def _enqueue_message(
    app: Any,
    inputs: Any,
    session_id: str,
    text: str,
    user_id: str | None,
    *,
    first: bool,
    deliver: bool = True,
    stable_id: str | None = None,
) -> None:
    from omnigent.server.schemas import SessionEventInput

    data: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": text}]}
    if stable_id is not None:
        data["stable_id"] = stable_id
    await inputs.enqueue(
        session_id,
        SessionEventInput(type="message", data=data),
        user_id=user_id,
        headers=Headers(),
        first=first,
    )
    if deliver:
        await inputs.deliver_pending(app, session_id)


# -- Rollover ----------------------------------------------------------------


async def _wait_until_idle(
    conversations: Any, session_id: str, action: str, *, background_ok: bool = False
) -> Conversation | None:
    """Return *session_id* once it has been idle for two polls, or ``None`` if it never is.

    :param action: What waits, for the give-up log line, e.g. ``"rollover"``.
    :param background_ok: Count a session whose only work is in the background, such
        as a monitor, as idle. A compaction leaves that work running; a rollover doesn't.
    :returns: The idle conversation, or ``None`` when it was archived, deleted, or
        never idle within :data:`_WAIT_S`.
    """
    from omnigent.server.routes._sessions.tool_reload import _session_settled

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_S
    idle = 0
    while True:
        conv = await asyncio.to_thread(conversations.get_conversation, session_id)
        if conv is None or conv.archived:
            return None
        settled = _session_settled(conv.id, conv.live_status, background_ok=background_ok)
        idle = idle + 1 if settled else 0
        if idle >= _IDLE_POLLS:
            return conv
        if loop.time() >= deadline:
            _logger.warning("Orchestrator %s for %s gave up: never idle", action, session_id)
            return None
        await asyncio.sleep(_IDLE_POLL_S)


def schedule_rollover(
    request: Any,
    session_id: str,
    *,
    user_id: str | None,
    notes: str | None = None,
    reason: str = "requested",
    on_done: Callable[[str | None], None] | None = None,
) -> bool:
    """
    Roll *session_id* over once it is idle; return ``False`` if one is already pending.

    The wait lives in this replica's memory, so a server restart drops a rollover
    that has not fired; the automatic trigger re-arms it.
    """
    app = request.app
    if rollover_pending(session_id) or compaction_blocks_rollover(session_id):
        return False
    conversations, _, _, _ = _stores(app)

    async def _when_idle() -> None:
        conv = await _wait_until_idle(conversations, session_id, "rollover")
        if conv is None:
            return
        successor = await _rollover_now(request, conv, user_id=user_id, notes=notes, reason=reason)
        if on_done is not None:
            on_done(successor)

    task = asyncio.create_task(_when_idle(), name=f"rollover-orchestrator:{session_id}")
    _pending[session_id] = task

    async def _project_marker() -> None:
        conv = await asyncio.to_thread(conversations.get_conversation, session_id)
        if conv is not None and conv.project_id and not task.done():
            _project_rollovers[conv.project_id] = session_id

    marker = asyncio.create_task(_project_marker())

    def _done(finished: asyncio.Task[None]) -> None:
        if _pending.get(session_id) is finished:
            del _pending[session_id]
        marker.cancel()
        for project_id, old in list(_project_rollovers.items()):
            if old == session_id:
                del _project_rollovers[project_id]
        if not finished.cancelled() and finished.exception() is not None:
            _logger.warning(
                "Orchestrator rollover for %s failed", session_id, exc_info=finished.exception()
            )

    task.add_done_callback(_done)
    return True


async def _rollover_now(
    request: Any,
    old: Conversation,
    *,
    user_id: str | None,
    notes: str | None,
    reason: str,
) -> str | None:
    """Archive *old*, start its successor with a handoff, and forward late messages."""
    from omnigent.server.routes._sessions.orchestration import (
        _cancel_pending_archive_stop,
        _spawn_archive_stop,
    )

    app = request.app
    conversations, projects, _, inputs = _stores(app)
    project = await asyncio.to_thread(projects.get, old.project_id, user_id=user_id)
    if project is None or project.main_session_id != old.id:
        return None
    _project_rollovers[project.id] = old.id
    future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
    _switching[old.id] = future
    successor: str | None = None
    try:
        # Archive first: ticket updates then wait for the successor instead of
        # landing in the old session after the handoff snapshot.
        await asyncio.to_thread(conversations.update_conversation, old.id, archived=True)
        try:
            handoff, last_item_id = await build_handoff(
                app, project, old, notes=notes, reason=reason
            )
            successor = await start_fresh_main_session(
                app,
                project,
                user_id=user_id,
                expected_main_session_id=old.id,
                first_message=handoff,
                reason="rollover",
                template_request=request,
                previous=old,
                nonce=last_item_id or uuid.uuid4().hex,
            )
        except BaseException:
            await asyncio.to_thread(conversations.update_conversation, old.id, archived=False)
            raise
        _spawn_archive_stop(
            old.id,
            conversations,
            getattr(app.state, "runner_router", None),
            getattr(app.state, "host_registry", None),
            host_store=getattr(app.state, "host_store", None),
            sandbox_config=getattr(app.state, "sandbox_config", None),
            host_session_recoverer=getattr(app.state, "host_session_recoverer", None),
        )
        await asyncio.to_thread(conversations.set_labels, old.id, {SUCCESSOR_LABEL_KEY: successor})
        await asyncio.to_thread(
            conversations.set_labels, successor, {PREDECESSOR_LABEL_KEY: old.id}
        )
        await _forward_late_messages(app, inputs, conversations, old.id, last_item_id, successor)
        _logger.info("Rolled orchestrator %s over to %s (%s)", old.id, successor, reason)
        from omnigent.server.routes._sessions.helpers import announce_projects_changed

        announce_projects_changed(user_id)
        return successor
    except BaseException:
        _cancel_pending_archive_stop(old.id)
        raise
    finally:
        if not future.done():
            future.set_result(successor)
        _switching.pop(old.id, None)
        _project_rollovers.pop(project.id, None)


async def _forward_late_messages(
    app: Any,
    inputs: Any,
    conversations: ConversationStore,
    old_id: str,
    after_item_id: str | None,
    successor: str,
) -> None:
    """Re-send user messages that reached *old_id* after the handoff snapshot."""
    try:
        page = await asyncio.to_thread(
            conversations.list_items, old_id, limit=50, after=after_item_id, type="message"
        )
    except Exception:
        _logger.warning("Could not read late messages for %s", old_id, exc_info=True)
        return
    for item in page.data:
        if getattr(item.data, "role", None) != "user":
            continue
        text = _item_text(item)
        if not text or text.startswith(_TICKET_UPDATE_PREFIX):
            continue
        await _enqueue_message(
            app,
            inputs,
            successor,
            f"[Forwarded from the previous orchestrator session {old_id}]\n{text}",
            None,
            first=False,
        )


# -- Compacting in place ----------------------------------------------------


async def _latest_compaction(conversations: Any, session_id: str) -> Any | None:
    """The newest compaction boundary item in *session_id*, or ``None``."""
    page = await asyncio.to_thread(
        conversations.list_items, session_id, limit=1, order="desc", type="compaction"
    )
    items = list(getattr(page, "data", page) or [])
    return items[0] if items else None


async def checkpoint_new_compaction(
    app: Any, project: Project, conv: Conversation, *, user_id: str | None
) -> Conversation:
    """
    Post a checkpoint into *conv* for a compaction boundary it hasn't had one for.

    A boundary from any source counts: the server's request, the person's
    ``/compact``, or the harness compacting on its own. The first boundary this
    server sees only starts the item count, since nothing is known to be missing.

    :param user_id: The project owner, who the checkpoint is delivered as.
    :returns: *conv* with its compaction labels as they are now.
    """
    conversations, _, _, inputs = _stores(app)
    latest = await _latest_compaction(conversations, conv.id)
    latest_id = latest.id if latest is not None else _NO_COMPACTION
    key = (conv.id, latest_id)
    # No await between this check and the add, so concurrent callers can't both pass.
    if key in _checkpointing:
        return conv
    _checkpointing.add(key)
    try:
        fresh = await asyncio.to_thread(conversations.get_conversation, conv.id)
        conv = fresh if fresh is not None else conv
        seen = conv.labels.get(COMPACTION_SEEN_ITEM_LABEL)
        if seen == latest_id:
            return conv
        # Without a boundary, items count from the session's start.
        position = (conv.next_position or 0) if latest is not None else 0
        labels = {
            COMPACTION_SEEN_ITEM_LABEL: latest_id,
            COMPACTION_SEEN_POSITION_LABEL: str(position),
        }
        await asyncio.to_thread(conversations.set_labels, conv.id, labels)
        conv = dataclasses.replace(conv, labels={**conv.labels, **labels})
        if seen is None or latest is None:
            return conv
        text, _ = await build_handoff(
            app, project, conv, notes=None, reason="compacted", checkpoint=True
        )
    finally:
        _checkpointing.discard(key)
    try:
        await _enqueue_message(
            app,
            inputs,
            conv.id,
            text,
            user_id,
            first=False,
            stable_id=checkpoint_stable_id(conv.id, latest_id),
        )
    except OmnigentError as exc:
        if exc.code != ErrorCode.CONFLICT:
            raise
        # Another server already posted this boundary's checkpoint.
        _logger.info("Checkpoint for %s after %s was already posted", conv.id, latest_id)
        return conv
    _logger.info("Posted a checkpoint to orchestrator %s after compaction %s", conv.id, latest_id)
    return conv


def checkpoint_stable_id(session_id: str, boundary_id: str) -> str:
    """The message id of *session_id*'s checkpoint for *boundary_id*, the same on every server.

    The conversation store keeps one item per id, so servers that each notice the
    same compaction post one checkpoint between them.
    """
    return hashlib.sha256(f"lead-checkpoint:{session_id}:{boundary_id}".encode()).hexdigest()[:32]


async def _compact_now(
    app: Any, project: Project, conv: Conversation, instructions: str, *, user_id: str | None
) -> bool:
    """
    Ask *conv*'s harness to compact with *instructions*, then checkpoint it.

    :returns: ``True`` once a new compaction boundary appeared and its checkpoint
        was posted; ``False`` when the harness can't compact, the runner refused,
        or no boundary appeared within :data:`_COMPACT_BOUNDARY_WAIT_S`.
    """
    from omnigent.server.routes._sessions.helpers import (
        _TUI_INJECT_FORWARD_TIMEOUT_S,
        _forward_session_change_to_runner,
    )

    conversations, _, _, _ = _stores(app)
    before = await _latest_compaction(conversations, conv.id)
    result = await _forward_session_change_to_runner(
        conv.id,
        getattr(app.state, "runner_router", None),
        {"type": "compact", "instructions": instructions},
        timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
    )
    if result is None or result.status_code != 200:
        _logger.info(
            "Orchestrator %s could not compact in place (runner answered %s)",
            conv.id,
            None if result is None else result.status_code,
        )
        return False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _COMPACT_BOUNDARY_WAIT_S
    while loop.time() < deadline:
        await asyncio.sleep(_COMPACT_POLL_S)
        latest = await _latest_compaction(conversations, conv.id)
        if latest is not None and (before is None or latest.id != before.id):
            await checkpoint_new_compaction(app, project, conv, user_id=user_id)
            return True
    _logger.warning("Orchestrator %s left no compaction boundary in time", conv.id)
    return False


def schedule_compaction(
    request: Any,
    project: Project,
    session_id: str,
    *,
    user_id: str | None,
    reason: str,
    instructions: str,
) -> bool:
    """
    Compact *session_id* in place once it is idle, rolling it over if that fails.

    :returns: ``False`` if a compaction or rollover is already pending.
    """
    app = request.app
    if rollover_pending(session_id) or compaction_pending(session_id):
        return False
    conversations, _, _, _ = _stores(app)

    async def _when_idle() -> None:
        conv = await _wait_until_idle(conversations, session_id, "compaction", background_ok=True)
        if conv is None:
            return
        _last_compaction[session_id] = time.monotonic()
        if await _compact_now(app, project, conv, instructions, user_id=user_id):
            return
        schedule_rollover(
            request, session_id, user_id=user_id, reason=f"{reason}; it couldn't compact"
        )

    task = asyncio.create_task(_when_idle(), name=f"compact-orchestrator:{session_id}")
    _pending_compactions[session_id] = task

    def _done(finished: asyncio.Task[None]) -> None:
        if _pending_compactions.get(session_id) is finished:
            del _pending_compactions[session_id]
        if not finished.cancelled() and finished.exception() is not None:
            _logger.warning(
                "Orchestrator compaction for %s failed", session_id, exc_info=finished.exception()
            )

    task.add_done_callback(_done)
    return True


# -- Automatic trigger -------------------------------------------------------


def _over_threshold(conv: Conversation, items: int, ratio: float) -> str | None:
    try:
        since = int(conv.labels.get(COMPACTION_SEEN_POSITION_LABEL, "0"))
    except ValueError:
        since = 0
    # Items since the newest compaction: the harness summarized everything before it.
    recent = (conv.next_position or 0) - since
    if recent >= items:
        return f"automatic: {recent} items ≥ {items}"
    try:
        tokens = int(conv.labels.get("omnigent.last_context_tokens", "0"))
        window = int(conv.labels.get("omnigent.last_context_window", "0"))
    except ValueError:
        return None
    if window > 0 and tokens / window >= ratio:
        return f"automatic: context {tokens}/{window} ≥ {ratio:.0%}"
    return None


async def check_auto_rollover(app: Any) -> list[str]:
    """
    Keep every orchestrator under its thresholds; return the ids scheduled to act.

    Posts a checkpoint after any new compaction. An orchestrator past a threshold
    compacts in place (mode ``compact``, the default) or rolls over (mode
    ``rollover``, or when the last compaction within the hour didn't help).
    """
    conversations, projects, _, _ = _stores(app)
    scheduled: list[str] = []
    for project_id, user_id, main_id in await asyncio.to_thread(projects.list_main_sessions):
        if rollover_pending(main_id) or project_id in _project_rollovers:
            continue
        project = await asyncio.to_thread(projects.get, project_id, user_id=user_id)
        if project is None or project.main_session_id != main_id:
            continue
        settings = _rollover_settings(project)
        if not settings.enabled:
            continue
        conv = await asyncio.to_thread(conversations.get_conversation, main_id)
        if conv is None or conv.archived or conv.project_id != project_id:
            continue
        conv = await checkpoint_new_compaction(app, project, conv, user_id=user_id)
        if compaction_pending(main_id):
            continue
        reason = _over_threshold(conv, settings.items, settings.ratio)
        if reason is None:
            continue
        request = _owner_request(app, uuid.uuid4().hex)
        last = _last_compaction.get(main_id)
        since_last = None if last is None else time.monotonic() - last
        if settings.mode == "compact" and (since_last is None or since_last >= _COMPACT_RETRY_S):
            if schedule_compaction(
                request,
                project,
                main_id,
                user_id=user_id,
                reason=reason,
                instructions=settings.instructions,
            ):
                scheduled.append(main_id)
            continue
        if since_last is not None and since_last < _COMPACT_COOLDOWN_S:
            # Its context reading refreshes on the next turn; look again later.
            continue
        if schedule_rollover(request, main_id, user_id=user_id, reason=reason):
            scheduled.append(main_id)
    return scheduled


def start_auto_rollover(app: Any) -> asyncio.Task[None]:
    async def run() -> None:
        while True:
            await asyncio.sleep(_AUTO_CHECK_S)
            try:
                await check_auto_rollover(app)
            except Exception:
                _logger.exception("Automatic orchestrator rollover check failed")

    return asyncio.create_task(run(), name="orchestrator-auto-rollover")
