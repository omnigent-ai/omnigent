"""Check in on stalled project work and escalate to the project's router (its Lead by default).

A server-run, non-LLM loop. Every check it looks at each project with an
orchestrator and:

- finds tickets in a working stage (any stage between the first and the
  completed one) whose ticket and linked workers have shown no activity for the
  stage's threshold, while no linked worker is running. When the project's review
  stage comes before the last stage before completion (like Verified after Review),
  that last stage holds finished work waiting to ship: its tickets get no
  ladder, only one reminder to the lead after ``ship_wait_hours`` without
  activity;
- walks an escalation ladder for each such ticket: nudge the worker, then
  restart its runner (the Reload tools path), then escalate to the lead with a
  one-line summary. Each step waits ``step_minutes`` and is recorded on the
  ticket as an agent note. Any new ticket activity resets the ladder. When a
  full cycle goes unanswered, or a worker's latest human-audience comment is
  still open, the loop parks the ticket with ``needs-human`` and stops. A park
  the loop raised clears itself once a session moves the ticket or, for a
  silent stall, a worker runs again;
- watches the lead itself: when it failed, its main session is gone, or a
  queued message has waited ``lead_response_minutes`` while it sat idle, the
  loop restarts it, then rolls it over, or restores a deleted one;
- tells the owner, once, when the router's session or a role's session has been
  mid-turn for ``stall_minutes`` without output of its own, and tells the lead
  about a stalled role too. Messages queued to a session aren't its output. A
  ticket waiting on a stuck role gets a note saying so instead of a park, since
  it isn't waiting on the owner;
- gives the lead a short periodic review turn every ``review_hours`` when the
  board changed since the last one;
- wakes the lead once about tickets people filed that are still untriaged a few
  minutes later (see :mod:`omnigent.server.ticket_triage`);
- tells the lead once when the project has a Reviewer but no stage hands tickets
  to it, so reviews aren't silently never delivered.

Settings live in project config ``reliability`` (see :func:`settings`). A stage
whose ``stage_minutes`` is 0 or false gets no stall ladder, for stages like
Verified that only wait on a push; a ``waiting`` wake-up there still fires, and so
does one on a finished ticket. Ticket ladders are saved under the data directory so a
server restart resumes them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from omnigent.entities.project_ticket import (
    TICKET_PAGE_MAX,
    CommentOnTicket,
    TicketActor,
    TicketLabel,
    UpdateTicket,
    end_stage_ids,
    review_stage_id,
    working_stage_ids,
)
from omnigent.host.disk_status import DISK_CRITICAL, disk_level, format_size, low_disk_line
from omnigent.host.frames import HostDiskVolume
from omnigent.server import project_memory_review as memory_review
from omnigent.server import ticket_triage
from omnigent.server.project_identities import ORCHESTRATOR_IDENTITY_ID
from omnigent.server.project_memory_review import RoleReview
from omnigent.server.project_router import (
    project_identities,
    project_router,
    router_session_id,
    router_session_ids,
)
from omnigent.server.project_ticket_pages import board_stages, tickets_in_stages
from omnigent.server.ticket_review import REVIEWER_NAME

_logger = logging.getLogger(__name__)

CONFIG_KEY = "reliability"
NOTE_PREFIX = "Reliability check"
_CHECK_SECONDS = float(os.environ.get("OMNIGENT_RELIABILITY_CHECK_SECONDS", "60"))
_ENABLED = os.environ.get("OMNIGENT_RELIABILITY_LOOP", "1") not in ("0", "false", "off")
_MID_TURN = ("running", "waiting")
# Newest items a mid-turn check reads to find the session's own latest output.
_OUTPUT_SCAN_ITEMS = 50
# Set on a session while it is stuck on one tool call, to a short reason; a flag,
# written by the stuck-tool-call check, which tells the router itself.
STUCK_LABEL = "omnigent.stuck"
# Unfinished tickets one pass reads and checks, so a huge board can't stall the loop.
_BOARD_TICKETS_MAX = 500
# Finished tickets the first pass reads to find their `waiting` labels; later passes
# read only those changed since, reaching back a little for writes still committing.
_FINISHED_TICKETS_MAX = 10_000
_FINISHED_READ_OVERLAP_S = 120
# A warned filesystem is warned about again once it has climbed this far above the low line.
_DISK_REARM_FACTOR = 1.25
# Hosts report every 5 minutes; an older report is from a host that went away.
_DISK_REPORT_MAX_AGE_S = 15 * 60
_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "stall_minutes": 30.0,
    "stage_minutes": {},
    "step_minutes": 15.0,
    "lead_response_minutes": 15.0,
    "review_hours": 4.0,
    "max_wait_hours": 72.0,
    "owner_wait_hours": 24.0,
    "ship_wait_hours": 24.0,
}
WAITING_LABEL = "waiting"
# The loop writes as an agent, not a person: its notes and label edits must not
# start worker turns or wake the orchestrator the way a person's comment does.
LOOP_AGENT_ID = uuid.uuid5(uuid.NAMESPACE_URL, "omnigent:project-reliability-loop").hex


def ship_stage_id(
    stages: list[dict[str, Any]], config: dict[str, Any] | None = None
) -> str | None:
    """The stage holding finished work waiting to ship, or ``None``.

    That is the last stage before the end stages when the project's review stage (see
    :func:`review_stage_id`, read with project *config*) comes before it, like
    Verified after Review; it's a worker's job nowhere else, including on the
    default board, where the stage before Done is Review itself.
    """
    working = working_stage_ids(stages)
    if len(working) < 2:
        return None
    review = review_stage_id(stages, config)
    return working[-1] if review in working[:-1] else None


def _loop_actor(project: Any) -> TicketActor:
    return TicketActor(user_id=project.user_id, agent_id=LOOP_AGENT_ID)


NUDGE, RESTART, ESCALATE, PARK = 1, 2, 3, 4
LEAD_RESTART, LEAD_ROLLOVER = 1, 2


@dataclass
class Settings:
    enabled: bool
    stall_s: float
    stage_s: dict[str, float]
    # Stages the stall ladder skips, e.g. a Verified stage that only waits on a push.
    unwatched_stages: frozenset[str]
    step_s: float
    lead_response_s: float
    review_s: float
    max_wait_s: float
    owner_wait_s: float
    ship_wait_s: float

    def threshold(self, stage_id: str) -> float:
        return self.stage_s.get(stage_id, self.stall_s)


def settings(config: dict[str, Any]) -> Settings:
    """Read ``config["reliability"]``; any missing or invalid value uses its default."""
    raw = config.get(CONFIG_KEY)
    raw = raw if isinstance(raw, dict) else {}

    def number(key: str) -> float:
        value = raw.get(key, _DEFAULTS[key])
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        return float(value) if ok else float(_DEFAULTS[key])

    stages = raw.get("stage_minutes")
    stage_items = list(stages.items()) if isinstance(stages, dict) else []
    stage_s = {
        str(stage): float(minutes) * 60
        for stage, minutes in stage_items
        if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes > 0
    }
    # 0 or false turns the stall ladder off for that stage.
    unwatched = frozenset(
        str(stage) for stage, minutes in stage_items if minutes is False or minutes == 0
    )
    return Settings(
        enabled=raw.get("enabled", True) is not False,
        stall_s=number("stall_minutes") * 60,
        stage_s=stage_s,
        unwatched_stages=unwatched,
        step_s=number("step_minutes") * 60,
        lead_response_s=number("lead_response_minutes") * 60,
        review_s=number("review_hours") * 3600,
        max_wait_s=number("max_wait_hours") * 3600,
        owner_wait_s=number("owner_wait_hours") * 3600,
        ship_wait_s=number("ship_wait_hours") * 3600,
    )


@dataclass
class TicketLadder:
    step: int = 0
    at: float = 0.0
    ticket_mark: int = 0
    stalled_since: float = 0.0
    worker_marks: dict[str, int] = field(default_factory=dict)


@dataclass
class LeadLadder:
    step: int = 0
    at: float = 0.0
    session_id: str | None = None


@dataclass
class Wait:
    """A ticket's ``waiting`` label: wake *setter* at *wake_at* with *note*."""

    raw: str
    wake_at: float
    note: str
    set_at: float | None = None
    setter: str | None = None
    confirm_asked: bool = False


def parse_wait(ticket: dict[str, Any]) -> tuple[str, float, str] | None:
    """Read ``waiting: <ISO-8601 time with offset> <note>``; ``None`` if absent or unreadable."""
    from datetime import datetime

    for label in ticket.get("labels") or []:
        if label.get("key") != WAITING_LABEL:
            continue
        raw = (label.get("value") or "").strip()
        when, _, note = raw.partition(" ")
        try:
            parsed = datetime.fromisoformat(when)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return raw, parsed.timestamp(), note.strip()
    return None


def owner_wait_reason(ticket: dict[str, Any]) -> str | None:
    """Why the ticket is waiting on the owner, or ``None``: ``needs-human``, or an
    approved change whose ``risk`` still lacks the owner's ``risk-ok``."""
    keys = {label.get("key") for label in ticket.get("labels") or []}
    if "needs-human" in keys:
        return "needs-human"
    if "risk" in keys and "risk-ok" not in keys and "approved" in keys:
        return "risk awaiting risk-ok"
    return None


_ASK = re.compile(
    r"\?|\b(should|may|can|shall) I\b|\bdecision\b"
    r"|\b(waiting|blocked) on (you|the (user|owner|human))"
    r"|\bplease (confirm|approve|decide|choose|answer|reply)\b|\bneeds? your\b",
    re.IGNORECASE,
)
_URL = re.compile(r"https?://\S+")


def implied_owner_wait(
    events: list[dict[str, Any]], lead_sessions: set[Any]
) -> tuple[str, dict[str, Any]] | None:
    """An unlabeled wait on the owner: the latest session comment, from a worker to them.

    Returns ``("ask", event)`` when that comment reads as a question or request,
    ``("maybe", event)`` for any other human-audience worker comment, else ``None``.
    A later person event, stage change or label change answers or supersedes it.
    """
    found: dict[str, Any] | None = None
    for event in events:
        session_id, agent_id = event.get("session_id"), event.get("agent_id")
        payload = event.get("payload") or {}
        if session_id is None and agent_id != LOOP_AGENT_ID:
            found = None
        elif event.get("kind") == "updated":
            changes = payload.get("changes") or {}
            if "stage_id" in changes or "labels" in changes:
                found = None
        elif event.get("kind") in ("comment", "execution") and session_id is not None:
            # Only the latest session comment counts; a lead's reply clears it too.
            human = event.get("kind") == "comment" and payload.get("audience") == "human"
            found = event if human and session_id not in lead_sessions else None
    if found is None:
        return None
    text = _URL.sub("", (found.get("payload") or {}).get("text") or "")
    return ("ask" if _ASK.search(text) else "maybe"), found


def _event_labels(event: dict[str, Any]) -> list[Any] | None:
    payload = event.get("payload") or {}
    if event.get("kind") == "created":
        labels = payload.get("labels")
    else:
        labels = (payload.get("changes") or {}).get("labels")
    return labels if isinstance(labels, list) else None


def _has_needs_human(labels: list[Any]) -> bool:
    return any(isinstance(label, dict) and label.get("key") == "needs-human" for label in labels)


@dataclass
class LoopPark:
    """An open ``needs-human`` that this loop added, and what has happened since."""

    at: float
    # Parked on a worker's open question, not on silence.
    asked: bool
    # The first later worker event on the ticket (comment, execution or edit), or a
    # lead's stage move.
    progress: dict[str, Any] | None
    # A session's human-audience question to the owner after the park.
    new_ask: bool


def loop_park(events: list[dict[str, Any]], lead_sessions: set[Any]) -> LoopPark | None:
    """The loop's own still-open ``needs-human`` park, or ``None`` if the flag isn't the loop's.

    A session that edits labels and keeps ``needs-human`` makes the ask its own.
    """
    park: LoopPark | None = None
    start = 0
    flagged = False
    for index, event in enumerate(events):
        labels = _event_labels(event)
        from_session = event.get("session_id") is not None
        if labels is not None:
            has = _has_needs_human(labels)
            by_loop = not from_session and event.get("agent_id") == LOOP_AGENT_ID
            if has and not flagged:
                implied = implied_owner_wait(events[:index], lead_sessions)
                park = (
                    LoopPark(
                        at=float(event.get("created_at") or 0),
                        asked=implied is not None and implied[0] == "ask",
                        progress=None,
                        new_ask=False,
                    )
                    if by_loop
                    else None
                )
                start = index + 1
            elif not has or not by_loop:
                # Cleared, or someone else re-asserted the ask and now owns it.
                park = None
            flagged = has
            continue
        if park is not None and from_session and park.progress is None:
            # A lead restating the ask isn't progress; its stage move is.
            moved = "stage_id" in ((event.get("payload") or {}).get("changes") or {})
            if event.get("session_id") not in lead_sessions or moved:
                if event.get("kind") in ("comment", "execution", "updated"):
                    park.progress = event
    if park is not None:
        later = implied_owner_wait(events[start:], lead_sessions)
        park.new_ask = later is not None and later[0] == "ask"
    return park


def _waited_roles(stages: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, str]:
    """Stages whose tickets wait on a role whatever their assignee: review on the Reviewer."""
    review = review_stage_id(stages, config)
    return {review: REVIEWER_NAME} if review else {}


def _when(timestamp: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(timestamp, UTC).strftime("%a %d %b %H:%M UTC")


@dataclass
class ProjectState:
    tickets: dict[str, TicketLadder] = field(default_factory=dict)
    waits: dict[str, Wait] = field(default_factory=dict)
    # Ticket id -> (when the loop first saw it waiting on the owner, reminder sent).
    owner_waits: dict[str, tuple[float, bool]] = field(default_factory=dict)
    # Ticket id -> (ticket updated_at when read, the loop's own open park or None).
    parks: dict[str, tuple[int, LoopPark | None]] = field(default_factory=dict)
    lead: LeadLadder = field(default_factory=LeadLadder)
    started_at: float = field(default_factory=time.time)
    last_review_at: float = 0.0
    # Wall-clock time of the last periodic review; only tickets changed after it count.
    reviewed_mark: int = 0
    escalated: set[str] = field(default_factory=set)
    # Ticket id -> its running workers' output positions, when they last moved, reported.
    mid_turn: dict[str, MidTurn] = field(default_factory=dict)
    # Ticket id -> the ticket's updated_at when the Lead was last reminded it's waiting to ship.
    ship_reminded: dict[str, int] = field(default_factory=dict)
    # Role id -> when its session was last asked to review its memory.
    memory_reviews: dict[str, RoleReview] = field(default_factory=dict)
    # Automations of the project whose current failure streak the Lead was told about.
    failing_automations: set[str] = field(default_factory=set)
    # Automations of the project the Lead was told stopped running when expected.
    overdue_automations: set[str] = field(default_factory=set)
    # Untriaged tickets the Lead was woken about; dropped once they're picked up.
    triage_woken: set[str] = field(default_factory=set)
    # The Lead was told the project's Reviewer has no review stage; reset once it has one.
    review_stage_warned: bool = False
    # The last pass hit the unfinished-ticket cap; logged once each time it starts.
    board_truncated: bool = False
    # Router and role session id -> its mid-turn watch, while it's mid-turn.
    session_stalls: dict[str, SessionStall] = field(default_factory=dict)
    # Ticket id -> the stuck session its last "waiting on a stuck session" note named.
    stuck_waits: dict[str, str] = field(default_factory=dict)
    # Finished tickets with a `waiting` label, and the wall-clock time they were last
    # looked for; ``None`` until this process has read the finished tickets once.
    finished_waits: set[str] = field(default_factory=set)
    finished_read_at: int | None = None
    # "<host id> <mount point>" -> the low-disk warning last given for it.
    disk_warnings: dict[str, DiskWarning] = field(default_factory=dict)


@dataclass
class DiskWarning:
    """How bad a host filesystem was when last warned about (1 low, 2 critical), since when."""

    level: int
    since: float


@dataclass
class MidTurn:
    marks: dict[str, Any]
    since: float
    reported: bool = False


@dataclass
class SessionStall:
    """A watched session seen mid-turn: its last own output and status, since when."""

    output: str | None
    status: str
    since: float
    reported: bool = False


@dataclass
class SessionView:
    id: str
    status: str
    activity_at: int
    position: int
    dead: bool
    oldest_pending_at: int | None
    agent_id: str | None = None
    # Why the session reports itself stuck on a tool call, or ``None``.
    stuck: str | None = None


def _state_path() -> Path:
    base = Path(os.environ.get("OMNIGENT_DATA_DIR") or "~/.omnigent").expanduser()
    return base / "reliability" / "ladders.json"


def _dump_ladders(state: dict[str, ProjectState]) -> dict[str, Any]:
    return {
        project_id: {
            "tickets": {
                ticket_id: asdict(ladder) for ticket_id, ladder in project.tickets.items()
            },
            "escalated": sorted(project.escalated),
            "ship_reminded": dict(project.ship_reminded),
            "memory_reviews": {
                role_id: asdict(review) for role_id, review in project.memory_reviews.items()
            },
            "failing_automations": sorted(project.failing_automations),
            "overdue_automations": sorted(project.overdue_automations),
            "triage_woken": sorted(project.triage_woken),
            "review_stage_warned": project.review_stage_warned,
            # Stall watches, so a stall spanning a restart is reported only once.
            "session_stalls": {
                session_id: asdict(stall) for session_id, stall in project.session_stalls.items()
            },
            "mid_turn": {
                ticket_id: {
                    "marks": {worker: list(mark) for worker, mark in entry.marks.items()},
                    "since": entry.since,
                    "reported": entry.reported,
                }
                for ticket_id, entry in project.mid_turn.items()
            },
            "stuck_waits": dict(project.stuck_waits),
            "disk_warnings": {
                key: asdict(warning) for key, warning in project.disk_warnings.items()
            },
        }
        for project_id, project in state.items()
        if project.tickets
        or project.escalated
        or project.ship_reminded
        or project.memory_reviews
        or project.failing_automations
        or project.overdue_automations
        or project.triage_woken
        or project.review_stage_warned
        or project.session_stalls
        or project.mid_turn
        or project.stuck_waits
        or project.disk_warnings
    }


def _read_ladders_file() -> dict[str, Any]:
    """The ladders in the local file, by project; empty if absent or unreadable."""
    try:
        raw = json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _load_ladders(now: float, saved: Mapping[str, Any] | None = None) -> dict[str, ProjectState]:
    """Ladders an earlier server process saved: *saved*, from the database, wins over the file.

    The file still fills in projects the database has no row for, as after an upgrade.
    """
    raw = {**_read_ladders_file(), **(saved or {})}
    loaded: dict[str, ProjectState] = {}
    for project_id, entry in raw.items():
        try:
            tickets = {
                str(ticket_id): TicketLadder(
                    step=int(ladder["step"]),
                    at=float(ladder["at"]),
                    ticket_mark=int(ladder["ticket_mark"]),
                    stalled_since=float(ladder["stalled_since"]),
                    worker_marks={str(k): int(v) for k, v in ladder["worker_marks"].items()},
                )
                for ticket_id, ladder in entry["tickets"].items()
            }
            escalated = {str(ticket_id) for ticket_id in entry["escalated"]}
            ship_reminded = {
                str(ticket_id): int(mark)
                for ticket_id, mark in (entry.get("ship_reminded") or {}).items()
            }
            memory_reviews = {
                str(role_id): RoleReview(
                    at=float(review["at"]),
                    activity_at=int(review["activity_at"]),
                    settled=bool(review.get("settled", True)),
                    # Saved before positions were kept: given a baseline on the next pass.
                    position=int(review.get("position", memory_review.NEEDS_BASELINE)),
                    seen_at=float(review.get("seen_at", review["at"])),
                )
                for role_id, review in (entry.get("memory_reviews") or {}).items()
            }
            failing_automations = {
                str(task_id) for task_id in entry.get("failing_automations") or []
            }
            overdue_automations = {
                str(task_id) for task_id in entry.get("overdue_automations") or []
            }
            triage_woken = {str(ticket_id) for ticket_id in entry.get("triage_woken") or []}
            review_stage_warned = entry.get("review_stage_warned") is True
            session_stalls = {
                str(session_id): SessionStall(
                    output=None if stall["output"] is None else str(stall["output"]),
                    status=str(stall["status"]),
                    since=float(stall["since"]),
                    reported=stall.get("reported") is True,
                )
                for session_id, stall in (entry.get("session_stalls") or {}).items()
            }
            mid_turn = {
                str(ticket_id): MidTurn(
                    marks={str(worker): tuple(mark) for worker, mark in watch["marks"].items()},
                    since=float(watch["since"]),
                    reported=watch.get("reported") is True,
                )
                for ticket_id, watch in (entry.get("mid_turn") or {}).items()
            }
            stuck_waits = {
                str(ticket_id): str(session_id)
                for ticket_id, session_id in (entry.get("stuck_waits") or {}).items()
            }
            disk_warnings = {
                str(key): DiskWarning(level=int(warning["level"]), since=float(warning["since"]))
                for key, warning in (entry.get("disk_warnings") or {}).items()
            }
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        loaded[str(project_id)] = ProjectState(
            tickets=tickets,
            escalated=escalated & set(tickets),
            started_at=now,
            ship_reminded=ship_reminded,
            memory_reviews=memory_reviews,
            failing_automations=failing_automations,
            overdue_automations=overdue_automations,
            triage_woken=triage_woken,
            review_stage_warned=review_stage_warned,
            session_stalls=session_stalls,
            mid_turn=mid_turn,
            stuck_waits=stuck_waits,
            disk_warnings=disk_warnings,
        )
    return loaded


_KEEP_HOST_RUNNING = (
    "to keep it running across reboots, run `omni host enable` on that machine "
    "(and `loginctl enable-linger` on Linux)"
)
# What a failed automation run's error code means for the person fixing it.
_AUTOMATION_FAILURE_REASONS = {
    "host_offline": "its host was offline when it was due. If the host is online now, the "
    f"next run should go through; otherwise start the host, and {_KEEP_HOST_RUNNING}",
    "no_online_host": "none of the owner's hosts was online when it was due. Start one",
    "host_not_found": "its pinned host no longer exists. Pick another host for it",
}
# The same codes for a run that waited a few minutes for a host to reconnect first.
_WAITED_FAILURE_REASONS = {
    "host_offline": "its host stayed offline through the few minutes the run waited for it "
    f"to reconnect. Start the host; {_KEEP_HOST_RUNNING}",
    "no_online_host": "none of the owner's hosts came online within the few minutes the run "
    "waited for one. Start one",
}
# A failure that ended this long before the check began watching its project was seen by
# an earlier server process. The reported ones are kept in a local file, which a server
# with ephemeral disk (such as a hosted app) loses on every restart.
_UNSEEN_FAILURE_WINDOW_S = 10 * 60


def automation_failure_reason(error_code: str | None, *, waited: bool = False) -> str:
    """A plain sentence for why an automation run failed, from its error code."""
    if waited and error_code in _WAITED_FAILURE_REASONS:
        return _WAITED_FAILURE_REASONS[error_code]
    if error_code in _AUTOMATION_FAILURE_REASONS:
        return _AUTOMATION_FAILURE_REASONS[error_code]
    return f"it failed to start ({error_code})" if error_code else "it failed"


async def _latest_run(store: Any, task_id: str) -> Any | None:
    """A task's newest run, or ``None`` when it has none or the read fails."""
    try:
        runs, _cursor = await asyncio.to_thread(store.list_runs, task_id, limit=1)
    except Exception:
        _logger.warning("Could not read the latest run of automation %s", task_id, exc_info=True)
        return None
    return runs[0] if runs else None


def _run_ended(run: Any | None) -> float:
    """When a run ended; unknown counts as now, so its failure is still reported."""
    when = None
    if run is not None:
        when = run.finished_at or run.fired_at or run.scheduled_at
    return float(when) if when else math.inf


class ReliabilityLoop:
    """One per server process; :meth:`check_all` is safe to call directly in tests."""

    def __init__(self, app: Any) -> None:
        self.app = app
        # What the database holds for each project, as last read or written; None when
        # the server's store can't keep it, so only the local file does.
        self._saved_rows: dict[str, Any] | None = self._read_saved_rows()
        self.state: dict[str, ProjectState] = _load_ladders(time.time(), self._saved_rows)
        self._saved_file: dict[str, Any] = _read_ladders_file()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        # Every automation filed in a project, grouped by project, read once per pass.
        self._pass_automations: dict[str, dict[str, Any]] | None = None
        # When each project's old sessions were last swept; a restart sweeps again.
        self._retention_swept: dict[str, float] = {}

    # -- plumbing ----------------------------------------------------------

    @property
    def _notifications(self) -> Any:
        return getattr(self.app.state, "project_ticket_notifications", None)

    def start(self) -> None:
        async def run() -> None:
            while True:
                await asyncio.sleep(_CHECK_SECONDS)
                try:
                    await self.check_all()
                except Exception:
                    _logger.exception("Reliability check failed")

        self._task = asyncio.create_task(run(), name="project-reliability-loop")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def check_all(self, now: float | None = None) -> None:
        notifications = self._notifications
        if notifications is None or not _ENABLED:
            return
        async with self._lock:
            projects = await asyncio.to_thread(notifications.projects.list_main_sessions)
            self._pass_automations = await self._automations_by_project()
            for project_id, user_id, _main in projects:
                try:
                    await self.check_project(project_id, user_id, now=now)
                except Exception:
                    _logger.exception("Reliability check failed for project %s", project_id)
            self._pass_automations = None
            # Deleted projects, or ones without an orchestrator, keep no ladders.
            listed = {str(project_id) for project_id, _user, _main in projects}
            for project_id in set(self.state) - listed:
                self.state.pop(project_id, None)
            await self._save()

    def _read_saved_rows(self) -> dict[str, Any] | None:
        """Each project's state saved in the database; None if the store can't keep it."""
        store = getattr(self._notifications, "projects", None)
        if store is None:
            return None
        try:
            texts = store.list_reliability_states()
        except (AttributeError, NotImplementedError):
            return None
        except Exception:
            # Writing every project again on the next pass repairs the rows.
            _logger.warning("Reliability: could not read saved state", exc_info=True)
            return {}
        rows: dict[str, Any] = {}
        for project_id, text in texts.items():
            try:
                entry = json.loads(text)
            except ValueError:
                continue
            if isinstance(entry, dict):
                rows[project_id] = entry
        return rows

    async def _save(self) -> None:
        """Save the ladders that changed, so a restart resumes mid-cycle.

        The database is what a restart reads. The local file is still written, so an
        older server that only reads the file resumes after a rollback.
        """
        dumped = _dump_ladders(self.state)
        await self._save_rows(dumped)
        if dumped == self._saved_file:
            return
        path = _state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(dumped))
            os.replace(temporary, path)
        except OSError:
            _logger.warning("Reliability: could not save ticket ladders", exc_info=True)
            return
        self._saved_file = dumped

    async def _save_rows(self, dumped: dict[str, Any]) -> None:
        """Write the projects whose state changed to the database, and drop emptied ones."""
        saved = self._saved_rows
        if saved is None:
            return
        changed = {
            project_id: entry
            for project_id, entry in dumped.items()
            if saved.get(project_id) != entry
        }
        removed = [project_id for project_id in saved if project_id not in dumped]
        if not changed and not removed:
            return
        texts = {
            project_id: json.dumps(entry, sort_keys=True) for project_id, entry in changed.items()
        }
        try:
            await asyncio.to_thread(
                self._notifications.projects.save_reliability_states,
                texts,
                removed,
                now=int(time.time()),
            )
        except (AttributeError, NotImplementedError):
            self._saved_rows = None
            return
        except Exception:
            # Unchanged here, so the next pass writes them again.
            _logger.warning("Reliability: could not save state to the database", exc_info=True)
            return
        for project_id in removed:
            saved.pop(project_id, None)
        saved.update(changed)

    async def _session(self, session_id: str) -> SessionView | None:
        from omnigent.server.routes._sessions.common import _session_status_cache
        from omnigent.server.routes._sessions.orchestration import _session_is_starting
        from omnigent.server.startup_inputs import STARTUP_LABEL

        conversations = self._notifications.inputs.conversations
        conv = await asyncio.to_thread(conversations.get_conversation, session_id)
        if conv is None or conv.archived:
            return None
        status = _session_status_cache.get(conv.id, conv.live_status) or "idle"
        if _session_is_starting(conv.id):
            status = "running"
        pending = await asyncio.to_thread(conversations.list_pending_inputs, conv.id)
        waiting = [item.created_at for item in pending if item.status == "in_progress"]
        return SessionView(
            id=conv.id,
            status=status,
            activity_at=int(conv.updated_at or 0),
            position=int(conv.next_position or 0),
            dead=status == "failed" or conv.labels.get(STARTUP_LABEL) == "failed",
            oldest_pending_at=min(waiting) if waiting else None,
            agent_id=conv.agent_id,
            stuck=conv.labels.get(STUCK_LABEL) or None,
        )

    async def _own_output(self, session_id: str) -> str | None:
        """The id of the session's newest item of its own making, or ``None`` if none is recent.

        Messages people or other sessions send it, delivered or still queued, are left
        out, so incoming mail doesn't make a stuck session look busy.
        """
        from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

        conversations = self._notifications.inputs.conversations
        page = await asyncio.to_thread(
            conversations.list_items, session_id, limit=_OUTPUT_SCAN_ITEMS, order="desc"
        )
        for item in page.data:
            if item.response_id == PENDING_INPUT_RESPONSE_ID:
                continue
            if item.type == "message" and getattr(item.data, "role", None) == "user":
                continue
            return item.id
        return None

    async def _send(self, session_id: str, text: str, user_id: str | None) -> None:
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.system_turns import system_turn

        # The loop's turns are the server's, not the owner's, though they carry the owner.
        text = system_turn(text, NOTE_PREFIX, own_headers=(memory_review.PREFIX, "Branch merge"))
        inputs = self._notifications.inputs
        await inputs.enqueue(
            session_id,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            ),
            user_id=user_id,
            headers=Headers(),
            first=False,
        )
        await inputs.deliver_pending(self.app, session_id)

    async def _note(
        self,
        project: Any,
        ticket_id: str,
        text: str,
        *,
        audience: Literal["agents", "human"] = "agents",
    ) -> int:
        """Record *text* on the ticket, an agent note by default; return its ``updated_at``."""
        result = await asyncio.to_thread(
            self._notifications.tickets.comment,
            project.id,
            ticket_id,
            CommentOnTicket(text=f"{NOTE_PREFIX}: {text}"[:2000], audience=audience),
            _loop_actor(project),
        )
        # The returned row predates the write's own updated_at stamp.
        return max(int(result.get("updated_at") or 0), int(time.time()))

    async def _restart(self, session_id: str, user_id: str | None) -> bool:
        """Replace the session's runner once it is idle (the Reload tools path)."""
        from omnigent.server.project_orchestrator_rollover import _owner_request
        from omnigent.server.routes._sessions import tool_reload

        conversations = self._notifications.inputs.conversations
        conv = await asyncio.to_thread(conversations.get_conversation, session_id)
        if conv is None:
            return False
        if tool_reload.tool_reload_pending(session_id):
            return True
        try:
            await tool_reload.require_reloadable(conv, conversations)
        except Exception:  # noqa: BLE001 — not restartable here; the ladder moves on
            return False
        tool_reload.schedule_tool_reload(
            _owner_request(self.app, uuid.uuid4().hex),
            session_id,
            user_id=user_id,
            conversation_store=conversations,
            runner_router=getattr(self.app.state, "runner_router", None),
            permission_store=getattr(self.app.state, "permission_store", None),
        )
        return True

    # -- per project -------------------------------------------------------

    async def check_project(
        self, project_id: str, user_id: str | None, *, now: float | None
    ) -> None:
        try:
            await self._check_project(project_id, user_id, now=now)
        finally:
            await self._save()

    async def _check_project(
        self, project_id: str, user_id: str | None, *, now: float | None
    ) -> None:
        now = time.time() if now is None else now
        notifications = self._notifications
        project = await asyncio.to_thread(notifications.projects.get, project_id, user_id=user_id)
        if project is None:
            self.state.pop(project_id, None)
            return
        config = settings(project.config)
        state = self.state.setdefault(project.id, ProjectState(started_at=now))
        await self._check_memory_reviews(project, state, now)
        # Not a nudge about stalled work, so it runs even where those are turned off.
        await self._check_automations(project, state, now)
        await self._check_review_stage(project, state)
        await self._retire_branches(project, now)
        await self._sweep_sessions(project, now)
        # A filling disk breaks every session on the host, so it's reported even with nudges off.
        await self._check_disk(project, state, now)
        if not config.enabled:
            state.tickets.clear()
            state.escalated.clear()
            return
        lead_ok = await self._check_lead(project, state, config, now)
        stages = await board_stages(notifications.tickets, project)
        if len(stages) < 2:
            return
        await self._check_untriaged(project, state, stages[0]["name"], now)
        working_ids = working_stage_ids(stages)
        working = {stage["id"]: stage["name"] for stage in stages if stage["id"] in working_ids}
        ship_stage = ship_stage_id(stages, project.config)
        identities = await project_identities(self.app, project)
        stuck = await self._check_session_stalls(project, state, config, now, identities)
        waits_on = _waited_roles(stages, project.config)
        excluded = await router_session_ids(self.app, project)
        # Later stages first, so a capped read keeps the work nearest to shipping.
        board = await tickets_in_stages(
            notifications.tickets, project, working_ids[::-1], cap=_BOARD_TICKETS_MAX
        )
        if board.truncated and not state.board_truncated:
            _logger.warning(
                "Reliability: project %s has more than %d unfinished tickets; "
                "each pass checks only %d of them",
                project.id,
                _BOARD_TICKETS_MAX,
                _BOARD_TICKETS_MAX,
            )
        state.board_truncated = board.truncated
        seen: set[str] = set()
        for ticket in board.rows:
            # A ticket that moved stage between two page reads is listed twice.
            if ticket.get("stage_id") not in working or ticket["id"] in seen:
                continue
            seen.add(ticket["id"])
            if await self._check_wait(project, state, config, ticket, now):
                continue
            if ticket["stage_id"] in config.unwatched_stages or ticket["stage_id"] == ship_stage:
                # A `waiting` wake-up still fires above; no stall ladder or owner-wait park.
                state.tickets.pop(ticket["id"], None)
                state.escalated.discard(ticket["id"])
                state.owner_waits.pop(ticket["id"], None)
                if ticket["stage_id"] == ship_stage:
                    await self._check_ship_wait(
                        project, state, config, ticket, working[ticket["stage_id"]], now
                    )
                continue
            if await self._check_owner_wait(project, state, config, ticket, excluded, now):
                continue
            if await self._note_stuck_wait(project, state, ticket, stuck, waits_on):
                continue
            await self._check_ticket(
                project, state, config, ticket, working[ticket["stage_id"]], excluded, now
            )
        finished = await self._check_finished_waits(project, state, config, stages, now)
        for ticket_id in set(state.owner_waits) - seen:
            state.owner_waits.pop(ticket_id, None)
        for ticket_id in set(state.parks) - seen:
            state.parks.pop(ticket_id, None)
        for ticket_id in set(state.mid_turn) - seen:
            state.mid_turn.pop(ticket_id, None)
        for ticket_id in set(state.waits) - seen - finished:
            state.waits.pop(ticket_id, None)
        for ticket_id in set(state.stuck_waits) - seen:
            state.stuck_waits.pop(ticket_id, None)
        for ticket_id in set(state.ship_reminded) - seen:
            state.ship_reminded.pop(ticket_id, None)
        for ticket_id in set(state.tickets) - seen:
            state.tickets.pop(ticket_id, None)
            state.escalated.discard(ticket_id)
        await self._maybe_review(project, state, config, lead_ok, now)

    async def _workers(
        self, project: Any, ticket_id: str, excluded: set[Any]
    ) -> list[SessionView]:
        linked = await asyncio.to_thread(
            self._notifications.tickets.sessions,
            project.id,
            ticket_id,
            user_id=project.user_id,
            limit=20,
        )
        views = []
        for entry in linked.get("data", []):
            if entry["session_id"] in excluded:
                continue
            view = await self._session(entry["session_id"])
            if view is not None:
                views.append(view)
        return views

    async def _check_ticket(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        ticket: dict[str, Any],
        stage_name: str,
        excluded: set[Any],
        now: float,
    ) -> None:
        ticket_id = ticket["id"]
        ladder = state.tickets.get(ticket_id)
        updated = int(ticket.get("updated_at") or 0)
        workers = await self._workers(project, ticket_id, excluded)
        running = [w for w in workers if w.status in _MID_TURN]
        # Only ticket activity counts as progress: a worker that just replies to a
        # nudge without moving the ticket still escalates.
        if ladder is not None and updated > ladder.ticket_mark:
            state.tickets.pop(ticket_id, None)
            state.escalated.discard(ticket_id)
            return
        if running:
            await self._check_mid_turn(project, state, config, ticket, stage_name, running, now)
            return
        state.mid_turn.pop(ticket_id, None)
        replied = ladder is not None and any(
            w.position > ladder.worker_marks.get(w.id, w.position) for w in workers
        )
        if ladder is None:
            last = max([updated, *(w.activity_at for w in workers)])
            idle_s = now - last
            if idle_s < config.threshold(ticket["stage_id"]):
                return
            ladder = TicketLadder(stalled_since=last)
            state.tickets[ticket_id] = ladder
        elif now - ladder.at < config.step_s:
            return
        minutes = int((now - ladder.stalled_since) // 60)
        title = (ticket.get("title") or "")[:80]
        implied = await self._implied_owner_wait(project, ticket_id, excluded)
        if implied is not None and (implied[0] == "ask" or ladder.step >= NUDGE):
            await self._park(project, state, ticket, implied, minutes)
            return
        alive = [w for w in workers if not w.dead]
        dead = [w for w in workers if w.dead]
        next_step = ladder.step + 1
        if next_step == NUDGE and not alive:
            next_step = RESTART if dead else ESCALATE
        if next_step == RESTART and (not workers or replied):
            # Nothing to restart, or the worker is alive and answered.
            next_step = ESCALATE
        if next_step == PARK or (next_step == ESCALATE and ticket_id in state.escalated):
            # One full cycle went unanswered: hand the decision to the owner, once.
            await self._park(project, state, ticket, None, minutes)
            return
        text = f"no progress for {minutes} min"
        if next_step == NUDGE:
            addressed = (
                " Your latest ticket comment is addressed to the owner."
                if implied is not None
                else ""
            )
            for worker in alive:
                await self._send(
                    worker.id,
                    f'[{NOTE_PREFIX}] Ticket {ticket_id} ("{title}") has had no activity for '
                    f"{minutes} min while you were idle.{addressed} If you're waiting on the "
                    "owner, add the `needs-human` label and post the exact question as a "
                    "human-audience ticket comment; the checks then stop. If you're still on "
                    "it, continue; if you're blocked or done, update the ticket and send your "
                    "coordinator a handoff now.",
                    project.user_id,
                )
            text = f"no activity for {minutes} min in {stage_name}; nudged " + ", ".join(
                f"`{w.id[:8]}`" for w in alive
            )
        elif next_step == RESTART:
            restarted = [w for w in workers if await self._restart(w.id, project.user_id)]
            for worker in restarted:
                await self._send(
                    worker.id,
                    f"[{NOTE_PREFIX}] Your session was restarted because ticket {ticket_id} "
                    f"stalled for {minutes} min. Continue the work, or update the ticket and "
                    "hand off to your coordinator.",
                    project.user_id,
                )
            if not restarted:
                next_step = ESCALATE
            text = f"still no activity after {minutes} min; restarted " + (
                ", ".join(f"`{w.id[:8]}`" for w in restarted) or "nothing"
            )
        if next_step == ESCALATE:
            router = await router_session_id(self.app, project)
            if router is None:
                await self._park(project, state, ticket, None, minutes)
                return
            summary = (
                f'[{NOTE_PREFIX}] Ticket {ticket_id} ("{title}", {stage_name}) has made no '
                f"progress for {minutes} min. Workers: "
                + (
                    ", ".join(f"{w.id[:8]} {'dead' if w.dead else w.status}" for w in workers)
                    or "none linked"
                )
                + (
                    "; a worker replied to the nudge but the ticket didn't move."
                    if replied
                    else "; the loop already nudged or restarted them."
                    if ladder.step
                    else "."
                )
                + " Please check it and decide the next step."
            )
            await self._send(router, summary, project.user_id)
            state.escalated.add(ticket_id)
            text = f"no progress for {minutes} min; escalated to the router `{router[:8]}`"
        ladder.step = next_step
        ladder.at = now
        ladder.ticket_mark = await self._note(project, ticket_id, f"step {next_step}/3, {text}.")
        for worker in workers:
            refreshed = await self._session(worker.id)
            ladder.worker_marks[worker.id] = refreshed.position if refreshed else worker.position

    async def _check_mid_turn(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        ticket: dict[str, Any],
        stage_name: str,
        running: list[SessionView],
        now: float,
    ) -> None:
        """Tell the router, once, when running workers have shown no output for a long time.

        A worker blocked inside one long command, or on something it can't reach, stays
        "running" with no new transcript items; it gets no nudge, since that would only
        queue behind the stuck turn.
        """
        ticket_id = ticket["id"]
        # Queued messages aren't the worker's output, so only its own items count.
        marks = {w.id: (w.status, await self._own_output(w.id)) for w in running}
        entry = state.mid_turn.get(ticket_id)
        if entry is None or entry.marks != marks:
            state.mid_turn[ticket_id] = MidTurn(marks=marks, since=now)
            return
        quiet_since = max(entry.since, float(ticket.get("updated_at") or 0))
        if entry.reported or now - quiet_since < config.threshold(ticket["stage_id"]):
            return
        entry.reported = True
        minutes = int((now - quiet_since) // 60)
        workers = ", ".join(f"`{worker.id[:8]}`" for worker in running)
        router = await router_session_id(self.app, project)
        if router is not None:
            title = (ticket.get("title") or "")[:80]
            await self._send(
                router,
                f'[{NOTE_PREFIX}] Ticket {ticket_id} ("{title}", {stage_name}): worker '
                f"{workers} has been mid-turn for {minutes} min with no new output and no "
                "ticket activity. It may be stuck in a long-running command or waiting on "
                "something it can't reach. Check its session and interrupt or message it if "
                "it's stuck.",
                project.user_id,
            )
        await self._note(
            project,
            ticket_id,
            f"worker {workers} has been running for {minutes} min with no new output; "
            + (f"told the router `{router[:8]}`." if router else "no router to tell."),
        )

    async def _check_session_stalls(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        now: float,
        identities: list[Any],
    ) -> dict[str, tuple[str, str]]:
        """Tell the owner, once per stall, when the router or a role is stuck mid-turn.

        The router can't nudge itself, so its stall goes to the owner. A role's also
        goes to the router, unless a ticket's worker check already told it.

        :returns: Stuck roles by casefolded name: ``(session id, why)``.
        """
        stuck: dict[str, tuple[str, str]] = {}
        choice = await project_router(self.app, project, identities)
        watched: dict[str, str] = {}
        if choice.session_id:
            watched[choice.session_id] = "The Lead" if choice.is_lead else choice.name
        for identity in identities:
            if identity.active_session_id and identity.active_session_id not in watched:
                watched[identity.active_session_id] = identity.name
        for session_id in set(state.session_stalls) - set(watched):
            state.session_stalls.pop(session_id, None)
        for session_id, name in watched.items():
            view = await self._session(session_id)
            if view is None or view.status not in _MID_TURN:
                state.session_stalls.pop(session_id, None)
                continue
            # A stale label on a session no longer running mustn't hold its tickets.
            labelled = bool(view.stuck) and view.status == "running"
            if labelled:
                stuck[name.casefold()] = (session_id, f"stuck on {view.stuck}")
            output = await self._own_output(session_id)
            entry = state.session_stalls.get(session_id)
            moved = entry is None or view.status != entry.status
            if entry is not None and output is not None and output != entry.output:
                moved = True
            if moved:
                state.session_stalls[session_id] = SessionStall(
                    output=output, status=view.status, since=now
                )
                continue
            if entry is None or now - entry.since < config.stall_s:
                continue
            minutes = int((now - entry.since) // 60)
            stuck.setdefault(
                name.casefold(),
                (session_id, f"mid-turn for {minutes} min with no output of its own"),
            )
            if entry.reported:
                continue
            entry.reported = True
            is_router = session_id == choice.session_id
            await self._tell_owner_stalled(project, view, name, minutes, entry.since)
            told_by_ticket = any(
                session_id in stall.marks and stall.reported for stall in state.mid_turn.values()
            )
            # A session marked stuck on a tool call was already reported to the router.
            if not is_router and choice.session_id and not told_by_ticket and not labelled:
                await self._send(
                    choice.session_id,
                    f"[{NOTE_PREFIX}] {name}'s session `{session_id[:8]}` has been mid-turn for "
                    f"{minutes} min with no output of its own. It may be stuck on a terminal "
                    "prompt or a command waiting on input. Check its session and interrupt or "
                    "message it if it's stuck. The owner was told too.",
                    project.user_id,
                )
            _logger.info(
                "Reliability: project %s: %s's session %s has been mid-turn for %d min "
                "with no output",
                project.id,
                name,
                session_id,
                minutes,
            )
        return stuck

    async def _note_stuck_wait(
        self,
        project: Any,
        state: ProjectState,
        ticket: dict[str, Any],
        stuck: dict[str, tuple[str, str]],
        waits_on: dict[str, str],
    ) -> bool:
        """Say once that a ticket waits on a stuck role; return whether it does.

        Such a ticket isn't waiting on the owner, so it gets no ladder or park.
        """
        ticket_id = ticket["id"]
        names = [
            label.get("value") or ""
            for label in ticket.get("labels") or []
            if isinstance(label, dict) and label.get("key") == "assignee"
        ]
        if ticket.get("stage_id") in waits_on:
            names.append(waits_on[ticket["stage_id"]])
        found = next(
            ((name, stuck[name.casefold()]) for name in names if name.casefold() in stuck), None
        )
        if found is None:
            state.stuck_waits.pop(ticket_id, None)
            return False
        name, (session_id, why) = found
        state.tickets.pop(ticket_id, None)
        state.escalated.discard(ticket_id)
        if state.stuck_waits.get(ticket_id) != session_id:
            state.stuck_waits[ticket_id] = session_id
            await self._note(
                project,
                ticket_id,
                f"this ticket is waiting on {name}, whose session `{session_id[:8]}` is {why}. "
                "It isn't waiting on the owner; the stuck session was reported.",
            )
        return True

    async def _tell_owner_stalled(
        self, project: Any, view: SessionView, name: str, minutes: int, since: float
    ) -> None:
        """Put a stalled-session notice in the project owner's Inbox; best effort."""
        subject = name if name == "The Lead" else f"The {name} role"
        await self._post_owner_notice(
            project,
            view,
            title=f"{subject} in {project.name} may be stuck",
            body=(
                f"Its session has been mid-turn for {minutes} minutes with no output of its "
                "own. It may be waiting on a terminal prompt or a command reading input. Open "
                "the session to check, then answer the prompt or interrupt it."
            ),
            topic=f"stalled session {view.id} {int(since)}",
        )

    async def _post_owner_notice(
        self, project: Any, source: SessionView | None, *, title: str, body: str, topic: str
    ) -> None:
        """Put a notice in the project owner's Inbox, once per *topic*; best effort."""
        from omnigent.errors import OmnigentError
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.inbox_dedupe import DedupeInputs, normalize_topic, server_card_key
        from omnigent.stores.inbox_item_store import DuplicateInboxItemError, NewInboxItem

        store = getattr(self.app.state, "inbox_item_store", None)
        user_id = project.user_id or RESERVED_USER_LOCAL
        enabled = getattr(self.app.state, "inbox_items_enabled_for", None)
        if (
            store is None
            or source is None
            or source.agent_id is None
            or (enabled and not enabled(user_id))
        ):
            _logger.warning("Reliability: no Inbox to tell the owner: %s", title)
            return
        inputs = DedupeInputs(kind="info", primary_link=None, topic=normalize_topic(topic))
        item = NewInboxItem(
            user_id=user_id,
            source_session_id=source.id,
            agent_id=source.agent_id,
            kind="info",
            title=title,
            body_md=body,
            links=[],
            actions=[],
            media=[],
            primary_link=None,
            topic=inputs.topic,
            dedupe_key=server_card_key(inputs),
        )
        try:
            await asyncio.to_thread(store.create, item)
        except (DuplicateInboxItemError, OmnigentError):
            _logger.info("Reliability: owner notice not posted: %s", title)

    # -- host disk space -------------------------------------------------------

    async def _check_disk(self, project: Any, state: ProjectState, now: float) -> None:
        """Warn the owner and the Lead, once per level, when a host of the owner is low on disk.

        Reads only what the owner's hosts last reported over their tunnels: no DB reads.
        """
        from omnigent.server.auth import RESERVED_USER_LOCAL

        registry = getattr(self.app.state, "host_registry", None)
        if registry is None:
            return
        reports = registry.disk_reports(project.user_id or RESERVED_USER_LOCAL)
        for host_id, report in reports.items():
            if now - report.received_at > _DISK_REPORT_MAX_AGE_S:
                continue
            for volume in report.volumes:
                key = f"{host_id} {volume.path}"
                warned = state.disk_warnings.get(key)
                level = disk_level(volume.free_bytes, volume.total_bytes)
                if warned is not None and level == 0:
                    if volume.free_bytes >= _DISK_REARM_FACTOR * low_disk_line(volume.total_bytes):
                        state.disk_warnings.pop(key, None)
                    continue
                if level == 0 or (warned is not None and level <= warned.level):
                    continue
                # Every project of the owner sees the same report, so they share one notice.
                since = warned.since if warned is not None else report.received_at
                state.disk_warnings[key] = DiskWarning(level=level, since=since)
                await self._warn_low_disk(project, key, report.name, volume, level, since)

    async def _warn_low_disk(
        self,
        project: Any,
        key: str,
        host_name: str,
        volume: HostDiskVolume,
        level: int,
        since: float,
    ) -> None:
        free = format_size(volume.free_bytes)
        total = format_size(volume.total_bytes)
        percent = 100 * volume.free_bytes / volume.total_bytes
        where = f"`{volume.path}` on host {host_name}"
        space = f"{free} free of {total} ({percent:.0f}%)"
        router = await router_session_id(self.app, project)
        await self._post_owner_notice(
            project,
            await self._session(router) if router else None,
            title=(
                f"Disk almost full on host {host_name}"
                if level == DISK_CRITICAL
                else f"Disk space is low on host {host_name}"
            ),
            body=(
                f"{where} has {space}. When it fills, git writes and agent sessions on that "
                "host fail. Free space by removing finished worktrees, stopped containers or "
                f"old build caches. The Lead of {project.name} was told too."
            ),
            topic=f"low disk {key} {level} {int(since)}",
        )
        if router is not None:
            await self._send(
                router,
                f"[{NOTE_PREFIX}] {where} has only {space}. When it fills, every git write "
                "and session on that host fails. Remove this project's finished worktrees and "
                "stopped test containers, and ask its workers to do the same. Don't delete "
                "other projects' files. The owner was told too.",
                project.user_id,
            )
        _logger.warning(
            "Reliability: project %s: %s has %s", project.id, where.replace("`", ""), space
        )

    # -- waiting on the owner --------------------------------------------------

    async def _implied_owner_wait(
        self, project: Any, ticket_id: str, lead_sessions: set[Any]
    ) -> tuple[str, dict[str, Any]] | None:
        return implied_owner_wait(await self._events(project, ticket_id), lead_sessions)

    async def _events(self, project: Any, ticket_id: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        after = -1
        for _ in range(20):
            page = await asyncio.to_thread(
                self._notifications.tickets.events,
                project.id,
                ticket_id,
                user_id=project.user_id,
                after=after,
                limit=100,
            )
            events += page.get("data", [])
            if not page.get("has_more"):
                break
            after = page.get("last_position", after)
        return events

    async def _park(
        self,
        project: Any,
        state: ProjectState,
        ticket: dict[str, Any],
        implied: tuple[str, dict[str, Any]] | None,
        minutes: int,
    ) -> None:
        """Mark the ticket as blocked on the owner with ``needs-human``, once, and stop."""
        labels = [
            TicketLabel(key=label["key"], value=label.get("value"))
            for label in ticket.get("labels") or []
        ]
        await asyncio.to_thread(
            self._notifications.tickets.update,
            project.id,
            ticket["id"],
            UpdateTicket(labels=[*labels, TicketLabel(key="needs-human")]),
            _loop_actor(project),
        )
        if implied is None:
            why = (
                f"nothing has moved for {minutes} min, even after a reminder to the worker and "
                "a note to the orchestrator"
            )
        else:
            kind, event = implied
            asked = _when(float(event.get("created_at") or 0))
            why = (
                f"the worker's question to you from {asked} is still unanswered"
                if kind == "ask"
                else f"the worker's update to you from {asked} is still open and a reminder "
                "changed nothing"
            )
        await self._note(
            project,
            ticket["id"],
            f"this ticket is waiting on you: {why}. I marked it Needs response and stopped "
            "checking on it. Reply on the ticket or remove the label to restart it.",
            audience="human",
        )
        state.tickets.pop(ticket["id"], None)
        state.escalated.discard(ticket["id"])

    async def _check_owner_wait(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        ticket: dict[str, Any],
        lead_sessions: set[Any],
        now: float,
    ) -> bool:
        """Leave a ticket alone while it waits on the owner; remind the lead once, much later."""
        reason = owner_wait_reason(ticket)
        ticket_id = ticket["id"]
        if reason == "needs-human" and await self._unpark_if_moving(
            project, state, ticket, lead_sessions
        ):
            reason = None
        if reason is None:
            state.owner_waits.pop(ticket_id, None)
            state.parks.pop(ticket_id, None)
            return False
        state.tickets.pop(ticket_id, None)
        state.escalated.discard(ticket_id)
        since, reminded = state.owner_waits.get(ticket_id, (now, False))
        router = (
            await router_session_id(self.app, project)
            if not reminded and now - since >= config.owner_wait_s
            else None
        )
        if router:
            title = (ticket.get("title") or "")[:80]
            await self._send(
                router,
                f'[{NOTE_PREFIX}] Ticket {ticket_id} ("{title}") has been waiting on the owner '
                f"({reason}) for {int((now - since) // 3600)} h. If the ask is still open and "
                "clear, leave it; otherwise restate it or unblock the ticket.",
                project.user_id,
            )
            reminded = True
        state.owner_waits[ticket_id] = (since, reminded)
        return True

    async def _unpark_if_moving(
        self, project: Any, state: ProjectState, ticket: dict[str, Any], lead_sessions: set[Any]
    ) -> bool:
        """Clear a ``needs-human`` this loop added once the work moves again.

        A transient failure, such as a worker stuck on gateway errors, gets parked; when a
        session then updates the ticket, or a stalled worker runs again, the park is stale.
        Asks that an agent or person raised are never touched.
        """
        ticket_id = ticket["id"]
        updated = int(ticket.get("updated_at") or 0)
        cached = state.parks.get(ticket_id)
        if cached is not None and cached[0] == updated:
            park = cached[1]
        else:
            park = loop_park(await self._events(project, ticket_id), lead_sessions)
            state.parks[ticket_id] = (updated, park)
        if park is None or park.new_ask:
            return False
        why: str | None = None
        if park.progress is not None:
            why = "the work has moved on the ticket since"
        elif not park.asked:
            workers = await self._workers(project, ticket_id, lead_sessions)
            if any(
                not w.dead and (w.status in _MID_TURN or w.activity_at > park.at) for w in workers
            ):
                why = "its worker is active again"
        if why is None:
            return False
        labels = [
            TicketLabel(key=label["key"], value=label.get("value"))
            for label in ticket.get("labels") or []
            if label.get("key") != "needs-human"
        ]
        await asyncio.to_thread(
            self._notifications.tickets.update,
            project.id,
            ticket_id,
            UpdateTicket(labels=labels),
            _loop_actor(project),
        )
        await self._note(
            project,
            ticket_id,
            f"this ticket is moving again ({why}), so I removed the Needs response flag I "
            "added earlier. Nothing is waiting on you here.",
            audience="human",
        )
        return True

    # -- deliberate waits ----------------------------------------------------

    async def _wait_origin(
        self, project: Any, ticket_id: str, raw: str
    ) -> tuple[float | None, str | None]:
        """When and by which session the current ``waiting`` label was set."""
        tickets = self._notifications.tickets
        found: tuple[float | None, str | None] = (None, None)
        after = -1
        for _ in range(20):
            page = await asyncio.to_thread(
                tickets.events,
                project.id,
                ticket_id,
                user_id=project.user_id,
                after=after,
                limit=100,
                kind="updated",
            )
            for event in page.get("data", []):
                labels = ((event.get("payload") or {}).get("changes") or {}).get("labels")
                if isinstance(labels, list) and any(
                    isinstance(label, dict)
                    and label.get("key") == WAITING_LABEL
                    and (label.get("value") or "").strip() == raw
                    for label in labels
                ):
                    found = (float(event["created_at"]), event.get("session_id"))
            if not page.get("has_more"):
                break
            after = page.get("last_position", after)
        return found

    async def _clear_wait(self, project: Any, ticket: dict[str, Any], text: str) -> int:
        """Remove the ``waiting`` label, keep the others, and note why."""
        labels = [
            TicketLabel(key=label["key"], value=label.get("value"))
            for label in ticket.get("labels") or []
            if label.get("key") != WAITING_LABEL
        ]
        await asyncio.to_thread(
            self._notifications.tickets.update,
            project.id,
            ticket["id"],
            UpdateTicket(labels=labels),
            _loop_actor(project),
        )
        return await self._note(project, ticket["id"], text)

    async def _check_wait(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        ticket: dict[str, Any],
        now: float,
        *,
        finished: bool = False,
    ) -> bool:
        """Handle a ticket's deliberate wait; return whether the ticket was handled.

        A *finished* ticket has no ladder to resume, so its wake-up fires even when late.
        """
        ticket_id = ticket["id"]
        parsed = parse_wait(ticket)
        if parsed is None:
            state.waits.pop(ticket_id, None)
            return False
        raw, wake_at, note = parsed
        wait = state.waits.get(ticket_id)
        if wait is None or wait.raw != raw:
            set_at, setter = await self._wait_origin(project, ticket_id, raw)
            # Without a recorded set time, the max-wait clock starts when first seen.
            wait = Wait(raw=raw, wake_at=wake_at, note=note, set_at=set_at or now, setter=setter)
            state.waits[ticket_id] = wait
        # A waiting ticket is never nudged, restarted or escalated.
        state.tickets.pop(ticket_id, None)
        state.escalated.discard(ticket_id)
        title = (ticket.get("title") or "")[:80]
        if now < wake_at:
            started = wait.set_at if wait.set_at is not None else now
            if not wait.confirm_asked and now - started >= config.max_wait_s:
                wait.confirm_asked = True
                router = await router_session_id(self.app, project)
                if router:
                    await self._send(
                        router,
                        f'[{NOTE_PREFIX}] Ticket {ticket_id} ("{title}") has been waiting '
                        f"{int((now - started) // 3600)} h, until {_when(wake_at)}: {note}. "
                        "Please confirm the wait is still right, or change or remove its "
                        "`waiting` label.",
                        project.user_id,
                    )
                await self._note(
                    project, ticket_id, "the wait is past its maximum; asked the lead to confirm."
                )
            return True
        grace = config.threshold(ticket["stage_id"])
        if not finished and now >= wake_at + grace:
            # The wake-up was missed (server down, or it kept failing): resume the
            # normal ladder from the nudge, as if the ticket stalled at its wake time.
            mark = await self._clear_wait(
                project,
                ticket,
                f"the wake-up for {_when(wake_at)} ({note}) was missed; normal checks resume.",
            )
            state.waits.pop(ticket_id, None)
            state.tickets[ticket_id] = TicketLadder(stalled_since=wake_at, ticket_mark=mark)
            return True
        target, how = await self._wake_target(project, wait.setter)
        if target is None:
            return True
        await self._send(
            target,
            f'[Wake-up] Ticket {ticket_id} ("{title}"): you asked to wait until '
            f"{_when(wake_at)}" + (f": {note}" if note else "") + ". It's time: do the next "
            "step, or set a new `waiting` label if it isn't ready yet.",
            project.user_id,
        )
        await self._clear_wait(
            project, ticket, f"woke `{target[:8]}`{how} for: {note or 'the wait'}."
        )
        state.waits.pop(ticket_id, None)
        return True

    async def _check_finished_waits(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        stages: list[dict[str, Any]],
        now: float,
    ) -> set[str]:
        """Handle ``waiting`` labels on finished tickets; return the ones still waiting.

        The first pass reads the finished tickets once. Later passes read only those
        changed since, then the few that carry the label, so the cost of a pass doesn't
        grow with the board's finished work.
        """
        tickets = self._notifications.tickets
        end_ids = end_stage_ids(stages)
        read_at = int(time.time())
        since = state.finished_read_at
        changed = await tickets_in_stages(
            tickets,
            project,
            end_ids,
            cap=_FINISHED_TICKETS_MAX,
            updated_since=None if since is None else since - _FINISHED_READ_OVERLAP_S,
        )
        if changed.truncated:
            _logger.warning(
                "Reliability: project %s has more than %d finished tickets; "
                "`waiting` labels on the oldest are not read",
                project.id,
                _FINISHED_TICKETS_MAX,
            )
        state.finished_read_at = read_at
        state.finished_waits.update(
            ticket["id"] for ticket in changed.rows if parse_wait(ticket) is not None
        )
        if not state.finished_waits:
            return set()
        # Read them again together: a label or stage changes between passes.
        ids = sorted(state.finished_waits)[:TICKET_PAGE_MAX]
        page = await asyncio.to_thread(
            tickets.list, project.id, user_id=project.user_id, ticket_ids=ids, limit=len(ids)
        )
        current = {ticket["id"]: ticket for ticket in page.get("data", [])}
        for ticket_id in ids:
            ticket = current.get(ticket_id)
            if ticket is not None and ticket.get("stage_id") in end_ids:
                await self._check_wait(project, state, config, ticket, now, finished=True)
                if ticket_id in state.waits:
                    continue
            # Woken, its label removed, or moved back to unfinished work.
            state.finished_waits.discard(ticket_id)
        return set(state.finished_waits)

    async def _wake_target(self, project: Any, setter: str | None) -> tuple[str | None, str]:
        """The setter, restarted first if dead; the router when it's gone or unknown."""
        router = await router_session_id(self.app, project)
        if setter and setter != router:
            view = await self._session(setter)
            if view is not None:
                if view.dead and await self._restart(view.id, project.user_id):
                    return view.id, " (restarted first)"
                return view.id, ""
            return router, " (the router; the setter's session is gone)"
        return router, ""

    # -- the lead ------------------------------------------------------------

    async def _check_lead(
        self, project: Any, state: ProjectState, config: Settings, now: float
    ) -> bool:
        """Recover an unresponsive router; return whether it looks healthy.

        The Lead is restored, restarted, then rolled over; a persona router is
        restored or restarted (it has no rollover).
        """
        from omnigent.server import project_orchestrator_rollover as rollover
        from omnigent.server.project_main_session import main_session_state

        lead = state.lead
        if not (await project_router(self.app, project)).is_lead:
            return await self._check_persona_router(project, lead, config, now)
        if rollover.rollover_in_progress(project.id):
            return False
        conversations = self._notifications.inputs.conversations
        permissions = getattr(self.app.state, "permission_store", None)
        main_state = await main_session_state(project, conversations, permissions)
        if main_state in ("absent", "missing"):
            if now - lead.at < config.step_s and lead.step:
                return False
            try:
                new_id = await rollover.start_fresh_main_session(
                    self.app,
                    project,
                    user_id=project.user_id,
                    expected_main_session_id=project.main_session_id,
                    reason="reliability",
                )
                _logger.info("Reliability: restored project %s's lead as %s", project.id, new_id)
            except Exception:
                _logger.warning("Reliability: could not restore the lead", exc_info=True)
            lead.step, lead.at, lead.session_id = LEAD_RESTART, now, None
            return False
        if main_state != "active" or project.main_session_id is None:
            return False
        view = await self._session(project.main_session_id)
        if view is None:
            return False
        waiting = view.oldest_pending_at is not None and now - view.oldest_pending_at >= (
            config.lead_response_s
        )
        unresponsive = view.dead or (waiting and view.status not in _MID_TURN)
        if lead.session_id != view.id:
            lead.step, lead.session_id = 0, view.id
        if not unresponsive:
            lead.step = 0
            return True
        if lead.step and now - lead.at < config.step_s:
            return False
        reason = "failed" if view.dead else "not picking up queued messages"
        if lead.step < LEAD_RESTART and await self._restart(view.id, project.user_id):
            lead.step, lead.at = LEAD_RESTART, now
            await self._lead_note(project, state, f"the lead was {reason}; restarted it")
            return False
        if lead.step < LEAD_ROLLOVER:
            scheduled = rollover.schedule_rollover(
                rollover._owner_request(self.app, uuid.uuid4().hex),
                view.id,
                user_id=project.user_id,
                notes=(
                    "Started by the reliability loop because the previous orchestrator was "
                    f"{reason}. Re-check any tickets it escalated."
                ),
                reason=f"reliability: lead {reason}",
            )
            lead.step, lead.at = LEAD_ROLLOVER, now
            if scheduled:
                await self._lead_note(
                    project, state, f"the lead was still {reason}; rolled it over"
                )
        return False

    async def _check_persona_router(
        self, project: Any, lead: Any, config: Settings, now: float
    ) -> bool:
        """Restore a persona router's lost session, or restart a failed one."""
        if lead.step and now - lead.at < config.step_s:
            return False
        session_id = await router_session_id(self.app, project)
        view = await self._session(session_id) if session_id else None
        if view is None:
            lead.step, lead.at, lead.session_id = LEAD_RESTART, now, None
            return False
        if lead.session_id != view.id:
            lead.step, lead.session_id = 0, view.id
        waiting = view.oldest_pending_at is not None and now - view.oldest_pending_at >= (
            config.lead_response_s
        )
        if not (view.dead or (waiting and view.status not in _MID_TURN)):
            lead.step = 0
            return True
        if lead.step < LEAD_RESTART and await self._restart(view.id, project.user_id):
            lead.step, lead.at = LEAD_RESTART, now
            _logger.info("Reliability: restarted project %s's router %s", project.id, view.id)
        return False

    async def _lead_note(self, project: Any, state: ProjectState, text: str) -> None:
        """Record a lead recovery on the tickets that escalated to it."""
        _logger.info("Reliability: project %s: %s", project.id, text)
        for ticket_id in list(state.escalated):
            ladder = state.tickets.get(ticket_id)
            mark = await self._note(project, ticket_id, f"{text}; the escalation will be retried.")
            if ladder is not None:
                ladder.ticket_mark = mark
            # The recovered lead gets the escalation again on the next step.
            state.escalated.discard(ticket_id)
            if ladder is not None:
                ladder.step = RESTART

    # -- automations ---------------------------------------------------------

    async def _check_automations(self, project: Any, state: ProjectState, now: float) -> None:
        """Tell the Lead once when one of the project's automations fails or stops running.

        The owner's Inbox lists a failure only until a later run succeeds, and a run that
        never starts leaves nothing at all, while nobody may look. So the Lead hears once
        per failure streak, and once per spell of not running when expected: in one message
        when both turn up together.
        """
        from omnigent.server.project_automations import describe_gap, not_run_since

        store = getattr(self.app.state, "scheduled_task_store", None)
        if store is None:
            return
        grouped = self._pass_automations
        if grouped is None:
            grouped = await self._automations_by_project()
        tasks = grouped.get(project.id, {})
        if not tasks:
            state.failing_automations.clear()
            state.overdue_automations.clear()
            return
        ids = list(tasks)
        statuses = await asyncio.to_thread(store.list_latest_run_status_for_tasks, ids)
        reasons = await asyncio.to_thread(store.list_latest_run_error_codes_for_tasks, ids)
        failing = {task_id for task_id in ids if statuses.get(task_id) == "failed"}
        moment = datetime.fromtimestamp(now, UTC)
        # A failing task is announced as failing, never twice.
        quiet = {
            task_id: found
            for task_id in ids
            if task_id not in failing and (found := not_run_since(tasks[task_id], moment))
        }
        new_failing = sorted(failing - state.failing_automations)
        new_quiet = sorted(set(quiet) - state.overdue_automations)
        # A streak or spell that ended is forgotten; a new one counts as told once sent.
        state.failing_automations &= failing
        state.overdue_automations &= set(quiet)
        latest_runs = {task_id: await _latest_run(store, task_id) for task_id in new_failing}
        seen_before = {
            task_id
            for task_id, run in latest_runs.items()
            if _run_ended(run) < state.started_at - _UNSEEN_FAILURE_WINDOW_S
        }
        # An earlier server process already saw these, so they aren't news.
        state.failing_automations |= seen_before
        new_failing = [task_id for task_id in new_failing if task_id not in seen_before]
        if not new_failing and not new_quiet:
            return
        router = await router_session_id(self.app, project)
        if router is None:
            return
        sections: list[str] = []
        if new_failing:
            from omnigent.server.scheduled.fire import run_waited_for_host

            lines = [
                f'- "{tasks[task_id].name}" (`{task_id}`): '
                + automation_failure_reason(
                    reasons.get(task_id),
                    waited=run_waited_for_host(getattr(latest_runs[task_id], "error", None)),
                )
                for task_id in new_failing
            ]
            sections.append(
                "An automation in this project just failed to run, and its runs will keep "
                "failing until the cause is fixed; nobody may be watching them:\n"
                + "\n".join(lines)
            )
        if new_quiet:
            lines = []
            for task_id in new_quiet:
                since, gap = quiet[task_id]
                last = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%d %H:%M UTC")
                lines.append(
                    f'- "{tasks[task_id].name}" (`{task_id}`): '
                    f"hasn't run since {last}; it's due at least every {describe_gap(gap)}. "
                    "Check that its host is "
                    "online and that it isn't paused by mistake"
                )
            sections.append("Automations that haven't run when expected:\n" + "\n".join(lines))
        await self._send(
            router,
            f"[{NOTE_PREFIX}] "
            + "\n\n".join(sections)
            + "\nTell the owner what happened and what they need to do; don't retry it "
            "yourself unless they ask. You won't hear about this streak again.",
            project.user_id,
        )
        state.failing_automations |= set(new_failing)
        state.overdue_automations |= set(new_quiet)

    async def _retire_branches(self, project: Any, now: float) -> None:
        """Merge each finished branch back into its role, then retire it; see project_branches."""
        from omnigent.server import project_branches as branches
        from omnigent.server.project_memory import project_memory_enabled

        if not project_memory_enabled(self.app, project):
            # Branches are built on project memory; while it's off they're left alone.
            return
        conversations = self._notifications.inputs.conversations
        memory = getattr(self.app.state, "memory_store", None)
        identities = await asyncio.to_thread(
            self._notifications.projects.list_identities, project.id, user_id=project.user_id
        )
        roles = [
            (identity.id, identity.name, identity.active_session_id) for identity in identities
        ]
        if project.main_session_id:
            roles.append((ORCHESTRATOR_IDENTITY_ID, "Lead", project.main_session_id))
        idle_after = branches.idle_seconds(project.config)
        grace = branches.merge_grace_seconds(project.config)
        for role_id, role_name, main_id in roles:
            if not main_id:
                continue
            for branch in await asyncio.to_thread(branches.list_branches, conversations, main_id):
                if branch.retired:
                    continue
                state = None
                if memory is not None:
                    state = await asyncio.to_thread(
                        branches.merge_state, memory, project.id, role_id, branch.session_id
                    )
                step = branches.next_step(
                    branch, state, idle_after=idle_after, grace=grace, now=now
                )
                if step == branches.ASK_BRANCH:
                    await self._send(
                        branch.session_id,
                        branches.ask_branch_message(idle_after / 3600),
                        project.user_id,
                    )
                    await asyncio.to_thread(
                        conversations.set_labels,
                        branch.session_id,
                        {branches.BRANCH_PROMPTED_LABEL: str(int(now))},
                    )
                elif step == branches.SEND_DIFFERENCES:
                    await self._send_branch_differences(
                        project, role_id, role_name, main_id, branch, memory, now
                    )
                elif step == branches.RETIRE:
                    await self._retire_branch(project, role_id, branch, memory)

    async def _send_branch_differences(
        self,
        project: Any,
        role_id: str,
        role_name: str,
        main_id: str,
        branch: Any,
        memory: Any,
        now: float,
    ) -> None:
        """Give the main session the branch's differences to decide on, or decide "no changes"."""
        from omnigent.server import project_branches as branches

        conversations = self._notifications.inputs.conversations
        diff = await asyncio.to_thread(
            branches.branch_differences, memory, project.id, role_id, branch.session_id
        )
        if diff is None:
            await asyncio.to_thread(
                branches.record_no_changes, memory, project.id, role_id, branch.session_id
            )
            await self._retire_branch(project, role_id, branch, memory)
            return
        name = f"{role_name} · {branch.number:02d}"
        await self._send(
            main_id,
            branches.differences_message(name, branch.session_id, role_id, diff),
            project.user_id,
        )
        await asyncio.to_thread(
            conversations.set_labels,
            branch.session_id,
            {branches.BRANCH_FALLBACK_LABEL: str(int(now))},
        )

    async def _retire_branch(self, project: Any, role_id: str, branch: Any, memory: Any) -> None:
        """Archive a decided branch, delete its own memory, and mark it retired."""
        from omnigent.server import project_branches as branches
        from omnigent.server.routes._sessions.orchestration import _spawn_archive_stop

        conversations = self._notifications.inputs.conversations
        if not branch.archived:
            await asyncio.to_thread(
                conversations.update_conversation, branch.session_id, archived=True
            )
            _spawn_archive_stop(
                branch.session_id,
                conversations,
                getattr(self.app.state, "runner_router", None),
                getattr(self.app.state, "host_registry", None),
                host_store=getattr(self.app.state, "host_store", None),
                sandbox_config=getattr(self.app.state, "sandbox_config", None),
                host_session_recoverer=getattr(self.app.state, "host_session_recoverer", None),
            )
        deleted = 0
        if memory is not None:
            deleted = await asyncio.to_thread(
                branches.delete_branch_memory, memory, project.id, role_id, branch.session_id
            )
        await asyncio.to_thread(
            conversations.set_labels, branch.session_id, {branches.BRANCH_RETIRED_LABEL: "1"}
        )
        _logger.info(
            "Reliability: project %s: retired branch %s of %s (%d memory entries)",
            project.id,
            branch.session_id,
            role_id,
            deleted,
        )

    async def _sweep_sessions(self, project: Any, now: float) -> None:
        """Archive the project's old run sessions and old Leads; see session_retention."""
        from omnigent.server import session_retention

        last = self._retention_swept.get(project.id)
        if last is not None and now - last < session_retention.sweep_seconds():
            return
        self._retention_swept[project.id] = now
        retention = session_retention.for_app(self.app)
        if retention is None:
            return
        grouped = self._pass_automations
        if grouped is None:
            grouped = await self._automations_by_project()
        await retention.sweep(project, grouped.get(project.id, {}), now=now)

    async def _automations_by_project(self) -> dict[str, dict[str, Any]]:
        """Every automation filed in a project, whoever owns it: project id -> id -> task."""
        store = getattr(self.app.state, "scheduled_task_store", None)
        if store is None:
            return {}
        grouped: dict[str, dict[str, Any]] = {}
        for task in await asyncio.to_thread(store.list):
            if task.project_id:
                grouped.setdefault(task.project_id, {})[task.id] = task
        return grouped

    # -- memory review -------------------------------------------------------

    async def _check_memory_reviews(self, project: Any, state: ProjectState, now: float) -> None:
        """Ask each role whose finished work is new to review its memory; see the module."""
        from omnigent.server.project_memory import project_memory_enabled

        review = memory_review.review_settings(project.config)
        if not review.enabled or not project_memory_enabled(self.app, project):
            state.memory_reviews.clear()
            return
        identities = await asyncio.to_thread(
            self._notifications.projects.list_identities, project.id, user_id=project.user_id
        )
        roles = [(identity.id, identity.active_session_id) for identity in identities]
        if project.main_session_id:
            roles.append((ORCHESTRATOR_IDENTITY_ID, project.main_session_id))
        sent = 0
        for role_id, session_id in roles:
            view = await self._session(session_id) if session_id else None
            if view is None:
                state.memory_reviews.pop(role_id, None)
                continue
            last = state.memory_reviews.get(role_id)
            if last is None or last.position == memory_review.NEEDS_BASELINE:
                # Turning reviews on, a new role or a review saved before positions were
                # kept starts from here, not from old work.
                state.memory_reviews[role_id] = memory_review.baseline(
                    activity_at=view.activity_at, position=view.position, now=now
                )
                continue
            if not last.settled and view.status == "idle" and view.position > last.position:
                memory_review.settle(
                    last,
                    status=view.status,
                    activity_at=view.activity_at,
                    position=view.position,
                    new_turns=await self._new_work_turns_since(view.id, last.seen_at),
                )
            if sent >= memory_review.MAX_PER_PASS or not memory_review.review_due(
                last,
                review,
                status=view.status,
                activity_at=view.activity_at,
                position=view.position,
                now=now,
            ):
                continue
            if not await self._new_work_turns_since(view.id, last.seen_at):
                # Only the server's housekeeping notes since: nothing new to remember.
                memory_review.absorb_housekeeping(
                    last, activity_at=view.activity_at, position=view.position, now=now
                )
                continue
            await self._send(
                view.id, memory_review.review_message(last.at or None), project.user_id
            )
            state.memory_reviews[role_id] = RoleReview(
                at=now, activity_at=view.activity_at, position=view.position, seen_at=now
            )
            sent += 1

    async def _new_work_turns_since(self, session_id: str, since: float) -> int:
        """User turns *session_id* got after *since* that count as new work, up to 20.

        The server's housekeeping notes (a reliability check, the review prompt itself)
        don't count; a person's message, a ticket update or a sub-agent's result does.
        """
        from omnigent.server.system_turns import is_housekeeping_turn

        conversations = self._notifications.inputs.conversations
        page = await asyncio.to_thread(
            conversations.list_items, session_id, limit=20, order="desc", type="message"
        )
        # Item times are whole seconds, so a turn in the same second counts.
        floor, count, limit = int(since), 0, 20
        items = list(getattr(page, "data", page) or [])
        for item in items:
            if (getattr(item, "created_at", 0) or 0) < floor:
                return count
            if getattr(item.data, "role", None) != "user":
                continue
            text = "".join(
                block.get("text", "")
                for block in getattr(item.data, "content", None) or []
                if isinstance(block, dict)
            )
            count += not is_housekeeping_turn(text)
        # More turns than one page reaches back: assume one of the older ones was work.
        return max(count, 1) if len(items) >= limit else count

    # -- periodic review -----------------------------------------------------

    async def _check_ship_wait(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        ticket: dict[str, Any],
        stage_name: str,
        now: float,
    ) -> None:
        """Remind the Lead once when finished work has waited to ship for a long time."""
        updated = int(ticket.get("updated_at") or 0)
        if state.ship_reminded.get(ticket["id"]) == updated or now - updated < config.ship_wait_s:
            return
        router = await router_session_id(self.app, project)
        if router is None:
            return
        hours = int((now - updated) // 3600)
        title = (ticket.get("title") or "")[:80]
        await self._send(
            router,
            f'[{NOTE_PREFIX}] "{title}" (`{ticket["id"]}`) has waited in {stage_name} for '
            f"{hours} h. It looks finished and waiting to ship: push it, or move it back if work "
            "remains. Reply in one line.",
            project.user_id,
        )
        state.ship_reminded[ticket["id"]] = updated

    async def _check_review_stage(self, project: Any, state: ProjectState) -> None:
        """Tell the router once when the project's Reviewer has no stage to receive from."""
        identities = await project_identities(self.app, project)
        has_reviewer = any(
            identity.name.casefold() == REVIEWER_NAME.casefold() for identity in identities
        )
        missing = False
        if has_reviewer:
            board = await asyncio.to_thread(
                self._notifications.tickets.stages, project.id, user_id=project.user_id
            )
            missing = board.get("review_stage_id") is None
        if not missing:
            state.review_stage_warned = False
            return
        router = await router_session_id(self.app, project)
        if state.review_stage_warned or router is None:
            return
        await self._send(
            router,
            f"[{NOTE_PREFIX}] This project has a {REVIEWER_NAME}, but none of its stages "
            "hands tickets to it, so tickets moved to review never reach it. Pin the review "
            "stage: call sys_ticket_stages_update with the current stages and "
            "`pinned_review_stage_id` = that stage's ID, or ask the owner to pick it in the "
            "board's stage settings. Until then, relay reviews by hand.",
            project.user_id,
        )
        state.review_stage_warned = True

    async def _check_untriaged(
        self, project: Any, state: ProjectState, stage_name: str, now: float
    ) -> None:
        """Wake the router once about tickets people filed that nobody picked up in time."""
        wake_s = ticket_triage.wake_seconds()
        if wake_s <= 0:
            state.triage_woken.clear()
            return
        untriaged = await asyncio.to_thread(
            self._notifications.tickets.untriaged,
            project.id,
            user_id=project.user_id,
            before=int(now - wake_s),
        )
        # A ticket picked up and later left untriaged again gets a fresh wake.
        state.triage_woken &= {ticket["id"] for ticket in untriaged}
        fresh = [ticket for ticket in untriaged if ticket["id"] not in state.triage_woken]
        if not fresh:
            return
        router = await router_session_id(self.app, project)
        if router is None:
            return
        oldest_first = sorted(fresh, key=lambda ticket: int(ticket.get("created_at") or 0))
        await self._send(
            router,
            ticket_triage.wake_message(NOTE_PREFIX, oldest_first, stage_name, now),
            project.user_id,
        )
        state.triage_woken.update(ticket["id"] for ticket in fresh)

    async def _maybe_review(
        self,
        project: Any,
        state: ProjectState,
        config: Settings,
        lead_ok: bool,
        now: float,
    ) -> None:
        last = state.last_review_at or state.started_at
        if not lead_ok or now - last < config.review_s:
            return
        # Any ticket counts, finished ones included, so look only when a review is due.
        changed = await asyncio.to_thread(
            self._notifications.tickets.list,
            project.id,
            user_id=project.user_id,
            limit=1,
            updated_since=state.reviewed_mark + 1,
        )
        if not changed.get("data"):
            return
        router = await router_session_id(self.app, project)
        if router is None:
            return
        await self._send(
            router,
            f"[{NOTE_PREFIX}] Periodic review. Briefly check the board: does each open ticket's "
            "stage fit its work, is anything waiting on you (handoffs to land, verifications "
            "to arrange, final updates to write), and does the work still match what the "
            "owner asked? Fix clear drift; otherwise reply in one line.",
            project.user_id,
        )
        state.last_review_at, state.reviewed_mark = now, int(time.time())


def start(app: Any) -> ReliabilityLoop:
    loop = ReliabilityLoop(app)
    app.state.project_reliability = loop
    loop.start()
    return loop
