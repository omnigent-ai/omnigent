"""Project-private tickets, atomic edits/activity, and a bounded notification outbox."""

from __future__ import annotations

import builtins
import hashlib
import re
import threading
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from types import SimpleNamespace
from typing import Any, TypeVar, cast

from pydantic import ValidationError
from sqlalchemy import (
    CursorResult,
    and_,
    bindparam,
    case,
    delete,
    func,
    or_,
    select,
    union_all,
    update,
)
from sqlalchemy import event as orm_event
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import (
    SqlConversationMetadata,
    SqlProject,
    SqlProjectCommitLineStats,
    SqlProjectRoleWakeHold,
    SqlProjectShare,
    SqlProjectTicket,
    SqlProjectTicketCounter,
    SqlProjectTicketEvent,
    SqlProjectTicketLink,
    SqlProjectTicketRead,
    SqlProjectTicketSession,
    SqlProjectTicketStageMove,
    SqlProjectTicketStageMoveBuild,
    current_workspace_id,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities.project_ticket import (
    EVENT_CODES,
    INTAKE_REQUESTER_PREFIX,
    LEGACY_STATUS_CODES,
    NOTIFICATION_AWAITING_WORKER,
    NOTIFICATION_DIGEST,
    NOTIFICATION_ESCALATED,
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    NOTIFICATION_SKIPPED,
    NOTIFICATION_UNDELIVERABLE,
    REVIEW_CONFIG_KEY,
    STAGE_EDIT_TICKET_MAX,
    TICKET_OUTCOMES_CONFIG_KEY,
    TICKET_PAGE_MAX,
    CommentOnTicket,
    CreateTicket,
    MarkTicketSeen,
    TicketActor,
    TicketOutput,
    TicketStage,
    TicketStages,
    UpdateTicket,
    UpdateTicketStages,
    configured_review_stage,
    default_ticket_stages,
    end_stage_ids,
    parse_ticket_number,
    review_stage_id,
    ticket_number_ref,
    with_configured_outcomes,
    working_stage_ids,
)
from omnigent.entities.project_ticket_legacy import legacy_ticket_notes
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.product_approval import lists_user
from omnigent.server.project_status_cache import (
    STATUS_INPUTS,
    StatusInput,
    invalidate_after_commit,
)
from omnigent.server.single_flight import SharedBuilds
from omnigent.server.ticket_review import is_approval_label
from omnigent.stores.project_store.access import (
    accessible_project_ids,
    find_share,
    project_role,
    same_member,
    same_user_id,
)
from omnigent.stores.project_store.sqlalchemy_store import (
    _decode_config,
    _encode_config,
    _to_entity,
    may_edit_project_rules,
    router_session_id_for_row,
)
from omnigent.telemetry.surface import SIGN_OFF_CLIENTS
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

TICKET_ACTIVITY_SESSION_MAX = 100
STAGES_EDIT_REFUSAL = "Only the project owner or a product approver can change the board's stages"
TICKET_SUMMARY_SCAN_MAX = 1000
# People's create and edit events read for a sign-off audit; payloads are encrypted.
SIGN_OFF_SCAN_MAX = 5000
# The Inbox lists at most this many open needs-human asks per viewer.
HUMAN_REQUEST_MAX = 100
# A cc stays in the Inbox until read, for at most this long.
CC_WINDOW_SECONDS = 30 * 24 * 3600
# Person-authored comments read per project when looking for cc's.
CC_SCAN_MAX = 200
# Newest first-stage tickets a person filed read per project when looking for untriaged ones.
UNTRIAGED_SCAN_MAX = 200
# Outputs ride along with a comment, so only these kinds count as new activity.
NEW_COMMENT_KINDS = (EVENT_CODES["comment"], EVENT_CODES["execution"])
NEW_UPDATE_KINDS = (EVENT_CODES["created"], EVENT_CODES["updated"])
# A person's answer to an ask keeps its receipt, and an Inbox entry, for a day.
ANSWER_RECEIPT_SECONDS = 24 * 3600
# How many of a person's recent comments per ticket (and tickets per project) to check.
ANSWER_SCAN = 50
# How many of an ask raiser's newest comments to check for the question it asks.
ASK_QUESTION_SCAN = 20
# Open asks per prefetch query: one OR term each, kept under the databases' expression limits.
OPEN_ASK_READ_CHUNK = 200
# A card's latest comment reads only each ticket's newest comments, then clips it.
LATEST_COMMENT_SCAN = 10
LATEST_COMMENT_MAX_CHARS = 300
# Ticket search reads the board in batches, up to a bound per page, and each unmatched
# ticket's newest comments; see ``ProjectTicketStore.search``.
SEARCH_PAGE_DEFAULT = 20
SEARCH_BATCH = 100
SEARCH_SCAN_MAX = 1000
SEARCH_COMMENT_SCAN = 50
SEARCH_TERMS_MAX = 8
SEARCH_SNIPPET_CHARS = 160


def search_terms(query: str) -> builtins.list[str]:
    """The distinct case-folded words of a search, at most ``SEARCH_TERMS_MAX``."""
    terms: builtins.list[str] = []
    for word in query.split():
        term = word.casefold()
        if term not in terms:
            terms.append(term)
    return terms[:SEARCH_TERMS_MAX]


def search_snippet(text: str, term: str) -> str:
    """A one-line excerpt of *text* around the first *term*, clipped with ellipses."""
    flat = " ".join(text.split())
    at = flat.casefold().find(term)
    if at < 0 or len(flat) <= SEARCH_SNIPPET_CHARS:
        return flat[:SEARCH_SNIPPET_CHARS]
    start = max(0, at - SEARCH_SNIPPET_CHARS // 3)
    end = min(len(flat), start + SEARCH_SNIPPET_CHARS)
    start = max(0, end - SEARCH_SNIPPET_CHARS)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def _own_hit(row: SqlProjectTicket, term: str) -> tuple[str, str] | None:
    """The ticket's own field holding *term*, as ``(field, text)``, or None.

    A ticket reference such as ``t-412`` matches the ticket's number. The ID matches a
    prefix, so a pasted short ID finds its ticket; labels match on their keys and values.
    """
    number = parse_ticket_number(term)
    if number is not None and row.number == number:
        return "number", ticket_number_ref(number)
    labels = " ".join(
        f"{label.get('key', '')} {label.get('value') or ''}"
        for label in row.labels or []
        if isinstance(label, dict)
    )
    for name, text in (("title", row.title), ("description", row.description), ("label", labels)):
        if term in text.casefold():
            return name, text
    return ("id", row.id) if row.id.casefold().startswith(term) else None


def _ticket_match(row: SqlProjectTicket, terms: builtins.list[str]) -> dict[str, str] | None:
    """Where the first term hits the ticket's own fields, or None if any term is missing."""
    first = _own_hit(row, terms[0])
    if first is None or any(_own_hit(row, term) is None for term in terms[1:]):
        return None
    name, text = first
    snippet = "" if name in ("title", "number") else search_snippet(text, terms[0])
    return {"field": name, "snippet": snippet}


@dataclass(frozen=True)
class TicketActivitySessions:
    session_ids: list[str]
    has_more: bool


def _identifier(value: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError as exc:
        raise OmnigentError("Ticket or project not found", code=ErrorCode.NOT_FOUND) from exc


def _stage_id(row: SqlProjectTicket) -> str:
    return row.stage_id or "open"


def _owner_column() -> Any:
    """A ticket's owner in SQL: the person it was handed to, else its requester."""
    return func.coalesce(SqlProjectTicket.owner_id, SqlProjectTicket.requested_by)


def _project_person(session: Session, project: SqlProject, user_id: str) -> str | None:
    """*user_id* as the project's owner or a shared member records them, else ``None``."""
    if same_user_id(project.user_id, user_id):
        return project.user_id
    share = find_share(session, project.workspace_id, project.id, user_id)
    return share.user_id if share is not None else None


def _new_owner(session: Session, project: SqlProject, owner_id: str) -> str:
    """The project person *owner_id* names, as the project records them.

    :raises OmnigentError: INVALID_INPUT unless it names the project's owner or a
        shared member.
    """
    person = _project_person(session, project, owner_id.strip())
    if person is None:
        raise OmnigentError(
            "The owner must be the project's owner or a shared member",
            code=ErrorCode.INVALID_INPUT,
        )
    return person


def _stages(project: SqlProject) -> TicketStages:
    if project.ticket_stages is None:
        return default_ticket_stages()
    return TicketStages.model_validate(
        with_configured_outcomes(project.ticket_stages, _decode_config(project.config))
    )


def _finished_at(history: Sequence[Mapping[str, Any]]) -> int | None:
    """When a ticket entered the end stages it's in now, as ``project_kpis.completed_at`` has it.

    ``None`` when it isn't in one, or was created in one and never moved into one.
    """
    since = None
    for entry in reversed(history):
        if not entry["is_complete"]:
            break
        if not entry.get("created"):
            since = entry["at"]
    return since


def _inherit_end_stages(body: UpdateTicketStages, current: TicketStages) -> TicketStages:
    """The edited stages, keeping today's end stages and outcomes when the edit omits them.

    Agents and older clients send stages without ``is_complete`` or ``outcome``. Then the
    surviving end stages stay end stages, with the same outcomes, when that still puts them
    after every other stage. Otherwise a project with one end stage today falls back to the
    last stage, as before; one with several refuses the edit, rather than quietly turning
    end stages into active ones, where the stall and reliability loops act on their tickets.
    """
    sent_flags = body.sent_end_flags
    sent_outcomes = body.sent_outcomes
    was_end = {stage.id: stage.outcome for stage in current.stages if stage.is_complete}
    inherited = [stage.id in was_end for stage in body.stages]
    first_end = inherited.index(True) if any(inherited) else len(inherited)
    misplaced = not all(inherited[first_end:]) or (first_end == 0 and len(inherited) > 1)
    if not sent_flags and len(was_end) > 1 and misplaced:
        raise OmnigentError(
            "This edit leaves the end stages out of place: put new stages before the end "
            "stages, or send is_complete on each stage",
            code=ErrorCode.INVALID_INPUT,
        )
    stages = [
        stage.model_copy(
            update={
                **({} if sent_flags else {"is_complete": stage.id in was_end}),
                **({} if sent_outcomes else {"outcome": was_end.get(stage.id)}),
            }
        )
        for stage in body.stages
    ]
    try:
        return TicketStages(stages=stages)
    except ValueError:
        if sent_flags:
            raise
        reset = [stage.model_copy(update={"is_complete": False}) for stage in stages]
        return TicketStages(stages=reset)


def _stage(configuration: TicketStages, stage_id: str) -> TicketStage:
    for stage in configuration.stages:
        if stage.id == stage_id:
            return stage
    raise OmnigentError("Stage does not belong to this project", code=ErrorCode.INVALID_INPUT)


def _status_inputs(kind: str, payload: dict[str, Any]) -> tuple[StatusInput, ...]:
    """The Summary inputs an event can change: field edits and creates don't move merged PRs."""
    changes = payload.get("changes")
    if kind == "created" or (
        kind == "updated" and isinstance(changes, dict) and "stage_id" not in changes
    ):
        return ("tickets",)
    return STATUS_INPUTS


def _stages_document(configuration: TicketStages, config: dict[str, Any]) -> dict[str, Any]:
    """The board's stages, with the one that hands tickets to the Reviewer.

    ``pinned_review_stage_id`` is the project's own pick, ``None`` when it uses the default.
    """
    document = configuration.model_dump()
    document["review_stage_id"] = review_stage_id(document["stages"], config)
    pinned = configured_review_stage(config)
    document["pinned_review_stage_id"] = (
        pinned if pinned is not None and pinned == document["review_stage_id"] else None
    )
    return document


def _stage_snapshot(stage: TicketStage) -> dict[str, Any]:
    return stage.model_dump(exclude={"instructions"}, exclude_none=True)


def _ticket(row: SqlProjectTicket) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "title": row.title,
        "description": row.description,
        "stage_id": _stage_id(row),
        "labels": row.labels,
        "latest_update": row.latest_update,
        "comment_count": row.comment_count,
        "requested_by": row.requested_by,
        # Who the ticket belongs to now: the person it was handed to, else its requester.
        "owner_id": row.owner_id or row.requested_by,
        # NULL only on a row an older server still running through the upgrade created,
        # until its next write numbers it.
        "number": row.number,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _orchestrator_session_id(session: Session, project: SqlProject) -> str | None:
    """The project's router session: its Lead by default, or the owner's chosen persona."""
    return router_session_id_for_row(session, project)


def _author_audience(
    session_id: str | None, agent_id: str | None, orchestrator_session_id: str | None
) -> str:
    """People and the orchestrator write for the human; worker sessions write agent notes."""
    if session_id is None and agent_id is None:
        return "human"
    if session_id is not None and session_id == orchestrator_session_id:
        return "human"
    return "agents"


def _states_ask(actor: TicketActor, requested_audience: str | None) -> bool:
    """A session's comment it addressed to the human on purpose can state its open ask.

    One that only defaulted to the human, say a worker's note while its own ask is open,
    never replaces the question.
    """
    return actor.session_id is not None and requested_audience == "human"


def _note_audience(
    row: SqlProjectTicketEvent, payload: dict[str, Any], orchestrator_session_id: str | None
) -> str:
    audience = payload.get("audience")
    if audience in ("human", "agents"):
        return audience
    return _author_audience(row.session_id, row.agent_id, orchestrator_session_id)


NEEDS_HUMAN_LABEL = "needs-human"
# Sign-off labels that answer an ask: a person adding one clears needs-human, wakes the asker.
GATE_LABELS = ("risk-ok", "product-ok", "owner-ok", "push-ok")


def _gate_labels_added(
    before: list[dict[str, Any]] | None, after: list[dict[str, Any]] | None
) -> list[str]:
    """The sign-off labels *after* has that *before* didn't, in ``GATE_LABELS`` order."""
    keys_before = {label.get("key") for label in before or [] if isinstance(label, dict)}
    keys_after = {label.get("key") for label in after or [] if isinstance(label, dict)}
    return [key for key in GATE_LABELS if key in keys_after and key not in keys_before]


def _sign_offs_given(
    before: list[dict[str, Any]] | None, after: list[dict[str, Any]] | None
) -> list[str]:
    """The sign-off and approval labels *after* sets anew or to a new value.

    Gate labels come first in ``GATE_LABELS`` order, then approvals such as ``approved``.
    """

    def values(labels: list[dict[str, Any]] | None) -> dict[Any, Any]:
        return {
            label.get("key"): label.get("value")
            for label in labels or []
            if isinstance(label, dict)
        }

    old, new = values(before), values(after)

    def given(key: Any) -> bool:
        return key in new and (key not in old or old[key] != new[key])

    approvals = sorted(key for key in new if is_approval_label(key) and given(key))
    return [*(key for key in GATE_LABELS if given(key)), *approvals]


def _sign_off_record(labels: list[str], actor: TicketActor) -> dict[str, Any]:
    """What a person's sign-off event stores about the app that sent it."""
    client = actor.client.as_payload() if actor.client is not None else {"client": "unknown"}
    return {"labels": labels, **client}


def _sign_off_entry(row: SqlProjectTicketEvent) -> dict[str, Any] | None:
    """One sign-off for the audit, or ``None`` when the event gave none."""
    payload = row.payload
    record = payload.get("sign_off")
    if isinstance(record, dict):
        labels = record.get("labels") or []
        client = record.get("client")
        if client not in SIGN_OFF_CLIENTS:
            client = "unknown"
    elif row.kind == EVENT_CODES["updated"] and payload.get("gate_labels_added"):
        record, labels, client = {}, payload["gate_labels_added"], "not_recorded"
    else:
        return None
    return {
        "ticket_id": row.ticket_id,
        "event_id": row.id,
        "position": row.position,
        "user_id": row.user_id,
        "labels": labels,
        "client": client,
        "surface": record.get("surface"),
        "user_agent": record.get("user_agent"),
        "created_at": row.created_at,
    }


PRODUCT_OK_LABEL = "product-ok"
_UNDELIVERED = (NOTIFICATION_PENDING, NOTIFICATION_DIGEST, NOTIFICATION_ESCALATED)
_URGENT = (NOTIFICATION_PENDING, NOTIFICATION_ESCALATED)
# Worker activity that counts as answering a person's comment on its ticket.
_WORKER_REPLY_KINDS = ("comment", "execution", "updated")


def _has_needs_human(labels: Any) -> bool:
    return isinstance(labels, list) and any(
        isinstance(label, dict) and label.get("key") == NEEDS_HUMAN_LABEL for label in labels
    )


def _wake_at(value: Any) -> float | None:
    """The time in a ``waiting`` label, ``<ISO-8601 time with offset> <note>``, if it has one."""
    when = (value if isinstance(value, str) else "").strip().partition(" ")[0]
    try:
        parsed = datetime.fromisoformat(when)
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


def _untriaged_since(row: SqlProjectTicket, now: int) -> int | None:
    """Since when a first-stage ticket has waited for someone to pick it up, or None.

    ``None`` while it has an ``assignee``, an open ``needs-human`` ask or a ``waiting``
    wake-up still to come. The first stage has no wake-ups, so a passed one counts from
    its time.
    """
    since = row.created_at
    for label in row.labels if isinstance(row.labels, list) else []:
        key = label.get("key") if isinstance(label, dict) else None
        value = label.get("value") if isinstance(label, dict) else None
        if key == NEEDS_HUMAN_LABEL or (key == "assignee" and (value or "").strip()):
            return None
        if key == "waiting":
            wake_at = _wake_at(value)
            if wake_at is not None and wake_at > now:
                return None
            since = max(since, int(wake_at or 0))
    return since


def _needs_human_value(labels: Any) -> str | None:
    """The needs-human label's value, or None when it is absent or bare."""
    for label in labels if isinstance(labels, list) else []:
        if isinstance(label, dict) and label.get("key") == NEEDS_HUMAN_LABEL:
            return label.get("value")
    return None


@dataclass
class _HumanAsk:
    """A span during which a ticket carried needs-human, and the session that added it."""

    start: int
    end: int | None
    session_id: str | None

    def covers(self, session_id: str | None, position: int) -> bool:
        return (
            session_id is not None
            and session_id == self.session_id
            and position > self.start
            and (self.end is None or position < self.end)
        )


def _event_labels(row: SqlProjectTicketEvent) -> Any:
    payload = row.payload
    if row.kind == EVENT_CODES["created"]:
        return payload.get("labels", payload.get("tags"))
    changes = payload.get("changes")
    if not isinstance(changes, dict):
        return None
    return changes.get("labels", changes.get("tags"))


def _human_asks(rows: builtins.list[SqlProjectTicketEvent]) -> builtins.list[_HumanAsk]:
    """Replay label changes, in position order, into needs-human spans."""
    asks: builtins.list[_HumanAsk] = []
    for row in rows:
        labels = _event_labels(row)
        if labels is None:
            continue
        active = asks[-1] if asks and asks[-1].end is None else None
        if _has_needs_human(labels) and active is None:
            asks.append(_HumanAsk(row.position, None, row.session_id))
        elif not _has_needs_human(labels) and active is not None:
            active.end = row.position
    return asks


# Tickets' ask histories across reads, by (workspace, project, ticket). An entry holds
# for as long as the ticket's ``next_event_position`` is unchanged: events are only ever
# appended, so a history replayed up to that position can't change.
_ASK_HISTORY_MAX = 20_000
_ask_history: OrderedDict[tuple[int, str, str], tuple[int, tuple[_HumanAsk, ...]]] = OrderedDict()
_ask_history_lock = threading.Lock()

# A comment's own audience field, by (workspace, event id). Events are only ever appended
# and never edited, so it can't change; unread counts read it here instead of decoding
# every unseen comment's payload on every poll.
_STATED_AUDIENCE_MAX = 100_000
_stated_audiences: OrderedDict[tuple[int, str], str | None] = OrderedDict()
_stated_audiences_lock = threading.Lock()
# Payloads are read in chunks this size when unread counts meet comments not seen yet.
_AUDIENCE_READ_CHUNK = 500

# One viewer's unread counts for one ticket, kept while the ticket's next event position,
# the viewer's marker and the project's router are unchanged: events are only appended
# and asks are events, so nothing else can change them. Keyed by viewer, never shared.
_UNSEEN_COUNTS_MAX = 50_000
_unseen_counts: OrderedDict[
    tuple[int, str, str, str | None], tuple[tuple[int, int | None, str | None], dict[str, Any]]
] = OrderedDict()
_unseen_counts_lock = threading.Lock()


def _stated_audience(payload: dict[str, Any]) -> str | None:
    audience = payload.get("audience")
    return audience if audience in ("human", "agents") else None


# A lane page depends only on the project's tickets and board, not on which member reads
# it, so one build serves every member until a ticket write. Each entry is
# (version, expires_at, page); the time limit bounds staleness from other server processes.
_LANE_BUILDS_MAX = 512
_LANE_BUILD_TTL_S = 3.0
_lane_builds: OrderedDict[tuple[Any, ...], tuple[int, float, dict[str, Any]]] = OrderedDict()
# (workspace, project) -> committed ticket writes this process has seen.
_ticket_versions: dict[tuple[int, str], int] = {}
_lane_lock = threading.Lock()
_VERSION_BUMPS = "project_ticket_version_bumps"


def _ticket_version(workspace_id: int, project_id: str) -> int:
    with _lane_lock:
        return _ticket_versions.get((workspace_id, project_id), 0)


def _bump_ticket_version(workspace_id: int, project_id: str) -> None:
    with _lane_lock:
        key = (workspace_id, project_id)
        _ticket_versions[key] = _ticket_versions.get(key, 0) + 1


def _after_commit_bump(session: Session) -> None:
    for workspace_id, project_id in session.info.pop(_VERSION_BUMPS, set()):
        _bump_ticket_version(workspace_id, project_id)


def _drop_bumps(session: Session) -> None:
    session.info.pop(_VERSION_BUMPS, None)


def _bump_on_commit(session: Session, workspace_id: int, project_id: str) -> None:
    """Mark the project's kept lane pages stale now and again once this write commits."""
    if "project_ticket_version_listener" not in session.info:
        session.info["project_ticket_version_listener"] = True
        orm_event.listen(session, "after_commit", _after_commit_bump)
        orm_event.listen(session, "after_rollback", _drop_bumps)
    session.info.setdefault(_VERSION_BUMPS, set()).add((workspace_id, project_id))
    _bump_ticket_version(workspace_id, project_id)


# custom-lint: disable-next=workspace-scoped-cache -- keys start with the workspace id
_lane_flights: SharedBuilds[dict[str, Any]] = SharedBuilds()


def _copy_page(page: dict[str, Any]) -> dict[str, Any]:
    """A page callers may annotate: its rows are fresh dicts over shared, unmodified values."""
    return {**page, "data": [dict(row) for row in page["data"]]}


def _kept_lane(
    key: tuple[Any, ...],
    version: int,
    copy: Callable[[dict[str, Any]], dict[str, Any]] = _copy_page,
) -> dict[str, Any] | None:
    with _lane_lock:
        kept = _lane_builds.get(key)
        if kept is None or kept[0] != version or kept[1] <= time.monotonic():
            return None
        _lane_builds.move_to_end(key)
        page = kept[2]
    return copy(page)


def _keep_lane(
    key: tuple[Any, ...],
    version: int,
    page: dict[str, Any],
    copy: Callable[[dict[str, Any]], dict[str, Any]] = _copy_page,
) -> None:
    """Keep *page* for other members unless a ticket write landed while it was built.

    *key* starts with the workspace and project ids; *copy* gives callers their own copy.
    """
    kept = copy(page)
    with _lane_lock:
        if _ticket_versions.get((key[0], key[1]), 0) != version:
            return
        _lane_builds[key] = (version, time.monotonic() + _LANE_BUILD_TTL_S, kept)
        _lane_builds.move_to_end(key)
        while len(_lane_builds) > _LANE_BUILDS_MAX:
            _lane_builds.popitem(last=False)


# The activity-sessions read for each ticket count, built once and reused with new values:
# building and keying a union of up to a page of subqueries cost more than running it.
_activity_sessions_statements: dict[tuple[int, int], Any] = {}
_activity_sessions_lock = threading.Lock()


def _activity_sessions_statement(count: int) -> Any:
    """A union of *count* per-ticket session scans, bound by name (``ticket_0``…)."""
    key = (count, TICKET_ACTIVITY_SESSION_MAX)
    with _activity_sessions_lock:
        statement = _activity_sessions_statements.get(key)
        if statement is None:
            # Each primary-key prefix scan is bounded before the union, including quiet tickets.
            pages = [
                select(SqlProjectTicketSession.ticket_id, SqlProjectTicketSession.session_id)
                .where(
                    SqlProjectTicketSession.workspace_id == bindparam("workspace_id"),
                    SqlProjectTicketSession.project_id == bindparam("project_id"),
                    SqlProjectTicketSession.ticket_id == bindparam(f"ticket_{index}"),
                )
                .order_by(SqlProjectTicketSession.session_id)
                .limit(TICKET_ACTIVITY_SESSION_MAX + 1)
                .subquery()
                for index in range(count)
            ]
            statement = union_all(*(select(page) for page in pages))
            _activity_sessions_statements[key] = statement
        return statement


_T = TypeVar("_T")
# ``Session.info`` key for one read's remembered ask histories and ask events.
_ASK_READS = "omnigent.ticket_ask_reads"


@contextmanager
def _ask_reads_once(session: Session) -> Iterator[None]:
    """Within one read-only session, load each ticket's ask history and ask events once."""
    if _ASK_READS in session.info:
        yield
        return
    session.info[_ASK_READS] = {}
    try:
        yield
    finally:
        session.info.pop(_ASK_READS, None)


def _batched(session: Session, key: tuple[Any, ...]) -> Any:
    """What a batch read stored under *key* for this read, or ``None`` when it didn't."""
    memo = session.info.get(_ASK_READS)
    return memo.get(key) if memo is not None else None


def _remembered(session: Session, key: tuple[Any, ...], load: Callable[[], _T]) -> _T:
    """*load*'s value, read once per :func:`_ask_reads_once` scope; uncached outside one."""
    memo = session.info.get(_ASK_READS)
    if memo is None:
        return load()
    if key not in memo:
        memo[key] = load()
    return memo[key]


def _partial_sign_off(row: SqlProjectTicketEvent) -> bool:
    """A person's edit that added sign-off labels without answering the open ask."""
    payload = row.payload if isinstance(row.payload, dict) else {}
    return (
        row.kind in NEW_UPDATE_KINDS
        and bool(payload.get("gate_labels_added"))
        and not payload.get("answered_ask")
    )


def _labeled_event(
    row: SqlProjectTicketEvent,
    orchestrator_session_id: str | None,
    *,
    asks_human: bool = False,
) -> dict[str, Any]:
    """An event whose comment payload always says who it is for, including older comments."""
    event = _event(row)
    if row.kind in NEW_COMMENT_KINDS:
        payload = event["payload"]
        event["payload"] = {
            **payload,
            "audience": "human"
            if asks_human
            else _note_audience(row, payload, orchestrator_session_id),
        }
    return event


def _routine_person_edit(kind: str, payload: dict[str, Any], *, needs_human_changed: bool) -> bool:
    """A person's create, move or edit that asks nothing of anyone; asks, sign-offs and
    answers to an ask are not routine."""
    if needs_human_changed:
        return False
    if kind == "created":
        return not _has_needs_human(payload.get("labels"))
    if kind == "updated":
        return not payload.get("gate_labels_added") and not payload.get("answered_ask")
    # An attachment, such as a link a person pinned, asks nothing either.
    return kind == "output"


def _wakes_orchestrator(
    kind: str, payload: dict[str, Any], actor: TicketActor, *, needs_human_changed: bool
) -> bool:
    """Whether an event needs an immediate orchestrator turn rather than the next digest."""
    if actor.session_id is None and actor.agent_id is None:
        # A person's routine edits ride the delivery worker's short burst window instead,
        # so editing many tickets at once is one turn, not one per ticket.
        return not _routine_person_edit(kind, payload, needs_human_changed=needs_human_changed)
    if needs_human_changed:
        return True
    if kind == "created":
        return _has_needs_human(payload.get("labels"))
    if kind == "updated":
        changes = payload.get("changes")
        return isinstance(changes, dict) and "stage_id" in changes
    if kind in ("comment", "execution"):
        return payload.get("audience") == "human" or payload.get("final") is True
    return False


_CODE_OR_LINK = re.compile(r"`[^`]*`|https?://\S+|\S*/\S+")
_IDENTIFIER = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,}\b", re.IGNORECASE)
_PROSE_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]+")
FINAL_UPDATE_MIN_CHARS = 160
FINAL_UPDATE_MIN_PROSE_WORDS = 25


def final_update_problem(text: str) -> str | None:
    """Why a final update doesn't read as written for a person, or None when it does."""
    if len(text.strip()) < FINAL_UPDATE_MIN_CHARS:
        return "too short to cover what was delivered, what it means, caveats and evidence"
    prose = _IDENTIFIER.sub(" ", _CODE_OR_LINK.sub(" ", text))
    words = len(_PROSE_WORD.findall(prose))
    if words < FINAL_UPDATE_MIN_PROSE_WORDS:
        return "mostly IDs, hashes, paths or code rather than plain-language sentences"
    return None


def _require_human_final(text: str) -> None:
    problem = final_update_problem(text)
    if problem is not None:
        raise OmnigentError(
            "A final update is for the human, so it was not posted: it reads as "
            f"{problem}. Write a few plain-language sentences saying what was delivered or "
            "decided, what it means for them, any caveats or follow-ups, and where the "
            "evidence is; keep IDs and SHAs to what they need.",
            code=ErrorCode.INVALID_INPUT,
        )


def _require_complete(project: SqlProject, ticket: SqlProjectTicket) -> None:
    if not _stage(_stages(project), _stage_id(ticket)).is_complete:
        raise OmnigentError(
            "A final update is only for a ticket in its completed stage; "
            "move it there in the same edit or post an ordinary comment",
            code=ErrorCode.INVALID_INPUT,
        )


def _reopens(row: SqlProjectTicketEvent) -> bool:
    """A stage change that left the ticket outside a completed stage."""
    stage = row.payload.get("stage")
    return (
        row.kind == EVENT_CODES["updated"]
        and isinstance(stage, dict)
        and not stage.get("is_complete", False)
    )


def _event(row: SqlProjectTicketEvent) -> dict[str, Any]:
    payload = dict(row.payload)
    # Project historical field names without changing the stored event.
    if row.kind == EVENT_CODES["created"] and "tags" in payload:
        payload["labels"] = payload.pop("tags")
    changes = payload.get("changes")
    if row.kind == EVENT_CODES["updated"] and isinstance(changes, dict) and "tags" in changes:
        changes = dict(changes)
        changes["labels"] = changes.pop("tags")
        payload["changes"] = changes
    if isinstance(changes, dict) and "text" not in payload:
        notes = legacy_ticket_notes(changes)
        if notes:
            payload = {**payload, "text": "\n\n".join(notes.values())}
    return {
        "id": row.id,
        "ticket_id": row.ticket_id,
        "project_id": row.project_id,
        "position": row.position,
        "kind": next(key for key, value in EVENT_CODES.items() if value == row.kind),
        "user_id": row.user_id,
        "session_id": row.session_id,
        "agent_id": row.agent_id,
        "payload": payload,
        "created_at": row.created_at,
        "notification_pending": row.notification_state
        in (*_UNDELIVERED, NOTIFICATION_AWAITING_WORKER),
    }


class ProjectTicketStore:
    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._dialect_name = engine.dialect.name
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.project_tickets"
        )
        self._write = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.project_tickets", immediate=True
        )
        self._move_member: Callable[[Any], Callable[[dict[str, Any]], str]] | None = None

    @staticmethod
    def _project(
        session: Session,
        project_id: str,
        user_id: str | None,
        *,
        write: bool = False,
        lock: bool = False,
    ) -> SqlProject:
        """The project, if *user_id* may see it.

        :param write: Lock the row and require an active account, for a write.
        :param lock: Lock the row without the account check, for upkeep done on a read.
        """
        stmt = select(SqlProject).where(
            SqlProject.workspace_id == current_workspace_id(),
            SqlProject.id == _identifier(project_id),
        )
        project = session.scalar(stmt.with_for_update() if write or lock else stmt)
        if project is None or project_role(session, project, user_id) is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if write:
            require_active_account(session, user_id)
        return project

    @staticmethod
    def _row(
        session: Session, project_id: str, ticket_id: str, *, write: bool = False
    ) -> SqlProjectTicket:
        stmt = select(SqlProjectTicket).where(
            SqlProjectTicket.workspace_id == current_workspace_id(),
            SqlProjectTicket.project_id == _identifier(project_id),
            SqlProjectTicket.id == _identifier(ticket_id),
        )
        row = session.scalar(stmt.with_for_update() if write else stmt)
        if row is None:
            raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
        return row

    def set_move_member_resolver(
        self, factory: Callable[[Any], Callable[[dict[str, Any]], str]]
    ) -> None:
        """Credit stage moves to members as they're written: ``factory(project)(move)``.

        With a resolver set, status metrics read stage moves from an indexed table
        instead of replaying events and resolving each mover's session per request.
        """
        self._move_member = factory

    @staticmethod
    def _stage_move(kind: str, payload: dict[str, Any]) -> tuple[str, bool, bool] | None:
        """``(stage_id, is_complete, is_creation)`` for a created or stage-change event."""
        stage = payload.get("stage")
        if not isinstance(stage, dict) or not isinstance(stage.get("id"), str):
            return None
        if kind == "updated":
            changes = payload.get("changes")
            if not isinstance(changes, dict) or "stage_id" not in changes:
                return None
        elif kind != "created":
            return None
        return stage["id"], stage.get("is_complete") is True, kind == "created"

    def _record_move(
        self,
        session: Session,
        project: SqlProject,
        ticket_id: str,
        position: int,
        kind: str,
        payload: dict[str, Any],
        actor: TicketActor,
        moved_at: int,
    ) -> None:
        """Add the stage move an event makes, once the project's moves are built."""
        move = self._stage_move(kind, payload)
        if move is None or self._move_member is None:
            return
        if session.get(SqlProjectTicketStageMoveBuild, (project.workspace_id, project.id)) is None:
            return
        stage_id, is_complete, is_creation = move
        member = self._move_member(_to_entity(project))(
            {"session_id": actor.session_id, "user_id": actor.user_id}
        )
        session.add(
            SqlProjectTicketStageMove(
                workspace_id=project.workspace_id,
                project_id=project.id,
                ticket_id=ticket_id,
                position=position,
                moved_at=moved_at,
                stage_id=stage_id,
                is_complete=is_complete,
                is_creation=is_creation,
                user_id=actor.user_id,
                session_id=actor.session_id,
                member_key=member,
            )
        )

    def _ensure_moves_built(self, project_id: str, user_id: str | None) -> bool:
        """Build a project's stage moves from its events once; ``False`` without a resolver."""
        if self._move_member is None:
            return False
        with self._session("check_ticket_stage_moves_built") as session:
            project = self._project(session, project_id, user_id)
            if session.get(SqlProjectTicketStageMoveBuild, (project.workspace_id, project.id)):
                return True

        def build(session: Session) -> bool:
            # Lock the project row first, as ticket writes do. Two first reads then build
            # one after the other, and the second finds the first's marker. A ticket move
            # runs wholly before or after a build, so neither side misses it.
            project = self._project(session, project_id, user_id, lock=True)
            key = (project.workspace_id, project.id)
            if session.get(SqlProjectTicketStageMoveBuild, key) is not None:
                return True
            member_of = self._move_member(_to_entity(project))
            session.execute(
                delete(SqlProjectTicketStageMove).where(
                    SqlProjectTicketStageMove.workspace_id == project.workspace_id,
                    SqlProjectTicketStageMove.project_id == project.id,
                )
            )
            events = session.scalars(
                select(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.workspace_id == project.workspace_id,
                    SqlProjectTicketEvent.project_id == project.id,
                    SqlProjectTicketEvent.kind.in_(
                        (EVENT_CODES["created"], EVENT_CODES["updated"])
                    ),
                )
                .order_by(SqlProjectTicketEvent.ticket_id, SqlProjectTicketEvent.position)
            )
            created_seen: set[str] = set()
            for event in events:
                kind = "created" if event.kind == EVENT_CODES["created"] else "updated"
                move = self._stage_move(kind, event.payload or {})
                if move is None or (move[2] and event.ticket_id in created_seen):
                    continue
                if move[2]:
                    created_seen.add(event.ticket_id)
                session.add(
                    SqlProjectTicketStageMove(
                        workspace_id=project.workspace_id,
                        project_id=project.id,
                        ticket_id=event.ticket_id,
                        position=event.position,
                        moved_at=event.created_at,
                        stage_id=move[0],
                        is_complete=move[1],
                        is_creation=move[2],
                        user_id=event.user_id,
                        session_id=event.session_id,
                        member_key=member_of(
                            {"session_id": event.session_id, "user_id": event.user_id}
                        ),
                    )
                )
            session.add(
                SqlProjectTicketStageMoveBuild(
                    workspace_id=project.workspace_id, project_id=project.id, built_at=now_epoch()
                )
            )
            return True

        return run_write_transaction(self._write, "build_ticket_stage_moves", build)

    def _append(
        self,
        session: Session,
        project: SqlProject,
        ticket: SqlProjectTicket,
        actor: TicketActor,
        kind: str,
        payload: dict[str, Any],
        *,
        needs_human_changed: bool = False,
        quiet: bool = False,
    ) -> None:
        own = actor.session_id is not None and actor.session_id == _orchestrator_session_id(
            session, project
        )
        answered = False
        if not own and actor.session_id is not None and kind in _WORKER_REPLY_KINDS:
            # A worker answered: the person's comment now only belongs in the orchestrator digest.
            result = session.execute(
                update(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.workspace_id == project.workspace_id,
                    SqlProjectTicketEvent.project_id == project.id,
                    SqlProjectTicketEvent.ticket_id == ticket.id,
                    SqlProjectTicketEvent.notification_state == NOTIFICATION_AWAITING_WORKER,
                )
                .values(notification_state=NOTIFICATION_DIGEST)
            )
            answered = bool(cast(CursorResult, result).rowcount)
        if own or quiet:
            state = NOTIFICATION_SKIPPED
        elif (
            answered
            and kind in ("comment", "execution")
            and payload.get("final") is not True
            and not needs_human_changed
        ):
            # The worker's answer to a person is human-facing but needs no orchestrator turn.
            state = NOTIFICATION_DIGEST
        elif _wakes_orchestrator(kind, payload, actor, needs_human_changed=needs_human_changed):
            state = NOTIFICATION_PENDING
        else:
            state = NOTIFICATION_DIGEST
        created_at = now_epoch()
        _bump_on_commit(session, project.workspace_id, project.id)
        session.add(
            SqlProjectTicketEvent(
                workspace_id=project.workspace_id,
                project_id=project.id,
                ticket_id=ticket.id,
                id=uuid.uuid4().hex,
                position=ticket.next_event_position,
                kind=EVENT_CODES[kind],
                user_id=actor.user_id,
                session_id=actor.session_id,
                agent_id=actor.agent_id,
                payload=payload,
                created_at=created_at,
                notification_state=state,
            )
        )
        self._record_move(
            session,
            project,
            ticket.id,
            ticket.next_event_position,
            kind,
            payload,
            actor,
            created_at,
        )
        ticket.next_event_position += 1
        ticket.updated_at = now_epoch()
        if ticket.number is None:
            ticket.number = self._next_ticket_number(session)
        if kind not in ("comment", "execution"):
            # Creates, moves and outputs change the project's Summary numbers.
            invalidate_after_commit(session, project.id, _status_inputs(kind, payload))

    def _next_ticket_number(self, session: Session) -> int:
        """Give out the workspace's next ticket number, in the caller's write transaction.

        The counter row's lock is held until commit, so concurrent creates in any project
        queue on it and never share or skip a number. SQLite's immediate transaction
        already holds the database's write lock.
        """
        workspace = current_workspace_id()
        counter = SqlProjectTicketCounter
        bump = (
            update(counter)
            .where(counter.workspace_id == workspace)
            .values(last_number=counter.last_number + 1)
        )
        for _ in range(2):
            if self._dialect_name == "mysql":
                # MySQL has no UPDATE ... RETURNING; the update's row lock keeps the read exact.
                bumped = cast(CursorResult, session.execute(bump)).rowcount
                number = (
                    session.scalar(
                        select(counter.last_number).where(counter.workspace_id == workspace)
                    )
                    if bumped
                    else None
                )
            else:
                number = session.scalar(bump.returning(counter.last_number))
            if number is not None:
                return int(number)
            # The workspace's first ticket, or the first since the counter was added: start
            # after any number already given out.
            given = session.scalar(
                select(func.max(SqlProjectTicket.number)).where(
                    SqlProjectTicket.workspace_id == workspace
                )
            )
            values = {"workspace_id": workspace, "last_number": int(given or 0)}
            if self._dialect_name == "mysql":
                session.execute(
                    mysql_insert(counter)
                    .values(**values)
                    .on_duplicate_key_update(last_number=counter.last_number)
                )
            elif self._dialect_name in ("sqlite", "cloudflare_d1"):
                session.execute(sqlite_insert(counter).values(**values).on_conflict_do_nothing())
            else:
                session.execute(pg_insert(counter).values(**values).on_conflict_do_nothing())
        raise AssertionError("the ticket number counter row is missing after it was created")

    def resolve_number(
        self, number: int, *, user_id: str | None, project_id: str | None = None
    ) -> dict[str, Any]:
        """Where ticket *number* is: ``{"id", "project_id", "number"}``.

        Raises NOT_FOUND when no ticket has the number, when it's in another project than
        *project_id*, or when the caller can't read its project, so a number never reveals
        a project the caller can't see.
        """
        with self._session("resolve_ticket_number") as session:
            stmt = select(SqlProjectTicket.project_id, SqlProjectTicket.id).where(
                SqlProjectTicket.workspace_id == current_workspace_id(),
                SqlProjectTicket.number == number,
            )
            if project_id is not None:
                stmt = stmt.where(SqlProjectTicket.project_id == _identifier(project_id))
            found = session.execute(stmt).first()
            try:
                if found is None:
                    raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
                self._project(session, found.project_id, user_id)
            except OmnigentError:
                raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND) from None
            return {"id": found.id, "project_id": found.project_id, "number": number}

    def require_project(self, project_id: str, *, user_id: str | None) -> None:
        """Raise NOT_FOUND unless ``user_id`` owns the project."""
        with self._session("require_project_access") as session:
            self._project(session, project_id, user_id)

    def latest_moves_into(
        self, project_id: str, stage_id: str, *, user_id: str | None
    ) -> dict[str, int] | None:
        """Each ticket's latest move into *stage_id*, read from the stage-move table.

        ``None`` when the table isn't available (no move resolver set); creations don't count.
        """
        if not self._ensure_moves_built(project_id, user_id):
            return None
        with self._session("list_latest_ticket_moves_into_stage") as session:
            project = self._project(session, project_id, user_id)
            rows = session.execute(
                select(
                    SqlProjectTicketStageMove.ticket_id,
                    func.max(SqlProjectTicketStageMove.moved_at),
                )
                .where(
                    SqlProjectTicketStageMove.workspace_id == project.workspace_id,
                    SqlProjectTicketStageMove.project_id == project.id,
                    SqlProjectTicketStageMove.stage_id == stage_id,
                    SqlProjectTicketStageMove.is_creation.is_(False),
                )
                .group_by(SqlProjectTicketStageMove.ticket_id)
            ).all()
        return dict(row._tuple() for row in rows)

    def completed_moves(
        self, project_id: str, *, user_id: str | None, since_epoch: int | None
    ) -> builtins.list[dict[str, Any]]:
        """Every move of a ticket into a completed stage since *since_epoch* (inclusive).

        Readable by any project member. Each row is ``{"ticket_id", "stage_id",
        "current_stage_id", "user_id", "session_id", "created_at"}``: which stage, the stage
        the ticket is in now, and who moved it, for per-member counts. With a move resolver
        set, rows come from the stage-move table and add ``member_key``.
        """
        if self._ensure_moves_built(project_id, user_id):
            with self._session("list_ticket_completed_stage_moves") as session:
                project = self._project(session, project_id, user_id)
                current = self._current_stages(session, project_id)
                stmt = select(SqlProjectTicketStageMove).where(
                    SqlProjectTicketStageMove.workspace_id == project.workspace_id,
                    SqlProjectTicketStageMove.project_id == project.id,
                    SqlProjectTicketStageMove.is_complete.is_(True),
                    SqlProjectTicketStageMove.is_creation.is_(False),
                )
                if since_epoch is not None:
                    stmt = stmt.where(SqlProjectTicketStageMove.moved_at >= since_epoch)
                order = (SqlProjectTicketStageMove.moved_at, SqlProjectTicketStageMove.position)
                return [
                    {
                        "ticket_id": row.ticket_id,
                        "stage_id": row.stage_id,
                        "current_stage_id": current.get(row.ticket_id),
                        "user_id": row.user_id,
                        "session_id": row.session_id,
                        "created_at": row.moved_at,
                        "member_key": row.member_key,
                    }
                    for row in session.scalars(stmt.order_by(*order))
                ]
        with self._session("list_ticket_completed_moves") as session:
            self._project(session, project_id, user_id)
            current = self._current_stages(session, project_id)
            stmt = select(SqlProjectTicketEvent).where(
                SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                SqlProjectTicketEvent.project_id == _identifier(project_id),
                SqlProjectTicketEvent.kind == EVENT_CODES["updated"],
            )
            if since_epoch is not None:
                stmt = stmt.where(SqlProjectTicketEvent.created_at >= since_epoch)
            moves = []
            for row in session.scalars(stmt.order_by(SqlProjectTicketEvent.created_at)):
                payload = row.payload or {}
                changes = payload.get("changes")
                stage = payload.get("stage")
                if not (
                    isinstance(changes, dict)
                    and "stage_id" in changes
                    and isinstance(stage, dict)
                    and stage.get("is_complete") is True
                ):
                    continue
                moves.append(
                    {
                        "ticket_id": row.ticket_id,
                        "stage_id": changes["stage_id"],
                        "current_stage_id": current.get(row.ticket_id),
                        "user_id": row.user_id,
                        "session_id": row.session_id,
                        "created_at": row.created_at,
                    }
                )
            return moves

    @staticmethod
    def _current_stages(session: Session, project_id: str) -> builtins.dict[str, str | None]:
        """Each of the project's tickets' current stage, by ticket ID."""
        rows = session.execute(
            select(SqlProjectTicket.id, SqlProjectTicket.stage_id).where(
                SqlProjectTicket.workspace_id == current_workspace_id(),
                SqlProjectTicket.project_id == _identifier(project_id),
            )
        )
        return dict(rows.tuples().all())

    def stage_histories(
        self,
        project_id: str,
        *,
        user_id: str | None,
        since_epoch: int | None = None,
        ticket_ids: Collection[str] | None = None,
    ) -> builtins.dict[str, builtins.list[dict[str, Any]]]:
        """Each ticket's stages in time order, starting with the one it was created in.

        Readable by any project member. Maps ticket ID to ``{"stage_id",
        "is_complete", "at", "created", "user_id", "session_id"}`` entries: who made
        each move. ``created`` marks the ticket's creation, missing for tickets
        created before stages were recorded.

        :param since_epoch: Only tickets created or updated at or after it, each with
            its whole history, so a move's previous stage and the ticket's creation
            are still there. ``None`` reads every ticket.
        :param ticket_ids: Only these tickets, e.g. one page of a list.

        With a move resolver set, entries come from the stage-move table and add
        ``member_key``; tickets are those with a move since *since_epoch*.
        """
        if self._ensure_moves_built(project_id, user_id):
            with self._session("list_ticket_stage_move_histories") as session:
                project = self._project(session, project_id, user_id)
                scope = (
                    SqlProjectTicketStageMove.workspace_id == project.workspace_id,
                    SqlProjectTicketStageMove.project_id == project.id,
                )
                stmt = select(SqlProjectTicketStageMove).where(*scope)
                if ticket_ids is not None:
                    stmt = stmt.where(
                        SqlProjectTicketStageMove.ticket_id.in_(
                            [_identifier(ticket_id) for ticket_id in ticket_ids]
                        )
                    )
                if since_epoch is not None:
                    active = (
                        select(SqlProjectTicketStageMove.ticket_id)
                        .where(*scope, SqlProjectTicketStageMove.moved_at >= since_epoch)
                        .distinct()
                    )
                    stmt = stmt.where(SqlProjectTicketStageMove.ticket_id.in_(active))
                histories: dict[str, builtins.list[dict[str, Any]]] = {}
                order = (SqlProjectTicketStageMove.ticket_id, SqlProjectTicketStageMove.position)
                for row in session.scalars(stmt.order_by(*order)):
                    histories.setdefault(row.ticket_id, []).append(
                        {
                            "stage_id": row.stage_id,
                            "is_complete": row.is_complete,
                            "at": row.moved_at,
                            "created": row.is_creation,
                            "user_id": row.user_id,
                            "session_id": row.session_id,
                            "member_key": row.member_key,
                        }
                    )
                return histories
        with self._session("list_ticket_stage_histories") as session:
            self._project(session, project_id, user_id)
            scope = (
                SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                SqlProjectTicketEvent.project_id == _identifier(project_id),
                SqlProjectTicketEvent.kind.in_((EVENT_CODES["created"], EVENT_CODES["updated"])),
            )
            stmt = select(SqlProjectTicketEvent).where(*scope)
            if ticket_ids is not None:
                stmt = stmt.where(
                    SqlProjectTicketEvent.ticket_id.in_(
                        [_identifier(ticket_id) for ticket_id in ticket_ids]
                    )
                )
            if since_epoch is not None:
                active = (
                    select(SqlProjectTicketEvent.ticket_id)
                    .where(*scope, SqlProjectTicketEvent.created_at >= since_epoch)
                    .distinct()
                )
                stmt = stmt.where(SqlProjectTicketEvent.ticket_id.in_(active))
            stmt = stmt.order_by(SqlProjectTicketEvent.ticket_id, SqlProjectTicketEvent.position)
            histories: dict[str, builtins.list[dict[str, Any]]] = {}
            for row in session.scalars(stmt):
                payload = row.payload or {}
                stage = payload.get("stage")
                if not isinstance(stage, dict) or not isinstance(stage.get("id"), str):
                    continue
                if row.kind == EVENT_CODES["updated"]:
                    changes = payload.get("changes")
                    if not isinstance(changes, dict) or "stage_id" not in changes:
                        continue
                elif row.ticket_id in histories:
                    continue
                histories.setdefault(row.ticket_id, []).append(
                    {
                        "stage_id": stage["id"],
                        "is_complete": stage.get("is_complete") is True,
                        "at": row.created_at,
                        "created": row.kind == EVENT_CODES["created"],
                        "user_id": row.user_id,
                        "session_id": row.session_id,
                    }
                )
            return histories

    def completed_since(
        self, project_id: str, since_epoch: int, *, user_id: str | None
    ) -> builtins.set[str]:
        """Tickets now in an end stage that finished at or after *since_epoch*.

        A ticket finished when it entered the end stages it's in now, so moving it between
        end stages, such as from Merged to Cancelled, keeps that date.
        """
        histories = self.stage_histories(project_id, user_id=user_id, since_epoch=since_epoch)
        return {
            ticket_id
            for ticket_id, history in histories.items()
            if (finished := _finished_at(history)) is not None and finished >= since_epoch
        }

    def activity_actors(
        self, project_id: str, *, user_id: str | None, since_epoch: int | None
    ) -> builtins.list[dict[str, Any]]:
        """Who created tickets and commented since *since_epoch*: no payloads.

        Readable by any project member. Rows are ``{"ticket_id", "kind", "user_id",
        "session_id", "created_at"}`` with ``kind`` ``"created"`` or ``"comment"``.
        """
        codes = {EVENT_CODES["created"]: "created", EVENT_CODES["comment"]: "comment"}
        with self._session("list_ticket_activity_actors") as session:
            self._project(session, project_id, user_id)
            stmt = select(
                SqlProjectTicketEvent.ticket_id,
                SqlProjectTicketEvent.kind,
                SqlProjectTicketEvent.user_id,
                SqlProjectTicketEvent.session_id,
                SqlProjectTicketEvent.created_at,
            ).where(
                SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                SqlProjectTicketEvent.project_id == _identifier(project_id),
                SqlProjectTicketEvent.kind.in_(tuple(codes)),
            )
            if since_epoch is not None:
                stmt = stmt.where(SqlProjectTicketEvent.created_at >= since_epoch)
            return [
                {
                    "ticket_id": ticket_id,
                    "kind": codes[kind],
                    "user_id": actor,
                    "session_id": session_id,
                    "created_at": created_at,
                }
                for ticket_id, kind, actor, session_id, created_at in session.execute(
                    stmt.order_by(SqlProjectTicketEvent.created_at)
                )
            ]

    def session_ticket_events(
        self, project_id: str, *, user_id: str | None, since_epoch: int | None
    ) -> builtins.list[tuple[str, str, int]]:
        """``(ticket_id, session_id, created_at)`` for each ticket event a session made."""
        with self._session("list_session_ticket_events") as session:
            self._project(session, project_id, user_id)
            stmt = select(
                SqlProjectTicketEvent.ticket_id,
                SqlProjectTicketEvent.session_id,
                SqlProjectTicketEvent.created_at,
            ).where(
                SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                SqlProjectTicketEvent.project_id == _identifier(project_id),
                SqlProjectTicketEvent.session_id.is_not(None),
            )
            if since_epoch is not None:
                stmt = stmt.where(SqlProjectTicketEvent.created_at >= since_epoch)
            return [tuple(row) for row in session.execute(stmt)]  # type: ignore[misc]

    def human_ticket_activity(
        self, project_id: str, *, user_id: str | None, since_epoch: int | None
    ) -> builtins.list[tuple[str, int]]:
        """``(user_id, created_at)`` for each ticket event a person made by hand, not an agent.

        Filing a ticket from another project's agent session (intake) is an agent's act, so
        an intake ticket's created event is left out; people's later edits to it count.
        """
        event, ticket = SqlProjectTicketEvent, SqlProjectTicket
        with self._session("list_human_ticket_activity") as session:
            self._project(session, project_id, user_id)
            stmt = (
                select(event.user_id, event.created_at)
                .join(
                    ticket,
                    and_(
                        ticket.workspace_id == event.workspace_id,
                        ticket.project_id == event.project_id,
                        ticket.id == event.ticket_id,
                    ),
                )
                .where(
                    event.workspace_id == current_workspace_id(),
                    event.project_id == _identifier(project_id),
                    event.session_id.is_(None),
                    event.agent_id.is_(None),
                    or_(
                        event.kind != EVENT_CODES["created"],
                        ticket.requested_by.is_(None),
                        ~ticket.requested_by.startswith(INTAKE_REQUESTER_PREFIX, autoescape=True),
                    ),
                )
            )
            if since_epoch is not None:
                stmt = stmt.where(event.created_at >= since_epoch)
            # Single-user mode records no user; that's the local person.
            return [(actor or "local", at) for actor, at in session.execute(stmt)]

    def ticket_session_links(
        self, project_id: str, *, user_id: str | None
    ) -> builtins.list[tuple[str, str, int]]:
        """``(ticket_id, session_id, linked_at)`` for each ticket-session link in the project."""
        with self._session("list_ticket_session_links") as session:
            self._project(session, project_id, user_id)
            stmt = select(
                SqlProjectTicketSession.ticket_id,
                SqlProjectTicketSession.session_id,
                SqlProjectTicketSession.created_at,
            ).where(
                SqlProjectTicketSession.workspace_id == current_workspace_id(),
                SqlProjectTicketSession.project_id == _identifier(project_id),
            )
            return [tuple(row) for row in session.execute(stmt)]  # type: ignore[misc]

    def ticket_stage_ages(
        self, project_id: str, *, user_id: str | None
    ) -> builtins.list[tuple[str, str | None, int]]:
        """Every ticket's ``(id, stage_id, updated_at)``, for stalled-work counts."""
        with self._session("list_ticket_stage_ages") as session:
            self._project(session, project_id, user_id)
            rows = session.execute(
                select(
                    SqlProjectTicket.id, SqlProjectTicket.stage_id, SqlProjectTicket.updated_at
                ).where(
                    SqlProjectTicket.workspace_id == current_workspace_id(),
                    SqlProjectTicket.project_id == _identifier(project_id),
                )
            ).all()
            return [(ticket_id, stage_id, updated_at) for ticket_id, stage_id, updated_at in rows]

    def assigned_ticket_ids(
        self, project_id: str, assignee: str, *, user_id: str | None
    ) -> builtins.set[str]:
        """IDs of the project's tickets labeled ``assignee: <assignee>`` (case-insensitive)."""
        wanted = assignee.strip().casefold()
        with self._session("list_assigned_ticket_ids") as session:
            self._project(session, project_id, user_id)
            rows = session.execute(
                select(SqlProjectTicket.id, SqlProjectTicket.labels).where(
                    SqlProjectTicket.workspace_id == current_workspace_id(),
                    SqlProjectTicket.project_id == _identifier(project_id),
                )
            )
            return {
                ticket_id
                for ticket_id, labels in rows
                if any(
                    label.get("key") == "assignee"
                    and str(label.get("value") or "").strip().casefold() == wanted
                    for label in labels or ()
                )
            }

    def label_values(
        self, project_id: str, keys: Collection[str], *, user_id: str | None
    ) -> builtins.dict[str, tuple[str | None, builtins.dict[str, str]]]:
        """Each ticket carrying any of *keys*: its current stage and those labels' values."""
        wanted = set(keys)
        with self._session("list_ticket_label_values") as session:
            self._project(session, project_id, user_id)
            rows = session.execute(
                select(
                    SqlProjectTicket.id, SqlProjectTicket.stage_id, SqlProjectTicket.labels
                ).where(
                    SqlProjectTicket.workspace_id == current_workspace_id(),
                    SqlProjectTicket.project_id == _identifier(project_id),
                )
            )
            found: dict[str, tuple[str | None, dict[str, str]]] = {}
            for ticket_id, stage_id, labels in rows:
                values = {
                    label["key"]: str(label.get("value") or "").strip()
                    for label in labels or ()
                    if isinstance(label, dict) and label.get("key") in wanted
                }
                if values:
                    found[ticket_id] = (stage_id, values)
            return found

    def label_keys(
        self, project_id: str, *, user_id: str | None, limit: int
    ) -> tuple[builtins.list[tuple[str, int]], bool]:
        """The label keys the project's tickets use, by key, each with how many distinct values
        it has on unfinished tickets: the lanes grouping by it makes. At most *limit* of the
        most used keys, and whether more exist.

        Not in production yet: the production data store can't serve this aggregate cheaply,
        so expect to add a production version of this listing later."""
        tickets: Counter[str] = Counter()
        values: dict[str, set[str]] = {}
        with self._session("list_ticket_label_keys") as session:
            project = self._project(session, project_id, user_id)
            finished = {stage.id for stage in _stages(project).stages if stage.is_complete}
            rows = session.execute(
                select(SqlProjectTicket.stage_id, SqlProjectTicket.labels).where(
                    SqlProjectTicket.workspace_id == current_workspace_id(),
                    SqlProjectTicket.project_id == _identifier(project_id),
                )
            )
            for stage_id, labels in rows:
                open_ticket = (stage_id or "open") not in finished
                keys: set[str] = set()
                for label in labels or ():
                    if not isinstance(label, dict) or not isinstance(label.get("key"), str):
                        continue
                    key = label["key"]
                    keys.add(key)
                    found = values.setdefault(key, set())
                    # The board makes one lane per value, matched in any letter case.
                    value = str(label.get("value") or "").strip().lower()
                    if open_ticket and value:
                        found.add(value)
                tickets.update(keys)
        most_used = sorted(tickets, key=lambda key: (-tickets[key], key))[:limit]
        return [(key, len(values[key])) for key in sorted(most_used)], len(tickets) > limit

    def ticket_commit_shas(self, project_id: str, *, user_id: str | None) -> builtins.set[str]:
        """Full commit SHAs in the project's tickets' ``verified`` and ``approved`` labels."""
        return {
            value.lower()
            for _stage, values in self.label_values(
                project_id, ("verified", "approved"), user_id=user_id
            ).values()
            for value in values.values()
            if re.fullmatch(r"[0-9a-fA-F]{40}", value)
        }

    def commit_line_stats(
        self, project_id: str, shas: Collection[str], *, user_id: str | None
    ) -> builtins.dict[str, dict[str, int]]:
        """Stored line counts for *shas*, by SHA; SHAs without a row are omitted."""
        wanted = sorted({sha.lower() for sha in shas})
        if not wanted:
            return {}
        with self._session("read_commit_line_stats") as session:
            self._project(session, project_id, user_id)
            found: dict[str, dict[str, int]] = {}
            for batch in batched(wanted, 500):
                rows = session.scalars(
                    select(SqlProjectCommitLineStats).where(
                        SqlProjectCommitLineStats.workspace_id == current_workspace_id(),
                        SqlProjectCommitLineStats.project_id == _identifier(project_id),
                        SqlProjectCommitLineStats.sha.in_(batch),
                    )
                )
                for row in rows:
                    found[row.sha] = {
                        "added": row.added,
                        "removed": row.removed,
                        "raw_added": row.raw_added,
                        "raw_removed": row.raw_removed,
                        "files": row.files,
                    }
            return found

    def record_commit_line_stats(
        self,
        project_id: str,
        stats: builtins.list[dict[str, Any]],
        *,
        user_id: str | None,
        allowed_shas: Collection[str],
    ) -> int:
        """Store line counts for SHAs in *allowed_shas* that have none yet; returns how many.

        A commit's counts never change, so an existing row is kept as it is.
        """
        allowed = {sha.lower() for sha in allowed_shas}
        incoming = {
            str(row["sha"]).lower(): row for row in stats if str(row["sha"]).lower() in allowed
        }
        if not incoming:
            return 0

        def write(session: Session) -> int:
            self._project(session, project_id, user_id)
            existing = set(
                session.scalars(
                    select(SqlProjectCommitLineStats.sha).where(
                        SqlProjectCommitLineStats.workspace_id == current_workspace_id(),
                        SqlProjectCommitLineStats.project_id == _identifier(project_id),
                        SqlProjectCommitLineStats.sha.in_(sorted(incoming)),
                    )
                )
            )
            now = now_epoch()
            added = 0
            for sha, row in sorted(incoming.items()):
                if sha in existing:
                    continue
                session.add(
                    SqlProjectCommitLineStats(
                        workspace_id=current_workspace_id(),
                        project_id=_identifier(project_id),
                        sha=sha,
                        added=int(row["added"]),
                        removed=int(row["removed"]),
                        raw_added=int(row["raw_added"]),
                        raw_removed=int(row["raw_removed"]),
                        files=int(row["files"]),
                        recorded_at=now,
                    )
                )
                added += 1
            return added

        return run_write_transaction(self._session, "record_commit_line_stats", write)

    def ticket_titles(
        self, project_id: str, ticket_ids: builtins.list[str], *, user_id: str | None
    ) -> dict[str, str]:
        """Titles by ticket ID for the given tickets in one project; unknown IDs are omitted."""
        if not ticket_ids:
            return {}
        with self._session("list_ticket_titles") as session:
            self._project(session, project_id, user_id)
            rows = session.execute(
                select(SqlProjectTicket.id, SqlProjectTicket.title).where(
                    SqlProjectTicket.workspace_id == current_workspace_id(),
                    SqlProjectTicket.project_id == _identifier(project_id),
                    SqlProjectTicket.id.in_([_identifier(ticket_id) for ticket_id in ticket_ids]),
                )
            ).all()
            return dict(row._tuple() for row in rows)

    @classmethod
    def _human_asks(cls, session: Session, ticket: SqlProjectTicket) -> builtins.list[_HumanAsk]:
        return cls._human_asks_for(session, ticket, ticket.id)

    @staticmethod
    def _human_asks_for(
        session: Session, owner: SqlProject | SqlProjectTicket, ticket_id: str
    ) -> builtins.list[_HumanAsk]:
        project_id = owner.id if isinstance(owner, SqlProject) else owner.project_id

        def load() -> builtins.list[_HumanAsk]:
            rows = session.scalars(
                select(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.workspace_id == owner.workspace_id,
                    SqlProjectTicketEvent.project_id == project_id,
                    SqlProjectTicketEvent.ticket_id == ticket_id,
                    SqlProjectTicketEvent.kind.in_(NEW_UPDATE_KINDS),
                )
                .order_by(SqlProjectTicketEvent.position)
            ).all()
            return _human_asks(builtins.list(rows))

        return _remembered(session, ("asks", owner.workspace_id, project_id, ticket_id), load)

    @staticmethod
    def _human_asks_by_ticket(
        session: Session, project: SqlProject, ticket_ids: Collection[str]
    ) -> dict[str, builtins.list[_HumanAsk]]:
        """Several tickets' ask histories in one read; also remembered for this read.

        Outside one read's :func:`_ask_reads_once` scope nobody needs the events
        themselves, so a ticket whose events haven't changed since an earlier read
        reuses that read's history instead of loading and decoding them again.
        """
        ids = sorted(set(ticket_ids))
        if not ids:
            return {}
        memo = session.info.get(_ASK_READS)
        asks: dict[str, builtins.list[_HumanAsk]] = {}
        positions: dict[str, int] = {}
        if memo is None:
            positions = {
                str(ticket_id): int(next_position)
                for ticket_id, next_position in session.execute(
                    select(SqlProjectTicket.id, SqlProjectTicket.next_event_position).where(
                        SqlProjectTicket.workspace_id == project.workspace_id,
                        SqlProjectTicket.project_id == project.id,
                        SqlProjectTicket.id.in_(ids),
                    )
                )
            }
            with _ask_history_lock:
                for ticket_id in ids:
                    key = (project.workspace_id, project.id, ticket_id)
                    cached = _ask_history.get(key)
                    if cached is not None and cached[0] == positions.get(ticket_id):
                        _ask_history.move_to_end(key)
                        asks[ticket_id] = [replace(ask) for ask in cached[1]]
        missing = [ticket_id for ticket_id in ids if ticket_id not in asks]
        if not missing:
            return asks
        rows_by_ticket: dict[str, builtins.list[SqlProjectTicketEvent]] = {
            ticket_id: [] for ticket_id in missing
        }
        for row in session.scalars(
            select(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == project.workspace_id,
                SqlProjectTicketEvent.project_id == project.id,
                SqlProjectTicketEvent.ticket_id.in_(missing),
                SqlProjectTicketEvent.kind.in_(NEW_UPDATE_KINDS),
            )
            .order_by(SqlProjectTicketEvent.ticket_id, SqlProjectTicketEvent.position)
        ):
            rows_by_ticket[row.ticket_id].append(row)
        loaded = {ticket_id: _human_asks(rows) for ticket_id, rows in rows_by_ticket.items()}
        asks.update(loaded)
        if memo is None:
            with _ask_history_lock:
                for ticket_id, ticket_asks in loaded.items():
                    if ticket_id not in positions:
                        continue
                    key = (project.workspace_id, project.id, ticket_id)
                    _ask_history[key] = (
                        positions[ticket_id],
                        tuple(replace(ask) for ask in ticket_asks),
                    )
                    _ask_history.move_to_end(key)
                while len(_ask_history) > _ASK_HISTORY_MAX:
                    _ask_history.popitem(last=False)
        if memo is not None:
            for ticket_id, ticket_asks in asks.items():
                memo[("asks", project.workspace_id, project.id, ticket_id)] = ticket_asks
                memo[("update_events", project.workspace_id, project.id, ticket_id)] = (
                    rows_by_ticket[ticket_id]
                )
        return asks

    @staticmethod
    def _open_ask_reads_by_ticket(
        session: Session, project: SqlProject, tickets: Collection[SqlProjectTicket]
    ) -> None:
        """Load what each ticket's open ask reads, for several tickets in two reads.

        That is the event that raised it, people's events since, and the raising
        session's newest comments, which hold its question. Each is remembered for this
        read, under the key the per-ticket helper looks for. Call after
        :meth:`_human_asks_by_ticket`, inside :func:`_ask_reads_once`.
        """
        memo = session.info.get(_ASK_READS)
        if memo is None:
            return
        workspace, project_id = project.workspace_id, project.id
        open_asks: dict[str, builtins.list[_HumanAsk]] = {}
        for ticket in tickets:
            asks = memo.get(("asks", workspace, project_id, ticket.id))
            if _has_needs_human(ticket.labels) and asks and asks[-1].end is None:
                open_asks[ticket.id] = asks
        if not open_asks:
            return
        event = SqlProjectTicketEvent
        scope = (event.workspace_id == workspace, event.project_id == project_id)
        by_person = (event.session_id.is_(None), event.agent_id.is_(None))
        person_kinds = (*NEW_UPDATE_KINDS, *NEW_COMMENT_KINDS)
        since: dict[str, builtins.list[SqlProjectTicketEvent]] = {tid: [] for tid in open_asks}
        for chunk in batched(open_asks.items(), OPEN_ASK_READ_CHUNK):
            for row in session.scalars(
                select(event)
                .where(
                    *scope,
                    or_(
                        *(
                            and_(
                                event.ticket_id == ticket_id,
                                or_(
                                    event.position == asks[-1].start,
                                    and_(
                                        event.position >= asks[-1].start,
                                        *by_person,
                                        event.kind.in_(person_kinds),
                                    ),
                                ),
                            )
                            for ticket_id, asks in chunk
                        )
                    ),
                )
                .order_by(event.ticket_id, event.position)
            ):
                memo[("event", workspace, project_id, row.ticket_id, row.position)] = row
                if row.session_id is None and row.agent_id is None and row.kind in person_kinds:
                    since[row.ticket_id].append(row)
        for ticket_id, rows in since.items():
            start = open_asks[ticket_id][-1].start
            memo[("person_events_since", workspace, project_id, ticket_id, start)] = rows
            memo.setdefault(("event", workspace, project_id, ticket_id, start), None)
        # The raising session's newest comments, which :meth:`_read_latest_ask_position` scans.
        scans: dict[str, tuple[str, int | None]] = {}
        for ticket_id, asks in open_asks.items():
            raiser = asks[-1].session_id
            if raiser is not None:
                scans[ticket_id] = (raiser, asks[-2].end if len(asks) > 1 else None)
        if not scans:
            return
        newest: dict[str, builtins.list[SqlProjectTicketEvent]] = {tid: [] for tid in scans}
        for chunk in batched(scans.items(), OPEN_ASK_READ_CHUNK):
            raisers_comments = []
            for ticket_id, (raiser, previous_end) in chunk:
                since_previous = () if previous_end is None else (event.position > previous_end,)
                raisers_comments.append(
                    and_(event.ticket_id == ticket_id, event.session_id == raiser, *since_previous)
                )
            newest_first = (
                func.row_number()
                .over(partition_by=event.ticket_id, order_by=event.position.desc())
                .label("rank")
            )
            ranked = (
                select(event, newest_first)
                .where(*scope, event.kind.in_(NEW_COMMENT_KINDS), or_(*raisers_comments))
                .subquery()
            )
            recent = aliased(event, ranked)
            for row in session.scalars(
                select(recent)
                .where(ranked.c.rank <= ASK_QUESTION_SCAN)
                .order_by(recent.ticket_id, recent.position.desc())
            ):
                memo[("event", workspace, project_id, row.ticket_id, row.position)] = row
                newest[row.ticket_id].append(row)
        for ticket_id, rows in newest.items():
            raiser, previous_end = scans[ticket_id]
            memo[
                ("raiser_newest_comments", workspace, project_id, ticket_id, raiser, previous_end)
            ] = rows

    @staticmethod
    def _ticket_event_at(
        session: Session, ticket: SqlProjectTicket, position: int
    ) -> SqlProjectTicketEvent | None:
        """The ticket's event at *position*, remembered for this read."""
        return _remembered(
            session,
            ("event", ticket.workspace_id, ticket.project_id, ticket.id, position),
            lambda: session.scalar(
                select(SqlProjectTicketEvent).where(
                    SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
                    SqlProjectTicketEvent.project_id == ticket.project_id,
                    SqlProjectTicketEvent.ticket_id == ticket.id,
                    SqlProjectTicketEvent.position == position,
                )
            ),
        )

    def _answers_open_ask(
        self, session: Session, project: SqlProject, ticket: SqlProjectTicket, actor: TicketActor
    ) -> bool:
        """Whether a person's comment answers the ticket's open needs-human ask.

        Mirrors the Inbox: the commenter must be someone the ask is routed to, and a
        person's follow-up on their own ask doesn't answer it.
        """
        if actor.session_id is not None or actor.agent_id is not None:
            return False
        if not _has_needs_human(ticket.labels):
            return False
        routing_project = SimpleNamespace(
            user_id=project.user_id, config=_decode_config(project.config)
        )
        _, _, answerers, _ = self._ask_routing(session, routing_project, ticket)
        if not lists_user(answerers, actor.user_id):
            return False
        asks = self._human_asks(session, ticket)
        if asks and asks[-1].end is None and asks[-1].session_id is None:
            raised = session.scalar(
                select(SqlProjectTicketEvent).where(
                    SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
                    SqlProjectTicketEvent.project_id == ticket.project_id,
                    SqlProjectTicketEvent.ticket_id == ticket.id,
                    SqlProjectTicketEvent.position == asks[-1].start,
                )
            )
            if (
                raised is not None
                and raised.agent_id is None
                and lists_user({raised.user_id}, actor.user_id)
            ):
                return False
        return True

    @staticmethod
    def _sign_offs_left(
        project: SqlProject, ticket: SqlProjectTicket, labels: list[dict[str, Any]] | None
    ) -> list[str]:
        from omnigent.server.product_approval import pending_sign_offs

        routing_project = SimpleNamespace(
            user_id=project.user_id, config=_decode_config(project.config)
        )
        return pending_sign_offs(routing_project, labels, ticket.requested_by)

    def _clear_answered_ask(
        self,
        session: Session,
        project: SqlProject,
        ticket: SqlProjectTicket,
        actor: TicketActor,
        *,
        by_label: str | None = None,
    ) -> None:
        """Drop needs-human after the comment or sign-off label that answered it.

        The agent can add it back. The answering event carries the notification, so
        this label change wakes no one.
        """
        labels = [
            label
            for label in ticket.labels or []
            if not (isinstance(label, dict) and label.get("key") == NEEDS_HUMAN_LABEL)
        ]
        ticket.labels = labels
        self._append(
            session,
            project,
            ticket,
            actor,
            "updated",
            {
                "changes": {"labels": labels},
                **({"cleared_by_label": by_label} if by_label else {"cleared_by_comment": True}),
            },
            quiet=True,
        )

    def _comment_audience(
        self,
        session: Session,
        project: SqlProject,
        ticket: SqlProjectTicket,
        actor: TicketActor,
        requested: str | None,
        *,
        adds_needs_human: bool = False,
    ) -> str:
        if requested is not None:
            return requested
        audience = _author_audience(
            actor.session_id, actor.agent_id, _orchestrator_session_id(session, project)
        )
        if audience == "human" or adds_needs_human:
            return "human"
        # A worker answering a person's comment on its ticket is talking to that person.
        if session.scalar(
            select(SqlProjectTicketEvent.id)
            .where(
                SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
                SqlProjectTicketEvent.project_id == ticket.project_id,
                SqlProjectTicketEvent.ticket_id == ticket.id,
                SqlProjectTicketEvent.notification_state == NOTIFICATION_AWAITING_WORKER,
            )
            .limit(1)
        ):
            return "human"
        # A worker that raised needs-human is talking to the human until it is cleared.
        if _has_needs_human(ticket.labels):
            asks = self._human_asks(session, ticket)
            if asks and asks[-1].covers(actor.session_id, ticket.next_event_position):
                return "human"
        return audience

    def create(
        self,
        project_id: str,
        body: CreateTicket,
        actor: TicketActor,
        *,
        requested_by: str | None = None,
        source: dict[str, Any] | None = None,
        mentions: builtins.list[dict[str, str]] | None = None,
        cc: builtins.list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Create a ticket; ``requested_by`` defaults to the creating user and never changes.

        ``body.owner_id`` hands the new ticket to another project person; it must name the
        project's owner or a shared member. Naming the requester leaves it unset.

        :param source: Where an intake ticket from another project came from, recorded on
            its created event: ``project_id``, ``project_name`` and ``session_id``.
        :param mentions: The personas the description @mentions, as on a comment.
        :param cc: The people the description cc's, listed in their Inbox as on a comment.
        """

        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            configuration = _stages(project)
            stage = configuration.stages[0]
            now = now_epoch()
            requester = requested_by or actor.user_id
            owner = _new_owner(session, project, body.owner_id) if body.owner_id else None
            if owner is not None and same_user_id(owner, requester):
                owner = None
            row = SqlProjectTicket(
                workspace_id=current_workspace_id(),
                project_id=project.id,
                id=uuid.uuid4().hex,
                title=body.title,
                description=body.description,
                status=LEGACY_STATUS_CODES.get(stage.id, 0),
                stage_id=stage.id,
                labels=[label.model_dump(exclude_none=True) for label in body.labels],
                latest_update="Created the ticket",
                comment_count=0,
                next_event_position=0,
                requested_by=requester,
                owner_id=owner,
                number=self._next_ticket_number(session),
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            person = actor.session_id is None and actor.agent_id is None
            signed = _sign_offs_given([], row.labels) if person else []
            self._append(
                session,
                project,
                row,
                actor,
                "created",
                {
                    **body.model_dump(exclude_none=True, exclude={"owner_id"}),
                    **({"owner_id": owner} if owner else {}),
                    **({"sign_off": _sign_off_record(signed, actor)} if signed else {}),
                    "stage": _stage_snapshot(stage),
                    **({"source": source} if source else {}),
                    **({"mentions": mentions} if mentions else {}),
                    **({"cc": cc} if cc else {}),
                },
            )
            return {**_ticket(row), "waiting_on": self._waiting_on(session, project, row)}

        return run_write_transaction(self._write, "create_ticket", write)

    def requested_tickets(
        self, project_id: str, *, user_id: str | None, since_epoch: int | None
    ) -> builtins.list[dict[str, Any]]:
        """Tickets created since *since_epoch*, with who requested each, oldest first.

        Readable by any project member. Rows are ``{"ticket_id", "requested_by",
        "created_at"}``; ``requested_by`` is the person the work is for.
        """
        with self._session("list_requested_tickets") as session:
            project = self._project(session, project_id, user_id)
            stmt = select(
                SqlProjectTicket.id, SqlProjectTicket.requested_by, SqlProjectTicket.created_at
            ).where(
                SqlProjectTicket.workspace_id == project.workspace_id,
                SqlProjectTicket.project_id == project.id,
            )
            if since_epoch is not None:
                stmt = stmt.where(SqlProjectTicket.created_at >= since_epoch)
            return [
                {"ticket_id": ticket_id, "requested_by": requested_by, "created_at": created_at}
                for ticket_id, requested_by, created_at in session.execute(
                    stmt.order_by(SqlProjectTicket.created_at)
                )
            ]

    def count_requested_since(
        self, project_id: str, requested_by: str, since: int, *, user_id: str | None
    ) -> int:
        """How many of the project's tickets *requested_by* filed at or after *since*."""
        with self._session("count_requested_tickets") as session:
            project = self._project(session, project_id, user_id)
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(SqlProjectTicket)
                    .where(
                        SqlProjectTicket.workspace_id == project.workspace_id,
                        SqlProjectTicket.project_id == project.id,
                        SqlProjectTicket.requested_by == requested_by,
                        SqlProjectTicket.created_at >= since,
                    )
                )
                or 0
            )

    def get(self, project_id: str, ticket_id: str, *, user_id: str | None) -> dict[str, Any]:
        with self._session("get_ticket") as session:
            project = self._project(session, project_id, user_id)
            row = self._row(session, project_id, ticket_id)
            complete = _stage(_stages(project), _stage_id(row)).is_complete
            final_update = self._final_update(session, row) if complete else None
            return {
                **_ticket(row),
                "waiting_on": self._waiting_on(session, project, row),
                "final_update": final_update,
                "needs_final_update": complete and final_update is None,
            }

    @staticmethod
    def _final_update(session: Session, ticket: SqlProjectTicket) -> dict[str, Any] | None:
        """The latest final update since the ticket last entered its completed stage."""
        # Payloads are encrypted, so replay this ticket's edits and comments here.
        rows = session.scalars(
            select(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
                SqlProjectTicketEvent.project_id == ticket.project_id,
                SqlProjectTicketEvent.ticket_id == ticket.id,
                SqlProjectTicketEvent.kind.in_((*NEW_UPDATE_KINDS, *NEW_COMMENT_KINDS)),
            )
            .order_by(SqlProjectTicketEvent.position.desc())
        )
        for row in rows:
            if _reopens(row):
                return None
            if row.kind in NEW_COMMENT_KINDS and row.payload.get("final") is True:
                return {
                    "event_id": row.id,
                    "position": row.position,
                    "text": row.payload.get("text", ""),
                    "user_id": row.user_id,
                    "session_id": row.session_id,
                    "created_at": row.created_at,
                }
        return None

    @staticmethod
    def _latest_comments(
        session: Session, project: SqlProject, tickets: builtins.list[SqlProjectTicket]
    ) -> dict[str, dict[str, Any]]:
        """Each ticket's newest comment by a person or for the human, for its card.

        Unlike ``latest_update``, stage moves and label edits don't replace it. Payloads
        are encrypted, so only each ticket's newest few comments are read and decoded.
        """
        if not tickets:
            return {}
        event = SqlProjectTicketEvent
        newest_first = (
            func.row_number()
            .over(partition_by=event.ticket_id, order_by=event.position.desc())
            .label("rank")
        )
        ranked = (
            select(event, newest_first)
            .where(
                event.workspace_id == project.workspace_id,
                event.project_id == project.id,
                event.ticket_id.in_([ticket.id for ticket in tickets]),
                event.kind.in_(NEW_COMMENT_KINDS),
            )
            .subquery()
        )
        recent = aliased(event, ranked)
        rows = session.scalars(
            select(recent)
            .where(ranked.c.rank <= LATEST_COMMENT_SCAN)
            .order_by(recent.ticket_id, recent.position.desc())
        )
        orchestrator_session_id = _orchestrator_session_id(session, project)
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row.ticket_id in latest:
                continue
            by_person = row.session_id is None and row.agent_id is None
            payload = row.payload
            if by_person or _note_audience(row, payload, orchestrator_session_id) == "human":
                latest[row.ticket_id] = {
                    "text": str(payload.get("text", ""))[:LATEST_COMMENT_MAX_CHARS],
                    "user_id": row.user_id,
                    "session_id": row.session_id,
                    "by_person": by_person,
                    "position": row.position,
                    "created_at": row.created_at,
                }
        return latest

    def list(
        self,
        project_id: str,
        *,
        user_id: str | None,
        stage_id: str | None = None,
        after: str | None = None,
        limit: int = 50,
        owned_by: str | None = None,
        ticket_ids: Collection[str] | None = None,
        updated_since: int | None = None,
    ) -> dict[str, Any]:
        """List a page of tickets, optionally only one stage, one owner's or some IDs.

        With *updated_since*, only tickets whose last change (a comment, label, stage move
        or edit) was at or after that Unix time, in any stage, completed ones included.
        """
        limit = max(1, min(limit, TICKET_PAGE_MAX))
        workspace_id = current_workspace_id()
        # Read before the transaction starts, so a write committed after this point either
        # shows in the rows read below or changes the version, and the page isn't kept.
        shareable = ticket_ids is None and updated_since is None
        version = _ticket_version(workspace_id, _identifier(project_id)) if shareable else 0
        with self._session("list_tickets") as session:
            # The caller's own access is checked on every read, kept page or not.
            project = self._project(session, project_id, user_id)
            configuration = _stages(project)
            if stage_id is not None:
                _stage(configuration, stage_id)

            def build() -> dict[str, Any]:
                rows = self._stage_rows(
                    session,
                    project,
                    stage_id,
                    after=self._row(session, project_id, after) if after is not None else None,
                    limit=limit + 1,
                    owned_by=owned_by,
                    ticket_ids=ticket_ids,
                    updated_since=updated_since,
                )
                latest_comments = self._latest_comments(session, project, rows[:limit])
                with _ask_reads_once(session):
                    asked = [row for row in rows[:limit] if _has_needs_human(row.labels)]
                    self._human_asks_by_ticket(session, project, [row.id for row in asked])
                    self._open_ask_reads_by_ticket(session, project, asked)
                    data = [
                        {
                            **_ticket(row),
                            "waiting_on": self._waiting_on(session, project, row),
                            "latest_comment": latest_comments.get(row.id),
                        }
                        for row in rows[:limit]
                    ]
                page: dict[str, Any] = {
                    **configuration.model_dump(),
                    "data": data,
                    "has_more": len(rows) > limit,
                    "last_id": rows[min(limit, len(rows)) - 1].id if rows else None,
                }
                if after is None:
                    # The first page carries the full match count, so a board lane can show
                    # its real size without paging through every ticket.
                    page["total"] = (
                        self._stage_count(
                            session,
                            project,
                            stage_id,
                            owned_by=owned_by,
                            ticket_ids=ticket_ids,
                            updated_since=updated_since,
                        )
                        if page["has_more"]
                        else len(page["data"])
                    )
                return page

            if not shareable:
                return build()
            board = hashlib.blake2b((project.config or "").encode(), digest_size=16).digest()
            key = (workspace_id, project.id, project.user_id, board)
            key += (stage_id, after, limit, owned_by)
            kept = _kept_lane(key, version)
            if kept is not None:
                return kept
            # Members whose lanes a write made stale together wait for one build.
            page = _lane_flights.run((key, version), build)
        _keep_lane(key, version, page)
        return _copy_page(page)

    def search(
        self,
        project_id: str,
        query: str,
        *,
        user_id: str | None,
        after: str | None = None,
        limit: int = SEARCH_PAGE_DEFAULT,
        scan_limit: int = SEARCH_SCAN_MAX,
    ) -> dict[str, Any]:
        """A page of the project's tickets matching every word of *query*, newest first.

        Titles, descriptions and comments are encrypted at rest, so the database can't
        match them: tickets are read in ``updated_at`` order, newest first, in bounded
        batches, and matched here. A page stops after *limit* matches or *scan_limit*
        tickets read, whichever comes first, so a search of a large board stays bounded.
        ``last_id`` resumes the walk after the last ticket the page read; ``has_more``
        says older tickets are left, even when this page matched none of them.

        Each match carries ``match``: where the first word hit (``title``,
        ``description``, ``comment``, ``label``, ``number`` or ``id``) and a short
        ``snippet``. A search for one ticket reference, such as ``T-412``, finds that
        ticket by its number first, however old it is.
        """
        terms = search_terms(query)
        if not terms:
            raise OmnigentError("Search needs at least one word", code=ErrorCode.INVALID_INPUT)
        limit = max(1, min(limit, TICKET_PAGE_MAX))
        scan_limit = max(1, min(scan_limit, SEARCH_SCAN_MAX))
        with self._session("search_tickets") as session:
            project = self._project(session, project_id, user_id)
            cursor = self._row(session, project_id, after) if after is not None else None
            order = (SqlProjectTicket.updated_at, SqlProjectTicket.id)
            matches: builtins.list[dict[str, Any]] = []
            # The ticket a reference such as T-412 names tops the first page, and only it.
            number = parse_ticket_number(query)
            numbered = (
                session.scalar(
                    select(SqlProjectTicket).where(
                        SqlProjectTicket.workspace_id == project.workspace_id,
                        SqlProjectTicket.project_id == project.id,
                        SqlProjectTicket.number == number,
                    )
                )
                if number is not None
                else None
            )
            if numbered is not None and after is None:
                matches.append({**_ticket(numbered), "match": {"field": "number", "snippet": ""}})
            # The ticket found by its number comes on top of the page's *limit*.
            pinned = len(matches)
            scanned = 0
            last: SqlProjectTicket | None = cursor
            exhausted = False
            while len(matches) - pinned < limit and scanned < scan_limit:
                stmt = select(SqlProjectTicket).where(
                    SqlProjectTicket.workspace_id == project.workspace_id,
                    SqlProjectTicket.project_id == project.id,
                )
                if last is not None:
                    stmt = stmt.where(
                        keyset_after(
                            self._dialect_name,
                            order,
                            (last.updated_at, last.id),
                            descending=True,
                        )
                    )
                size = min(SEARCH_BATCH, scan_limit - scanned)
                batch = builtins.list(
                    session.scalars(
                        stmt.order_by(*(column.desc() for column in order)).limit(size)
                    )
                )
                if not batch:
                    exhausted = True
                    break
                misses: dict[str, SqlProjectTicket] = {}
                found: dict[str, dict[str, str]] = {}
                for row in batch:
                    hit = _ticket_match(row, terms)
                    if hit is None:
                        misses[row.id] = row
                    else:
                        found[row.id] = hit
                found.update(self._comment_matches(session, project, misses, terms))
                for row in batch:
                    scanned += 1
                    last = row
                    if row.id in found and (numbered is None or row.id != numbered.id):
                        matches.append({**_ticket(row), "match": found[row.id]})
                        if len(matches) - pinned >= limit:
                            break
                if len(batch) < size and last is batch[-1]:
                    # A short batch, read to its end, reached the board's oldest ticket.
                    exhausted = True
                    break
            has_more = not exhausted
            if has_more and last is not None:
                # Peek: a page that ended on the oldest ticket has nothing left.
                has_more = (
                    session.scalar(
                        select(SqlProjectTicket.id)
                        .where(
                            SqlProjectTicket.workspace_id == project.workspace_id,
                            SqlProjectTicket.project_id == project.id,
                            keyset_after(
                                self._dialect_name,
                                order,
                                (last.updated_at, last.id),
                                descending=True,
                            ),
                        )
                        .limit(1)
                    )
                    is not None
                )
            return {
                **_stages(project).model_dump(),
                "data": matches,
                "has_more": has_more,
                "last_id": last.id if has_more and last is not None else None,
                "scanned": scanned,
            }

    @staticmethod
    def _comment_matches(
        session: Session,
        project: SqlProject,
        tickets: dict[str, SqlProjectTicket],
        terms: builtins.list[str],
    ) -> dict[str, dict[str, str]]:
        """The tickets whose own fields (title, description, labels, ID) and comments
        together hold every term.

        Reads comments only for tickets their own fields didn't already match, at most
        ``SEARCH_COMMENT_SCAN`` per ticket, newest first.
        """
        if not tickets:
            return {}
        event = SqlProjectTicketEvent
        newest_first = (
            func.row_number()
            .over(partition_by=event.ticket_id, order_by=event.position.desc())
            .label("rank")
        )
        ranked = (
            select(event.ticket_id, event.payload, newest_first)
            .where(
                event.workspace_id == project.workspace_id,
                event.project_id == project.id,
                event.ticket_id.in_(builtins.list(tickets)),
                event.kind.in_(NEW_COMMENT_KINDS),
            )
            .subquery()
        )
        comments: dict[str, builtins.list[str]] = {}
        for ticket_id, payload in session.execute(
            select(ranked.c.ticket_id, ranked.c.payload).where(
                ranked.c.rank <= SEARCH_COMMENT_SCAN
            )
        ):
            text = payload.get("text") if isinstance(payload, dict) else None
            if isinstance(text, str) and text:
                comments.setdefault(ticket_id, []).append(text)
        found: dict[str, dict[str, str]] = {}
        for ticket_id, texts in comments.items():
            row = tickets[ticket_id]
            folded = [text.casefold() for text in texts]
            # Every term must hit the ticket's own fields or a comment; the snippet points
            # at the comment holding the first term its own fields lack.
            snippet: str | None = None
            for term in terms:
                if _own_hit(row, term) is not None:
                    continue
                at = next((index for index, text in enumerate(folded) if term in text), None)
                if at is None:
                    break
                if snippet is None:
                    snippet = search_snippet(texts[at], term)
            else:
                if snippet is not None:
                    found[ticket_id] = {"field": "comment", "snippet": snippet}
        return found

    def summary(
        self,
        project_id: str,
        *,
        user_id: str | None,
        created_after: int | None = None,
        include_responses: bool = True,
    ) -> dict[str, Any]:
        """Summarize the board: open human requests and, for new-ticket badges, ticket creation.

        :param created_after: Epoch seconds; when set, also count tickets created after it.
        :param include_responses: False skips the label scan behind ``needs_response_count``,
            leaving only the indexed creation fields.
        """
        workspace_id = current_workspace_id()
        # Read before the transaction starts, as for lanes: a write committed after this
        # either shows in the scan or changes the version, and the scan isn't kept.
        version = _ticket_version(workspace_id, _identifier(project_id))
        with self._session("ticket_response_summary") as session:
            # The caller's own access is checked on every read, kept scan or not.
            project = self._project(session, project_id, user_id)
            in_project = (
                SqlProjectTicket.workspace_id == project.workspace_id,
                SqlProjectTicket.project_id == project.id,
            )

            def scan() -> dict[str, Any]:
                # Labels are encrypted; bound the read to the newest tickets and report
                # partial counts. Without responses, only the indexed creation times.
                columns = (SqlProjectTicket.created_at,) + (
                    (SqlProjectTicket.labels,) if include_responses else ()
                )
                rows = session.execute(
                    select(*columns)
                    .where(*in_project)
                    .order_by(SqlProjectTicket.created_at.desc(), SqlProjectTicket.id.desc())
                    .limit(TICKET_SUMMARY_SCAN_MAX + 1)
                ).all()
                scanned: dict[str, Any] = {"created_ats": tuple(row.created_at for row in rows)}
                if include_responses:
                    scanned["needs_response_count"] = sum(
                        any(label.get("key") == "needs-human" for label in row.labels)
                        for row in rows[:TICKET_SUMMARY_SCAN_MAX]
                    )
                return scanned

            # The scan is the same for every member, so one serves them all until a write.
            key = (workspace_id, project.id, "summary", include_responses)
            scanned = _kept_lane(key, version, dict)
            if scanned is None:
                scanned = _lane_flights.run((key, version), scan)
                _keep_lane(key, version, scanned, dict)
            created_ats: tuple[int, ...] = scanned["created_ats"]
            complete = len(created_ats) <= TICKET_SUMMARY_SCAN_MAX
            summary: dict[str, Any] = {}
            if include_responses:
                summary["needs_response_count"] = scanned["needs_response_count"]
                summary["is_complete"] = complete
            summary["latest_created_at"] = created_ats[0] if created_ats else None
            if created_after is not None:
                if complete or created_after >= created_ats[-1]:
                    # Tickets past the scan were created at or before its oldest.
                    count = sum(1 for created_at in created_ats if created_at > created_after)
                else:
                    count = session.scalar(
                        select(func.count())
                        .select_from(SqlProjectTicket)
                        .where(*in_project, SqlProjectTicket.created_at > created_after)
                    )
                summary["created_after_count"] = count
            return summary

    def session_tickets(
        self, session_ids: builtins.list[str], *, user_id: str | None
    ) -> dict[str, dict[str, Any]]:
        """The one ticket each session works on, for sessions linked to exactly one.

        A session linked to several tickets, like a project's Lead, maps to none, so
        the Inbox keeps sending the viewer to its chat.
        """
        if len(session_ids) > TICKET_PAGE_MAX:
            raise OmnigentError("Too many sessions", code=ErrorCode.INVALID_INPUT)
        try:
            ids = sorted({uuid_to_bytes(value).hex() for value in session_ids})
        except InvalidUuidError as exc:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND) from exc
        if not ids:
            return {}
        link = SqlProjectTicketSession
        with self._session("list_inbox_session_tickets") as session:
            rows = session.execute(
                select(
                    link.session_id,
                    SqlProjectTicket.id,
                    SqlProjectTicket.title,
                    SqlProject.id,
                    SqlProject.name,
                )
                .join(
                    SqlConversationMetadata,
                    (SqlConversationMetadata.workspace_id == link.workspace_id)
                    & (SqlConversationMetadata.id == link.session_id)
                    & (SqlConversationMetadata.project_id == link.project_id),
                )
                .join(
                    SqlProjectTicket,
                    (SqlProjectTicket.workspace_id == link.workspace_id)
                    & (SqlProjectTicket.project_id == link.project_id)
                    & (SqlProjectTicket.id == link.ticket_id),
                )
                .join(
                    SqlProject,
                    (SqlProject.workspace_id == link.workspace_id)
                    & (SqlProject.id == link.project_id),
                )
                .where(
                    link.workspace_id == current_workspace_id(),
                    link.session_id.in_(ids),
                    SqlProject.id.in_(accessible_project_ids(user_id)),
                )
            ).all()
            grouped: dict[str, builtins.list[dict[str, Any]]] = {}
            for session_id, ticket_id, title, project_id, project_name in rows:
                grouped.setdefault(session_id, []).append(
                    {
                        "ticket_id": ticket_id,
                        "title": title,
                        "project_id": project_id,
                        "project_name": project_name,
                    }
                )
            return {
                session_id: tickets[0]
                for session_id, tickets in grouped.items()
                if len(tickets) == 1
            }

    def human_requests(self, *, user_id: str | None) -> dict[str, Any]:
        """Open ``needs-human`` asks across the viewer's projects that are routed to them.

        An ask is routed by :func:`human_request_routing` and stays listed until the
        label is removed or any of its routed people acts on the ticket (a comment
        or an edit), which clears it for all of them.
        """
        with self._session("list_viewer_human_requests") as session:
            projects = session.scalars(
                select(SqlProject).where(
                    SqlProject.workspace_id == current_workspace_id(),
                    SqlProject.id.in_(accessible_project_ids(user_id)),
                )
            ).all()
            requests: builtins.list[dict[str, Any]] = []
            complete = True
            for project in projects:
                # Labels are encrypted; bound the scan to the newest tickets like summary().
                rows = session.scalars(
                    select(SqlProjectTicket)
                    .where(
                        SqlProjectTicket.workspace_id == project.workspace_id,
                        SqlProjectTicket.project_id == project.id,
                    )
                    .order_by(SqlProjectTicket.created_at.desc(), SqlProjectTicket.id.desc())
                    .limit(TICKET_SUMMARY_SCAN_MAX + 1)
                ).all()
                complete = complete and len(rows) <= TICKET_SUMMARY_SCAN_MAX
                stages = _stages(project)
                routing_project = SimpleNamespace(
                    user_id=project.user_id, config=_decode_config(project.config)
                )
                asked = [
                    ticket
                    for ticket in rows[:TICKET_SUMMARY_SCAN_MAX]
                    if _has_needs_human(ticket.labels)
                ]
                with _ask_reads_once(session):
                    self._human_asks_by_ticket(session, project, [ticket.id for ticket in asked])
                    self._open_ask_reads_by_ticket(session, project, asked)
                    for ticket in asked:
                        reason, responders, request = self._routed_ask(
                            session, routing_project, ticket, user_id, only_for_viewer=True
                        )
                        if request is None:
                            continue
                        requests.append(
                            {
                                **request,
                                "project_id": project.id,
                                "project_name": project.name,
                                "ticket_id": ticket.id,
                                "title": ticket.title,
                                "stage": _stage_snapshot(_stage(stages, _stage_id(ticket))),
                                "reason": reason,
                                "responders": sorted(r for r in responders if r is not None),
                            }
                        )
            requests.sort(key=lambda item: item["raised_at"], reverse=True)
            return {
                "data": requests[:HUMAN_REQUEST_MAX],
                "has_more": len(requests) > HUMAN_REQUEST_MAX,
                "is_complete": complete,
            }

    def ticket_cc(self, *, user_id: str | None) -> builtins.list[dict[str, Any]]:
        """Tickets where a person cc'd the viewer in a comment they haven't read yet.

        One entry per ticket, for its newest such comment; opening the ticket past
        it (its read marker) clears it.
        """
        if user_id is None or user_id == RESERVED_USER_LOCAL:
            return []
        event, ticket_row, read = SqlProjectTicketEvent, SqlProjectTicket, SqlProjectTicketRead
        since = now_epoch() - CC_WINDOW_SECONDS
        entries: dict[tuple[str, str], dict[str, Any]] = {}
        with self._session("list_viewer_ticket_cc") as session:
            projects = session.scalars(
                select(SqlProject).where(
                    SqlProject.workspace_id == current_workspace_id(),
                    SqlProject.id.in_(accessible_project_ids(user_id)),
                )
            ).all()
            for project in projects:
                rows = session.execute(
                    select(event, ticket_row)
                    .join(
                        ticket_row,
                        and_(
                            ticket_row.workspace_id == event.workspace_id,
                            ticket_row.project_id == event.project_id,
                            ticket_row.id == event.ticket_id,
                        ),
                    )
                    .outerjoin(
                        read,
                        and_(
                            read.workspace_id == event.workspace_id,
                            read.project_id == event.project_id,
                            read.ticket_id == event.ticket_id,
                            read.user_id == user_id,
                        ),
                    )
                    .where(
                        event.workspace_id == project.workspace_id,
                        event.project_id == project.id,
                        # A new ticket's description can cc people too.
                        event.kind.in_((EVENT_CODES["comment"], EVENT_CODES["created"])),
                        event.session_id.is_(None),
                        event.agent_id.is_(None),
                        event.user_id != user_id,
                        event.created_at >= since,
                        or_(read.seen_position.is_(None), event.position > read.seen_position),
                    )
                    .order_by(event.created_at.desc(), event.position.desc())
                    .limit(CC_SCAN_MAX)
                ).all()
                stages = _stages(project)
                for row, ticket in rows:
                    cc = row.payload.get("cc")
                    if not isinstance(cc, builtins.list) or not any(
                        isinstance(entry, dict) and entry.get("user_id") == user_id for entry in cc
                    ):
                        continue
                    key = (project.id, ticket.id)
                    if key in entries:
                        continue
                    entries[key] = {
                        "project_id": project.id,
                        "project_name": project.name,
                        "ticket_id": ticket.id,
                        "title": ticket.title,
                        "stage": _stage_snapshot(_stage(stages, _stage_id(ticket))),
                        "reason": "cc",
                        "responders": [user_id],
                        "ask_position": row.position,
                        "raised_at": row.created_at,
                        "raised_by_session_id": None,
                        "raised_by_user_id": row.user_id,
                        "question": (
                            row.payload.get("text") or row.payload.get("description") or ""
                        )[:500],
                    }
        return builtins.list(entries.values())

    @staticmethod
    def _untriaged_rows(
        session: Session, project: SqlProject, *, before: int
    ) -> builtins.list[tuple[SqlProjectTicket, str | None, int]]:
        """The project's tickets untriaged since *before* or earlier, newest first.

        Untriaged: a person filed it (no session or agent made its created event) and it
        is still in the first stage with nobody on it (see :func:`_untriaged_since`).
        Each comes with who filed it and since when it has waited.
        """
        created = aliased(SqlProjectTicketEvent)
        ticket = SqlProjectTicket
        rows = session.execute(
            select(ticket, created.user_id)
            .join(
                created,
                and_(
                    created.workspace_id == ticket.workspace_id,
                    created.project_id == ticket.project_id,
                    created.ticket_id == ticket.id,
                    created.position == 0,
                ),
            )
            .where(
                ticket.workspace_id == project.workspace_id,
                ticket.project_id == project.id,
                ticket.stage_id == _stages(project).stages[0].id,
                ticket.created_at <= before,
                created.kind == EVENT_CODES["created"],
                created.session_id.is_(None),
                created.agent_id.is_(None),
            )
            .order_by(ticket.created_at.desc(), ticket.id.desc())
            .limit(UNTRIAGED_SCAN_MAX)
        ).all()
        now = now_epoch()
        found = []
        for row, filer in rows:
            since = _untriaged_since(row, now)
            if since is not None and since <= before:
                found.append((row, filer, since))
        return found

    def untriaged(
        self, project_id: str, *, user_id: str | None, before: int
    ) -> builtins.list[dict[str, Any]]:
        """Tickets people filed that nobody has picked up since *before* or earlier."""
        with self._session("list_untriaged_tickets") as session:
            project = self._project(session, project_id, user_id)
            return [
                _ticket(row) for row, _, _ in self._untriaged_rows(session, project, before=before)
            ]

    def triage_requests(
        self, *, user_id: str | None, before: int
    ) -> builtins.list[dict[str, Any]]:
        """Untriaged tickets on the viewer's own projects, as Inbox entries with reason ``triage``.

        Only projects with a router count: without one, nobody is meant to pick tickets up.
        """
        owned = SqlProject.user_id.is_(None) if user_id is None else SqlProject.user_id == user_id
        entries: builtins.list[dict[str, Any]] = []
        with self._session("list_viewer_triage_requests") as session:
            projects = session.scalars(
                select(SqlProject).where(
                    SqlProject.workspace_id == current_workspace_id(),
                    owned,
                    SqlProject.id.in_(accessible_project_ids(user_id)),
                )
            ).all()
            for project in projects:
                rows = self._untriaged_rows(session, project, before=before)
                if not rows or _orchestrator_session_id(session, project) is None:
                    continue
                stage = _stage_snapshot(_stages(project).stages[0])
                entries.extend(
                    {
                        "project_id": project.id,
                        "project_name": project.name,
                        "ticket_id": row.id,
                        "title": row.title,
                        "stage": stage,
                        "reason": "triage",
                        "responders": [user_id] if user_id is not None else [],
                        "ask_position": 0,
                        "raised_at": since,
                        "raised_by_session_id": None,
                        "raised_by_user_id": filer,
                        "question": row.description[:500] or None,
                    }
                    for row, filer, since in rows
                )
        return entries

    def _ask_routing(
        self, session: Session, routing_project: Any, ticket: SqlProjectTicket
    ) -> tuple[str, set[str | None], set[str | None], bool]:
        """A ``needs-human`` ask's reason, the people it's routed to, who may answer it, and
        whether it's a plain question rather than a sign-off.

        Sign-off asks keep :func:`human_request_routing`; only the owner answers one still
        owed their own sign-off. A plain question goes to the people its question
        @mentions, else to the member who requested the ticket, else to the owner; the
        owner may always answer it.

        An agent's question on a ticket owing ``product-ok`` or ``risk-ok`` is a sign-off ask
        only when it requests one (:func:`asks_for_sign_off`). Otherwise it is plain when it
        @mentions members, or when a feature's ``product-ok`` is all that's owed. A bare,
        unaddressed or a person's ask stays with the approvers.
        """
        from omnigent.server.product_approval import (
            REQUEST_OWNER,
            asks_for_sign_off,
            human_request_routing,
            is_plain_ask,
            only_product_ok_owed,
            owner_sign_off_pending,
            pending_sign_offs,
        )

        reason, responders = human_request_routing(
            routing_project, ticket.labels, ticket.requested_by
        )
        owner = routing_project.user_id
        if owner_sign_off_pending(ticket.labels, ticket.requested_by):
            return reason, responders, {owner}, False
        plain = is_plain_ask(routing_project, ticket.labels, ticket.requested_by)
        context = None
        named: set[str | None] = set()
        if not plain:
            context = self._open_ask_context(session, ticket)
            asker, question = context
            label = next(
                (lb.get("value") for lb in ticket.labels if lb.get("key") == NEEDS_HUMAN_LABEL),
                None,
            )
            owed = pending_sign_offs(routing_project, ticket.labels, ticket.requested_by)
            if (
                asker is None
                and question
                and question.strip()
                and not asks_for_sign_off(owed, question, label)
            ):
                named = self._named_members(session, owner, ticket, asker, question)
                plain = bool(named) or only_product_ok_owed(ticket.labels, ticket.requested_by)
            if plain:
                reason = REQUEST_OWNER
        if not plain:
            return reason, responders, responders, False
        asker, question = context or self._open_ask_context(session, ticket)
        responders = named or self._plain_ask_responders(session, owner, ticket, asker, question)
        return reason, responders, {*responders, owner}, True

    def _open_ask_context(
        self, session: Session, ticket: SqlProjectTicket
    ) -> tuple[str | None, str | None]:
        """The person who raised the open ask (``None`` for an agent) and its question."""
        asks = self._human_asks(session, ticket)
        ask = asks[-1] if asks and asks[-1].end is None else None
        raised = self._ticket_event_at(session, ticket, ask.start) if ask is not None else None
        asker = (
            raised.user_id
            if raised is not None and raised.session_id is None and raised.agent_id is None
            else None
        )
        return asker, self._ask_question_text(session, ticket, asks, asker)

    def _plain_ask_responders(
        self,
        session: Session,
        owner: str | None,
        ticket: SqlProjectTicket,
        asker: str | None,
        question: str | None,
    ) -> set[str | None]:
        named = self._named_members(session, owner, ticket, asker, question)
        if named:
            return named
        # A person who raised the ask is asking someone else.
        requester = ticket.requested_by
        members = self._project_members(session, owner, ticket)
        if lists_user(members, requester) and not lists_user({asker}, requester):
            return {requester}
        return {owner}

    def _named_members(
        self,
        session: Session,
        owner: str | None,
        ticket: SqlProjectTicket,
        asker: str | None,
        question: str | None,
    ) -> set[str | None]:
        """The project members the ask's question @mentions, its asker aside."""
        from omnigent.server.persona_mentions import find_mentions, person_aliases, split_mentions

        if not question or "@" not in question:
            return set()
        members = self._project_members(session, owner, ticket)
        _, named = split_mentions(
            find_mentions(question, person_aliases(sorted(members - {asker}), []))
        )
        return {entry["user_id"] for entry in named}

    def _project_members(
        self, session: Session, owner: str | None, ticket: SqlProjectTicket
    ) -> set[str]:
        """The ticket's project's owner and the people it's shared with."""
        shared = _remembered(
            session,
            ("members", ticket.workspace_id, ticket.project_id),
            lambda: frozenset(
                session.scalars(
                    select(SqlProjectShare.user_id).where(
                        SqlProjectShare.workspace_id == ticket.workspace_id,
                        SqlProjectShare.project_id == ticket.project_id,
                    )
                )
            ),
        )
        return {*shared, *([owner] if owner else [])}

    def _ask_question_text(
        self,
        session: Session,
        ticket: SqlProjectTicket,
        asks: builtins.list[_HumanAsk],
        asker: str | None,
    ) -> str | None:
        """The open ask's question, as the decision box shows it."""
        if not asks or asks[-1].end is not None:
            return None
        scope = (
            SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
            SqlProjectTicketEvent.project_id == ticket.project_id,
            SqlProjectTicketEvent.ticket_id == ticket.id,
        )
        since = _batched(
            session,
            (
                "person_events_since",
                ticket.workspace_id,
                ticket.project_id,
                ticket.id,
                asks[-1].start,
            ),
        )
        if asker is not None and since is not None:
            position = min(
                (
                    row.position
                    for row in since
                    if row.kind in NEW_COMMENT_KINDS and row.user_id == asker
                ),
                default=None,
            )
        elif asker is not None:
            position = session.scalar(
                select(func.min(SqlProjectTicketEvent.position)).where(
                    *scope,
                    SqlProjectTicketEvent.session_id.is_(None),
                    SqlProjectTicketEvent.agent_id.is_(None),
                    SqlProjectTicketEvent.position >= asks[-1].start,
                    SqlProjectTicketEvent.kind.in_(NEW_COMMENT_KINDS),
                    SqlProjectTicketEvent.user_id == asker,
                )
            )
        else:
            position = self._latest_ask_position(session, ticket, asks)
        if position is None:
            return None
        row = self._ticket_event_at(session, ticket, position)
        return str(row.payload.get("text") or "") if row is not None else None

    def _routed_ask(
        self,
        session: Session,
        routing_project: Any,
        ticket: SqlProjectTicket,
        viewer: str | None,
        *,
        only_for_viewer: bool = False,
    ) -> tuple[str, set[str | None], dict[str, Any] | None]:
        """A ``needs-human`` ticket's routing reason, responders and open ask, or ``None``
        for the ask once it was answered (or, with *only_for_viewer*, when it isn't the viewer's).
        """
        from omnigent.server.product_approval import (
            REQUEST_PRODUCT_OK,
            RISK_OK_LABEL,
            owner_sign_off_pending,
            pending_sign_offs,
            product_approvers,
        )

        reason, responders, answerers, plain = self._ask_routing(session, routing_project, ticket)
        if only_for_viewer and not lists_user(responders, viewer):
            return reason, responders, None
        owner_pending = owner_sign_off_pending(ticket.labels, ticket.requested_by)
        # An approver's product-ok answers the ask only when no risk-ok is also owed.
        risk_owed = RISK_OK_LABEL in pending_sign_offs(
            routing_project, ticket.labels, ticket.requested_by
        )
        product_ok_from = (
            product_approvers(routing_project)
            if not owner_pending and not risk_owed and reason == REQUEST_PRODUCT_OK
            else set()
        )
        request = self._open_human_request(
            session, ticket, answerers, viewer, product_ok_from=product_ok_from
        )
        if request is not None:
            # A plain question is answered in words; a sign-off ask by adding its label.
            request["ask_kind"] = "question" if plain else "sign-off"
        return reason, responders, request

    def _waiting_on(
        self, session: Session, project: SqlProject, ticket: SqlProjectTicket
    ) -> dict[str, Any] | None:
        """Who a ticket's open ``needs-human`` ask waits on, routed as in the Inbox.

        Also what it asks: the ``question`` (the asker's comment, up to 500 characters),
        its ``ask_position`` in the activity, ``raised_at`` and ``raised_by_session_id``.
        ``None`` when there is no ask or anyone it was routed to has answered it.
        """
        if not _has_needs_human(ticket.labels):
            return None
        routing_project = SimpleNamespace(
            user_id=project.user_id, config=_decode_config(project.config)
        )
        reason, responders, request = self._routed_ask(session, routing_project, ticket, None)
        if request is None:
            return None
        return {
            "reason": reason,
            "responders": sorted(r for r in responders if r is not None),
            "raised_by_user_id": request["raised_by_user_id"],
            "raised_by_session_id": request["raised_by_session_id"],
            "raised_at": request["raised_at"],
            "ask_position": request["ask_position"],
            "question": request["question"],
            "ask_kind": request["ask_kind"],
        }

    def _open_human_request(
        self,
        session: Session,
        ticket: SqlProjectTicket,
        responders: set[str | None],
        viewer: str | None,
        *,
        product_ok_from: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """The ask's raise time and question for *viewer*, or ``None`` once answered.

        A person who raised the ask is asking someone else: it isn't listed for
        them, and their own follow-ups don't answer it. Any other routed person's
        comment or edit answers it for everyone.
        """
        asks = self._human_asks(session, ticket)
        ask = asks[-1] if asks and asks[-1].end is None else None
        start = ask.start if ask is not None else -1
        scope = (
            SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
            SqlProjectTicketEvent.project_id == ticket.project_id,
            SqlProjectTicketEvent.ticket_id == ticket.id,
        )
        by_person = (
            SqlProjectTicketEvent.session_id.is_(None),
            SqlProjectTicketEvent.agent_id.is_(None),
        )
        raised = self._ticket_event_at(session, ticket, start) if start >= 0 else None
        raised_by_person = (
            raised is not None and raised.session_id is None and raised.agent_id is None
        )
        asker = raised.user_id if raised is not None and raised_by_person else None
        if raised_by_person and lists_user({asker}, viewer):
            return None
        answerers = [
            r
            for r in responders
            if r is not None and not (raised_by_person and lists_user({asker}, r))
        ]
        since = (
            _batched(
                session,
                ("person_events_since", ticket.workspace_id, ticket.project_id, ticket.id, start),
            )
            if ask is not None
            else None
        )
        candidates = (
            [
                row
                for row in since
                if row.position > start
                and (lists_user(answerers, row.user_id) if answerers else row.user_id is None)
            ]
            if since is not None and (answerers or not raised_by_person)
            else session.scalars(
                select(SqlProjectTicketEvent)
                .where(
                    *scope,
                    *by_person,
                    SqlProjectTicketEvent.position > start,
                    SqlProjectTicketEvent.kind.in_((*NEW_UPDATE_KINDS, *NEW_COMMENT_KINDS)),
                    func.lower(SqlProjectTicketEvent.user_id).in_({r.lower() for r in answerers})
                    if answerers
                    else SqlProjectTicketEvent.user_id.is_(None),
                )
                .order_by(SqlProjectTicketEvent.position)
            )
            if answerers or not raised_by_person
            else []
        )
        # A sign-off that left the ask open gave one of several requested; the rest still wait.
        if any(not _partial_sign_off(event) for event in candidates):
            return None
        if product_ok_from and self._product_ok_added_since(
            session, ticket, start, product_ok_from
        ):
            return None
        if raised_by_person and since is not None:
            # The comment a person sent with the label (or right after) states the question.
            question_position = min(
                (
                    row.position
                    for row in since
                    if row.kind in NEW_COMMENT_KINDS and row.user_id == asker
                ),
                default=None,
            )
        elif raised_by_person:
            question_position = session.scalar(
                select(func.min(SqlProjectTicketEvent.position)).where(
                    *scope,
                    *by_person,
                    SqlProjectTicketEvent.position >= start,
                    SqlProjectTicketEvent.kind.in_(NEW_COMMENT_KINDS),
                    SqlProjectTicketEvent.user_id == asker
                    if asker is not None
                    else SqlProjectTicketEvent.user_id.is_(None),
                )
            )
        else:
            question_position = self._latest_ask_position(session, ticket, asks)
        question = (
            self._ticket_event_at(session, ticket, question_position)
            if question_position is not None
            else None
        )
        anchor = question if question is not None else raised
        return {
            "ask_position": anchor.position if anchor is not None else None,
            "raised_at": raised.created_at if raised is not None else ticket.updated_at,
            "raised_by_session_id": ask.session_id if ask is not None else None,
            "raised_by_user_id": asker,
            "question": (question.payload.get("text") or "")[:500] if question else None,
        }

    @staticmethod
    def _product_ok_added_since(
        session: Session, ticket: SqlProjectTicket, start: int, approvers: set[str]
    ) -> bool:
        """Whether one of *approvers* added ``product-ok`` after position *start*."""
        rows = _batched(
            session, ("update_events", ticket.workspace_id, ticket.project_id, ticket.id)
        )
        if rows is None:
            rows = session.scalars(
                select(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
                    SqlProjectTicketEvent.project_id == ticket.project_id,
                    SqlProjectTicketEvent.ticket_id == ticket.id,
                    SqlProjectTicketEvent.kind.in_(NEW_UPDATE_KINDS),
                )
                .order_by(SqlProjectTicketEvent.position)
            )
        had = False
        for row in rows:
            labels = _event_labels(row)
            if labels is None:
                continue
            has = isinstance(labels, list) and any(
                isinstance(label, dict) and label.get("key") == PRODUCT_OK_LABEL
                for label in labels
            )
            if (
                has
                and not had
                and row.position > start
                and row.session_id is None
                and row.agent_id is None
                and lists_user(approvers, row.user_id)
            ):
                return True
            had = has
        return False

    def _stage_count(
        self,
        session: Session,
        project: SqlProject,
        stage_id: str | None,
        *,
        owned_by: str | None = None,
        ticket_ids: Collection[str] | None = None,
        updated_since: int | None = None,
    ) -> int:
        """Count the tickets ``_stage_rows`` would list, on the same index."""
        stmt = (
            select(func.count())
            .select_from(SqlProjectTicket)
            .where(
                SqlProjectTicket.workspace_id == project.workspace_id,
                SqlProjectTicket.project_id == project.id,
            )
        )
        if owned_by is not None:
            stmt = stmt.where(same_member(_owner_column(), owned_by))
        if ticket_ids is not None:
            stmt = stmt.where(
                SqlProjectTicket.id.in_([_identifier(ticket_id) for ticket_id in ticket_ids])
            )
        if stage_id is not None:
            stmt = stmt.where(SqlProjectTicket.stage_id == stage_id)
        if updated_since is not None:
            stmt = stmt.where(SqlProjectTicket.updated_at >= updated_since)
        return int(session.scalar(stmt) or 0)

    def _stage_rows(
        self,
        session: Session,
        project: SqlProject,
        stage_id: str | None,
        *,
        limit: int,
        after: SqlProjectTicket | None = None,
        write: bool = False,
        owned_by: str | None = None,
        ticket_ids: Collection[str] | None = None,
        updated_since: int | None = None,
    ) -> builtins.list[SqlProjectTicket]:
        # End stages only grow, so they list the most recently created first.
        descending = stage_id is not None and stage_id in end_stage_ids(_stages(project).stages)
        stmt = select(SqlProjectTicket).where(
            SqlProjectTicket.workspace_id == project.workspace_id,
            SqlProjectTicket.project_id == project.id,
        )
        if owned_by is not None:
            stmt = stmt.where(same_member(_owner_column(), owned_by))
        if ticket_ids is not None:
            stmt = stmt.where(
                SqlProjectTicket.id.in_([_identifier(ticket_id) for ticket_id in ticket_ids])
            )
        if after is not None:
            stmt = stmt.where(
                keyset_after(
                    self._dialect_name,
                    (SqlProjectTicket.created_at, SqlProjectTicket.id),
                    (after.created_at, after.id),
                    descending=descending,
                )
            )
        order = (SqlProjectTicket.created_at, SqlProjectTicket.id)
        stmt = stmt.order_by(*(column.desc() for column in order) if descending else order)
        stmt = stmt.limit(limit)
        if write:
            stmt = stmt.with_for_update()
        index = "ix_project_tickets_created"
        if stage_id is not None:
            stmt = stmt.where(SqlProjectTicket.stage_id == stage_id)
            index = "ix_project_tickets_stage"
        if updated_since is not None:
            # Read within the project's own index range; a board's tickets are few enough.
            stmt = stmt.where(SqlProjectTicket.updated_at >= updated_since)
        return builtins.list(
            session.scalars(stmt.with_hint(SqlProjectTicket, f"FORCE INDEX ({index})", "mysql"))
        )

    def ticket_version(self, project_id: str) -> int:
        """How many ticket writes to the project this process has seen commit or start."""
        return _ticket_version(current_workspace_id(), _identifier(project_id))

    def activity_sessions(
        self, project_id: str, ticket_ids: builtins.list[str], *, user_id: str | None
    ) -> dict[str, TicketActivitySessions]:
        if len(ticket_ids) > TICKET_PAGE_MAX:
            raise OmnigentError("Too many tickets", code=ErrorCode.INVALID_INPUT)
        ticket_ids = sorted({_identifier(ticket_id) for ticket_id in ticket_ids})
        with self._session("read_ticket_activity_sessions") as session:
            project = self._project(session, project_id, user_id)
            if not ticket_ids:
                return {}
            grouped: dict[str, builtins.list[str]] = {ticket_id: [] for ticket_id in ticket_ids}
            params: dict[str, Any] = {
                "workspace_id": project.workspace_id,
                "project_id": project.id,
                **{f"ticket_{index}": ticket_id for index, ticket_id in enumerate(ticket_ids)},
            }
            for ticket_id, session_id in session.execute(
                _activity_sessions_statement(len(ticket_ids)), params
            ):
                grouped[ticket_id].append(session_id)
            return {
                ticket_id: TicketActivitySessions(
                    session_ids[:TICKET_ACTIVITY_SESSION_MAX],
                    len(session_ids) > TICKET_ACTIVITY_SESSION_MAX,
                )
                for ticket_id, session_ids in grouped.items()
            }

    @staticmethod
    def _stated_audiences(
        session: Session, project: SqlProject, event_ids: Sequence[str]
    ) -> dict[str, str | None]:
        """Each comment's own audience field, decoding only payloads not read before."""
        workspace_id = project.workspace_id
        found: dict[str, str | None] = {}
        missing: list[str] = []
        with _stated_audiences_lock:
            for event_id in event_ids:
                key = (workspace_id, event_id)
                if key in _stated_audiences:
                    _stated_audiences.move_to_end(key)
                    found[event_id] = _stated_audiences[key]
                else:
                    missing.append(event_id)
        event = SqlProjectTicketEvent
        for chunk in batched(missing, _AUDIENCE_READ_CHUNK):
            for event_id, payload in session.execute(
                select(event.id, event.payload).where(
                    event.workspace_id == workspace_id,
                    event.project_id == project.id,
                    event.id.in_(chunk),
                )
            ):
                found[event_id] = _stated_audience(payload or {})
        with _stated_audiences_lock:
            for event_id in missing:
                if event_id in found:
                    _stated_audiences[(workspace_id, event_id)] = found[event_id]
            while len(_stated_audiences) > _STATED_AUDIENCE_MAX:
                _stated_audiences.popitem(last=False)
        return found

    def unseen_activity(
        self, project_id: str, ticket_ids: builtins.list[str], *, user_id: str | None
    ) -> dict[str, dict[str, Any]]:
        """Count others' human-facing comments after the viewer's marker."""
        if len(ticket_ids) > TICKET_PAGE_MAX:
            raise OmnigentError("Too many tickets", code=ErrorCode.INVALID_INPUT)
        ids = sorted({_identifier(ticket_id) for ticket_id in ticket_ids})
        viewer = RESERVED_USER_LOCAL if user_id is None else user_id
        event, read = SqlProjectTicketEvent, SqlProjectTicketRead
        # An agent acting for the viewer carries a session; only direct edits are the viewer's own.
        by_others = or_(
            event.session_id.is_not(None),
            event.agent_id.is_not(None),
            event.user_id.is_not(None)
            if user_id is None
            else or_(event.user_id.is_(None), event.user_id != user_id),
        )
        with self._session("read_ticket_unseen_activity") as session:
            project = self._project(session, project_id, user_id)
            result: dict[str, dict[str, Any]] = {
                ticket_id: {
                    "viewer_seen_position": None,
                    "new_comment_count": 0,
                    "first_new_position": None,
                }
                for ticket_id in ids
            }
            if not ids:
                return result
            ticket = SqlProjectTicket
            orchestrator_session_id = _orchestrator_session_id(session, project)
            stamps: dict[str, tuple[int, int | None, str | None]] = {}
            for ticket_id, next_position, seen_position in session.execute(
                select(ticket.id, ticket.next_event_position, read.seen_position)
                .outerjoin(
                    read,
                    and_(
                        read.workspace_id == ticket.workspace_id,
                        read.project_id == ticket.project_id,
                        read.ticket_id == ticket.id,
                        read.user_id == viewer,
                    ),
                )
                .where(
                    ticket.workspace_id == project.workspace_id,
                    ticket.project_id == project.id,
                    ticket.id.in_(ids),
                )
            ):
                result[ticket_id]["viewer_seen_position"] = seen_position
                stamps[ticket_id] = (next_position, seen_position, orchestrator_session_id)
            recount, grown = self._kept_unseen_counts(project, user_id, stamps, result)
            if not recount and not grown:
                return result
            # A ticket that only gained events since its kept counts reads just those.
            scope = or_(
                event.ticket_id.in_(recount),
                *(
                    and_(event.ticket_id == ticket_id, event.position >= start)
                    for ticket_id, start in grown.items()
                ),
            )
            unseen = and_(
                event.workspace_id == project.workspace_id,
                event.project_id == project.id,
                scope,
                event.position > func.coalesce(read.seen_position, -1),
                by_others,
            )
            seen_marker = and_(
                read.workspace_id == event.workspace_id,
                read.project_id == event.project_id,
                read.ticket_id == event.ticket_id,
                read.user_id == viewer,
            )

            def count_new(ticket_id: str, position: int) -> None:
                entry = result[ticket_id]
                entry["new_comment_count"] += 1
                if entry["first_new_position"] is None or position < entry["first_new_position"]:
                    entry["first_new_position"] = position

            # Only human-facing comments count; stage, label and other edits are routine.
            # Who a comment is for lives in its payload, so agent notes are filtered here.
            # Each ticket counts only up to its stamp: a comment committed since the stamp
            # was read is left for the next read, which takes it as the ticket having grown.
            comments = [
                row
                for row in session.execute(
                    select(
                        event.id,
                        event.ticket_id,
                        event.position,
                        event.session_id,
                        event.agent_id,
                    )
                    .outerjoin(read, seen_marker)
                    .where(unseen, event.kind.in_(NEW_COMMENT_KINDS))
                ).all()
                if row.position < stamps[row.ticket_id][0]
            ]
            stated = self._stated_audiences(session, project, [row.id for row in comments])
            rows = [
                (
                    row,
                    (
                        stated[row.id]
                        or _author_audience(row.session_id, row.agent_id, orchestrator_session_id)
                    )
                    == "human",
                )
                for row in comments
            ]
            # An agent note posted while its session's ask was open is for the human too.
            asks_by_ticket = self._human_asks_by_ticket(
                session,
                project,
                {row.ticket_id for row, human in rows if not human and row.session_id is not None},
            )
            for row, human in rows:
                if not human and row.session_id is not None:
                    human = any(
                        ask.covers(row.session_id, row.position)
                        for ask in asks_by_ticket[row.ticket_id]
                    )
                if human:
                    count_new(row.ticket_id, row.position)
            self._keep_unseen_counts(project, user_id, stamps, [*recount, *grown], result)
            return result

    @staticmethod
    def _kept_unseen_counts(
        project: SqlProject,
        user_id: str | None,
        stamps: dict[str, tuple[int, int | None, str | None]],
        result: dict[str, dict[str, Any]],
    ) -> tuple[builtins.list[str], dict[str, int]]:
        """
        Fill kept counts into *result* and say what still has to be read.

        :returns: The tickets to recount in full, and the tickets that only gained events
            since their kept counts, each with the first position to read.
        """
        recount: builtins.list[str] = []
        grown: dict[str, int] = {}
        with _unseen_counts_lock:
            for ticket_id, stamp in stamps.items():
                key = (project.workspace_id, project.id, ticket_id, user_id)
                kept = _unseen_counts.get(key)
                if kept is None or kept[0][1:] != stamp[1:] or kept[0][0] > stamp[0]:
                    recount.append(ticket_id)
                    continue
                _unseen_counts.move_to_end(key)
                result[ticket_id].update(kept[1])
                if kept[0][0] < stamp[0]:
                    grown[ticket_id] = kept[0][0]
        return recount, grown

    @staticmethod
    def _keep_unseen_counts(
        project: SqlProject,
        user_id: str | None,
        stamps: dict[str, tuple[int, int | None, str | None]],
        changed: builtins.list[str],
        result: dict[str, dict[str, Any]],
    ) -> None:
        with _unseen_counts_lock:
            for ticket_id in changed:
                counts = {
                    "new_comment_count": result[ticket_id]["new_comment_count"],
                    "first_new_position": result[ticket_id]["first_new_position"],
                }
                key = (project.workspace_id, project.id, ticket_id, user_id)
                _unseen_counts[key] = (stamps[ticket_id], counts)
                _unseen_counts.move_to_end(key)
            while len(_unseen_counts) > _UNSEEN_COUNTS_MAX:
                _unseen_counts.popitem(last=False)

    def mark_seen(
        self, project_id: str, ticket_id: str, body: MarkTicketSeen, *, user_id: str | None
    ) -> dict[str, Any]:
        """Advance the viewer's marker, never backwards and never past the latest activity."""
        viewer = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, user_id)
            require_active_account(session, user_id)
            ticket = self._row(session, project_id, ticket_id)
            position = min(body.seen_position, ticket.next_event_position - 1)
            key = (project.workspace_id, project.id, ticket.id, viewer)
            marker = session.get(SqlProjectTicketRead, key)
            if marker is None:
                marker = SqlProjectTicketRead(
                    workspace_id=project.workspace_id,
                    project_id=project.id,
                    ticket_id=ticket.id,
                    user_id=viewer,
                    seen_position=position,
                    seen_at=now_epoch(),
                )
                session.add(marker)
            elif position > marker.seen_position:
                marker.seen_position = position
                marker.seen_at = now_epoch()
            return {"viewer_seen_position": marker.seen_position}

        try:
            return run_write_transaction(self._write, "mark_ticket_seen", write)
        except IntegrityError:
            # A concurrent first view inserted the marker; merge into it instead.
            return run_write_transaction(self._write, "mark_ticket_seen", write)

    def stages(
        self, project_id: str, *, user_id: str | None, include_usage: bool = False
    ) -> dict[str, Any]:
        with self._session("get_ticket_stages") as session:
            project = self._project(session, project_id, user_id)
            configuration = _stages(project)
            result = _stages_document(configuration, _decode_config(project.config))
            if include_usage:
                result["occupied_stage_ids"] = [
                    stage.id
                    for stage in configuration.stages
                    if self._stage_rows(session, project, stage.id, limit=1)
                ]
            return result

    def update_stages(
        self, project_id: str, body: UpdateTicketStages, actor: TicketActor
    ) -> dict[str, Any]:
        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            role = project_role(session, project, actor.user_id)
            if not may_edit_project_rules(project, role, actor.user_id):
                raise OmnigentError(STAGES_EDIT_REFUSAL, code=ErrorCode.FORBIDDEN)
            current = _stages(project)
            try:
                configuration = _inherit_end_stages(body, current)
            except ValidationError as error:
                message = error.errors()[0]["msg"].removeprefix("Value error, ")
                raise OmnigentError(message, code=ErrorCode.INVALID_INPUT) from error
            pin = body.pinned_review_stage_id
            if pin is not None and pin not in working_stage_ids(configuration.stages):
                raise OmnigentError(
                    "The review stage must be an active stage other than the first, "
                    "not an end stage",
                    code=ErrorCode.INVALID_INPUT,
                )
            before = {stage.id: stage for stage in current.stages}
            after = {stage.id: stage for stage in configuration.stages}
            removed = before.keys() - after.keys()
            if body.moves.keys() - removed:
                raise OmnigentError(
                    "Move sources must be existing removed stages", code=ErrorCode.INVALID_INPUT
                )
            affected: list[SqlProjectTicket] = []
            for stage_id in sorted(removed):
                rows = self._stage_rows(
                    session,
                    project,
                    stage_id,
                    limit=STAGE_EDIT_TICKET_MAX - len(affected) + 1,
                    write=True,
                )
                affected.extend(rows)
                if len(affected) > STAGE_EDIT_TICKET_MAX:
                    raise OmnigentError(
                        f"This edit affects more than {STAGE_EDIT_TICKET_MAX} tickets. "
                        "Move tickets in smaller groups before changing these stages.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if rows and stage_id not in body.moves:
                    raise OmnigentError(
                        f"{before[stage_id].name} contains tickets. "
                        "Choose a surviving stage for them.",
                        code=ErrorCode.INVALID_INPUT,
                    )
            project.ticket_stages = configuration.stored()
            # The pick and the outcomes live in config, so older servers still read the stages.
            config = _decode_config(project.config)
            review = config.get(REVIEW_CONFIG_KEY)
            review = dict(review) if isinstance(review, dict) else {}
            if "pinned_review_stage_id" in body.model_fields_set:
                review["stage"] = body.pinned_review_stage_id
            if review.get("stage") not in after or after[review["stage"]].is_complete:
                review.pop("stage", None)
            outcomes = {
                stage.id: stage.outcome
                for stage in configuration.stages
                if stage.is_complete and stage.outcome == "cancelled"
            }
            updated = {
                key: value
                for key, value in config.items()
                if key not in (REVIEW_CONFIG_KEY, TICKET_OUTCOMES_CONFIG_KEY)
            }
            if review:
                updated[REVIEW_CONFIG_KEY] = review
            if outcomes:
                updated[TICKET_OUTCOMES_CONFIG_KEY] = outcomes
            if updated != config:
                project.config = _encode_config(updated)
                config = updated
            project.updated_at = now_epoch()
            # Which stage is complete decides which tickets count as merged PRs.
            invalidate_after_commit(session, project.id, ("tickets", "prs"))
            for row in affected:
                previous = before[_stage_id(row)]
                target = after[body.moves[previous.id]]
                row.stage_id = target.id
                row.status = LEGACY_STATUS_CODES.get(target.id, 2 if target.is_complete else 0)
                row.latest_update = f"Moved to {target.name} (stage removed)"
                self._append(
                    session,
                    project,
                    row,
                    actor,
                    "updated",
                    {
                        "changes": {"stage_id": target.id},
                        "stage": _stage_snapshot(target),
                        "previous_stage": _stage_snapshot(previous),
                        "reason": "stage_removed",
                    },
                )
            return _stages_document(configuration, config)

        return run_write_transaction(self._write, "update_ticket_stages", write)

    def update(
        self, project_id: str, ticket_id: str, body: UpdateTicket, actor: TicketActor
    ) -> dict[str, Any]:
        base_changes = body.model_dump(
            exclude_none=True,
            exclude={"comment", "audience", "final", "add_labels", "remove_labels", "owner_id"},
        )

        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            row = self._row(session, project_id, ticket_id, write=True)
            changes = dict(base_changes)
            # Label adds and removes apply to the labels as they are now, inside this write.
            if body.has_label_changes:
                try:
                    changes["labels"] = body.labels_after(row.labels)
                except ValueError as exc:
                    raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            touches_labels = "labels" in changes
            target = _stage(_stages(project), body.stage_id) if body.stage_id is not None else None
            adds_needs_human = (
                touches_labels
                and _has_needs_human(changes.get("labels"))
                and not _has_needs_human(row.labels)
            )
            needs_human_changed = touches_labels and _has_needs_human(
                changes.get("labels")
            ) != _has_needs_human(row.labels)
            # Setting needs-human, or changing its question, makes this edit's comment the ask.
            raises_ask = adds_needs_human or (
                touches_labels
                and _has_needs_human(changes.get("labels"))
                and _needs_human_value(changes.get("labels")) != _needs_human_value(row.labels)
            )
            # A person's sign-off label answers their ask; judged on the labels before it.
            person = actor.session_id is None and actor.agent_id is None
            gates_added = (
                _gate_labels_added(row.labels, changes.get("labels"))
                if touches_labels and person
                else []
            )
            # Which app sent a person's sign-off, so one from an unknown client stands out.
            signed = (
                _sign_offs_given(row.labels, changes.get("labels"))
                if touches_labels and person
                else []
            )
            # One sign-off answers the ask only when it was the last one the ticket waited on.
            label_answers_ask = (
                bool(gates_added)
                and self._answers_open_ask(session, project, row, actor)
                and not self._sign_offs_left(project, row, changes.get("labels"))
            )
            # A new owner is its own event, as when a person hands the ticket over, so the
            # activity line names it; the route has already checked who may change it.
            if body.owner_id is not None:
                self._hand_over(session, project, row, actor, body.owner_id)
            # Only a real edit changes the card's summary. A request that repeats current
            # values, such as an agent's note re-adding a label, keeps the last summary.
            summary: str | None = None
            if target is not None and target.id != _stage_id(row):
                summary = f"Moved to {target.name}"
            elif any(
                getattr(row, key) != value for key, value in changes.items() if key != "stage_id"
            ):
                summary = "Updated the ticket"
            # Only the fields that differ are recorded: repeating current values, such as
            # saving labels unchanged, adds no activity.
            edited = {
                key: value
                for key, value in changes.items()
                if (_stage_id(row) if key == "stage_id" else getattr(row, key)) != value
            }
            for key, value in changes.items():
                setattr(row, key, value)
            if target is not None:
                row.status = LEGACY_STATUS_CODES.get(target.id, 2 if target.is_complete else 0)
            if edited:
                if summary is not None:
                    row.latest_update = summary[:300]
                self._append(
                    session,
                    project,
                    row,
                    actor,
                    "updated",
                    {
                        "changes": edited,
                        **(
                            {"stage": _stage_snapshot(target)}
                            if target is not None and "stage_id" in edited
                            else {}
                        ),
                        **({"gate_labels_added": gates_added} if gates_added else {}),
                        **({"sign_off": _sign_off_record(signed, actor)} if signed else {}),
                        **({"answered_ask": True} if label_answers_ask else {}),
                    },
                    needs_human_changed=needs_human_changed,
                )
                if label_answers_ask and _has_needs_human(row.labels):
                    self._clear_answered_ask(session, project, row, actor, by_label=gates_added[0])
            if body.final:
                _require_complete(project, row)
                _require_human_final(body.comment or "")
            if body.comment:
                audience = self._comment_audience(
                    session, project, row, actor, body.audience, adds_needs_human=adds_needs_human
                )
                if body.final:
                    audience = "human"
                # An explicit label list is the person's own call on needs-human.
                answers_ask = not touches_labels and self._answers_open_ask(
                    session, project, row, actor
                )
                self._append(
                    session,
                    project,
                    row,
                    actor,
                    "comment",
                    {
                        "text": body.comment,
                        "audience": audience,
                        **(
                            {"ask": True}
                            if raises_ask or _states_ask(actor, body.audience)
                            else {}
                        ),
                        **({"final": True} if body.final else {}),
                        **({"cleared_needs_human": True} if answers_ask else {}),
                    },
                )
                if answers_ask:
                    self._clear_answered_ask(session, project, row, actor)
                row.comment_count += 1
                if audience == "human":
                    row.latest_update = body.comment[:300]
            return {**_ticket(row), "waiting_on": self._waiting_on(session, project, row)}

        return run_write_transaction(self._write, "update_ticket", write)

    def set_owner(
        self, project_id: str, ticket_id: str, owner_id: str, actor: TicketActor
    ) -> dict[str, Any]:
        """Hand a ticket to *owner_id*, the project's owner or a shared member.

        This is the board's control, for people only; any member who can edit the ticket
        may use it. Agents change owners through ``update`` instead. Naming the current
        owner changes nothing and records no activity.
        """
        if actor.session_id is not None or actor.agent_id is not None:
            raise OmnigentError(
                "Only a person can change a ticket's owner", code=ErrorCode.FORBIDDEN
            )

        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            row = self._row(session, project_id, ticket_id, write=True)
            self._hand_over(session, project, row, actor, owner_id)
            return {**_ticket(row), "waiting_on": self._waiting_on(session, project, row)}

        return run_write_transaction(self._write, "set_ticket_owner", write)

    def _hand_over(
        self,
        session: Session,
        project: SqlProject,
        row: SqlProjectTicket,
        actor: TicketActor,
        owner_id: str,
    ) -> None:
        """Make *owner_id*, the project's owner or a shared member, the ticket's owner.

        The change is its own "updated" event, credited to *actor*. Naming the current
        owner, in any letter case, changes nothing and records no activity.
        """
        person = _new_owner(session, project, owner_id)
        if same_user_id(person, row.owner_id or row.requested_by):
            return
        row.owner_id = person
        row.latest_update = "Updated the ticket"
        self._append(session, project, row, actor, "updated", {"changes": {"owner_id": person}})

    def comment(
        self,
        project_id: str,
        ticket_id: str,
        body: CommentOnTicket,
        actor: TicketActor,
        *,
        mentions: builtins.list[dict[str, str]] | None = None,
        cc: builtins.list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            row = self._row(session, project_id, ticket_id, write=True)
            if body.final:
                _require_complete(project, row)
                _require_human_final(body.text)
            audience = (
                "human"
                if body.final
                else self._comment_audience(session, project, row, actor, body.audience)
            )
            payload: dict[str, Any] = {"text": body.text, "audience": audience}
            if _states_ask(actor, body.audience):
                payload["ask"] = True
            if body.final:
                payload["final"] = True
            if mentions:
                # The personas this comment cc'd, as {"id", "name"}; shown and delivered.
                payload["mentions"] = mentions
            if cc:
                # The people this comment cc'd, as {"user_id", "name"}; listed in their Inbox.
                payload["cc"] = cc
            answers_ask = body.kind == "comment" and self._answers_open_ask(
                session, project, row, actor
            )
            if answers_ask:
                payload["cleared_needs_human"] = True
            self._append(session, project, row, actor, body.kind, payload)
            if answers_ask:
                self._clear_answered_ask(session, project, row, actor)
            for output in body.outputs:
                self._append(session, project, row, actor, "output", output.model_dump())
            row.comment_count += 1
            # The card previews what the human should read, not the latest agent note.
            if audience == "human":
                row.latest_update = body.text[:300]
            return {**_ticket(row), "waiting_on": self._waiting_on(session, project, row)}

        return run_write_transaction(self._write, "comment_on_ticket", write)

    def add_outputs(
        self,
        project_id: str,
        ticket_id: str,
        outputs: builtins.list[TicketOutput],
        actor: TicketActor,
    ) -> dict[str, Any]:
        """Add *outputs* to the ticket with no comment, so they answer no ask and wake no one."""

        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            row = self._row(session, project_id, ticket_id, write=True)
            for output in outputs:
                self._append(session, project, row, actor, "output", output.model_dump())
            return {**_ticket(row), "waiting_on": self._waiting_on(session, project, row)}

        return run_write_transaction(self._write, "add_ticket_outputs", write)

    @staticmethod
    def _latest_ask_position(
        session: Session, ticket: SqlProjectTicket, asks: builtins.list[_HumanAsk]
    ) -> int | None:
        """:meth:`_read_latest_ask_position`, remembered for this read."""
        return _remembered(
            session,
            ("latest_ask", ticket.workspace_id, ticket.project_id, ticket.id),
            lambda: ProjectTicketStore._read_latest_ask_position(session, ticket, asks),
        )

    @staticmethod
    def _read_latest_ask_position(
        session: Session, ticket: SqlProjectTicket, asks: builtins.list[_HumanAsk]
    ) -> int | None:
        """While needs-human is open, the raiser's latest comment stating the ask is the question.

        A comment states the ask when it came with setting or changing needs-human, or the
        raiser addressed it to the human on purpose. A later note doesn't replace it, even
        one that defaulted to the human, and comments from before the previous ask ended
        don't count; a question for the human posted just before the label does. With no
        such comment in the raiser's newest few, the one sent with the label stands in.
        """
        if not _has_needs_human(ticket.labels) or not asks or asks[-1].end is not None:
            return None
        raiser = asks[-1].session_id
        if raiser is None:
            return None
        in_ticket = (
            SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
            SqlProjectTicketEvent.project_id == ticket.project_id,
            SqlProjectTicketEvent.ticket_id == ticket.id,
            SqlProjectTicketEvent.kind.in_(NEW_COMMENT_KINDS),
            SqlProjectTicketEvent.session_id == raiser,
        )
        previous_end = asks[-2].end if len(asks) > 1 else None
        if previous_end is not None:
            in_ticket = (*in_ticket, SqlProjectTicketEvent.position > previous_end)
        # Payloads are encrypted, so read the raiser's newest comments and check each.
        recent = _batched(
            session,
            (
                "raiser_newest_comments",
                ticket.workspace_id,
                ticket.project_id,
                ticket.id,
                raiser,
                previous_end,
            ),
        )
        if recent is None:
            recent = session.scalars(
                select(SqlProjectTicketEvent)
                .where(*in_ticket)
                .order_by(SqlProjectTicketEvent.position.desc())
                .limit(ASK_QUESTION_SCAN)
            )
        for row in recent:
            payload = row.payload
            if payload.get("ask") or (
                row.position < asks[-1].start and payload.get("audience") != "agents"
            ):
                return row.position
        return session.scalar(
            select(func.min(SqlProjectTicketEvent.position)).where(
                *in_ticket, SqlProjectTicketEvent.position >= asks[-1].start
            )
        )

    def events(
        self,
        project_id: str,
        ticket_id: str,
        *,
        user_id: str | None,
        after: int = -1,
        before: int | None = None,
        limit: int = 50,
        kind: str | None = None,
    ) -> dict[str, Any]:
        """A page of the ticket's activity, oldest first.

        With *before*, the page holds the newest *limit* events before that position,
        and ``has_more`` says older ones remain. A position past the end reads the
        latest page.
        """
        limit = max(1, min(limit, TICKET_PAGE_MAX))
        with self._session("list_ticket_events") as session:
            project = self._project(session, project_id, user_id)
            orchestrator_session_id = _orchestrator_session_id(session, project)
            ticket = self._row(session, project_id, ticket_id)
            stmt = select(SqlProjectTicketEvent).where(
                SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                SqlProjectTicketEvent.project_id == _identifier(project_id),
                SqlProjectTicketEvent.ticket_id == _identifier(ticket_id),
                SqlProjectTicketEvent.position > after,
            )
            if before is not None:
                stmt = stmt.where(SqlProjectTicketEvent.position < before)
            if kind is not None:
                stmt = stmt.where(SqlProjectTicketEvent.kind == EVENT_CODES[kind])
            index = (
                "ix_project_ticket_events_kind" if kind else "ix_project_ticket_events_position"
            )
            order = [SqlProjectTicketEvent.position, SqlProjectTicketEvent.id]
            if before is not None:
                # The same index read backwards: the newest events before the cursor.
                order = [column.desc() for column in order]
            rows = list(
                session.scalars(
                    stmt.with_hint(SqlProjectTicketEvent, f"FORCE INDEX ({index})", "mysql")
                    .order_by(*order)
                    .limit(limit + 1)
                ).all()
            )
            has_more = len(rows) > limit
            rows = rows[:limit]
            if before is not None:
                rows.reverse()
            asks = self._human_asks(session, ticket)
            latest_ask = self._latest_ask_position(session, ticket, asks)

            def asks_human(row: SqlProjectTicketEvent) -> bool:
                if row.position == latest_ask:
                    return True
                return any(ask.covers(row.session_id, row.position) for ask in asks)

            return {
                "data": [
                    _labeled_event(row, orchestrator_session_id, asks_human=asks_human(row))
                    for row in rows
                ],
                "has_more": has_more,
                "last_position": rows[-1].position if rows else after,
            }

    def sign_offs(
        self,
        project_id: str,
        *,
        user_id: str | None,
        since: int,
        client: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """People's sign-offs since *since*, newest first, with the app each came from.

        Sign-offs from before apps were recorded count as ``not_recorded``. ``counts``
        covers the whole window; ``data`` holds up to *limit* of them, of *client* only
        when given. The read stops after ``SIGN_OFF_SCAN_MAX`` events and says so in
        ``truncated``.
        """
        limit = max(1, min(limit, TICKET_PAGE_MAX))
        with self._session("list_ticket_sign_offs") as session:
            project = self._project(session, project_id, user_id)
            rows = session.scalars(
                select(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.workspace_id == project.workspace_id,
                    SqlProjectTicketEvent.project_id == project.id,
                    SqlProjectTicketEvent.kind.in_(NEW_UPDATE_KINDS),
                    SqlProjectTicketEvent.session_id.is_(None),
                    SqlProjectTicketEvent.agent_id.is_(None),
                    SqlProjectTicketEvent.created_at >= since,
                )
                .order_by(
                    SqlProjectTicketEvent.created_at.desc(), SqlProjectTicketEvent.position.desc()
                )
                .limit(SIGN_OFF_SCAN_MAX + 1)
            ).all()
            counts = dict.fromkeys((*SIGN_OFF_CLIENTS, "not_recorded"), 0)
            found: list[dict[str, Any]] = []
            for row in rows[:SIGN_OFF_SCAN_MAX]:
                entry = _sign_off_entry(row)
                if entry is None:
                    continue
                counts[entry["client"]] = counts.get(entry["client"], 0) + 1
                if len(found) < limit and (client is None or entry["client"] == client):
                    found.append(entry)
            titles = {
                row.id: row.title
                for row in session.execute(
                    select(SqlProjectTicket.id, SqlProjectTicket.title).where(
                        SqlProjectTicket.workspace_id == project.workspace_id,
                        SqlProjectTicket.project_id == project.id,
                        SqlProjectTicket.id.in_({entry["ticket_id"] for entry in found}),
                    )
                )
            }
            return {
                "object": "list",
                "data": [
                    {**entry, "ticket_title": titles.get(entry["ticket_id"])} for entry in found
                ],
                "counts": counts,
                "since": since,
                "truncated": len(rows) > SIGN_OFF_SCAN_MAX,
            }

    def link_session(
        self,
        project_id: str,
        ticket_id: str,
        session_id: str,
        action: str,
        actor: TicketActor,
        *,
        involvement: str | None = None,
    ) -> dict[str, Any]:
        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            ticket = self._row(session, project_id, ticket_id, write=True)
            key = (current_workspace_id(), project.id, ticket.id, _identifier(session_id))
            link = session.get(SqlProjectTicketSession, key)
            if action == "attach" and link is None:
                session.add(
                    SqlProjectTicketSession(
                        workspace_id=key[0],
                        project_id=key[1],
                        ticket_id=key[2],
                        session_id=key[3],
                        created_at=now_epoch(),
                        involvement=involvement or None,
                    )
                )
            elif action == "attach" and link is not None and involvement is not None:
                if (link.involvement or "") == involvement:
                    return _ticket(ticket)
                link.involvement = involvement or None
            elif action == "remove" and link is not None:
                session.delete(link)
            else:
                return _ticket(ticket)
            payload: dict[str, Any] = {"session_id": session_id, "action": action}
            if involvement is not None:
                payload["involvement"] = involvement
                if link is not None and action == "attach":
                    payload["action"] = "updated"
            self._append(
                session,
                project,
                ticket,
                actor,
                "updated",
                payload,
            )
            return _ticket(ticket)

        return run_write_transaction(self._write, "link_ticket_session", write)

    def link_ticket(
        self,
        project_id: str,
        ticket_id: str,
        related_ticket_id: str,
        action: str,
        actor: TicketActor,
    ) -> dict[str, Any]:
        ticket_id, related_ticket_id = _identifier(ticket_id), _identifier(related_ticket_id)
        if ticket_id == related_ticket_id:
            raise OmnigentError("A ticket cannot link to itself", code=ErrorCode.INVALID_INPUT)

        def write(session: Session) -> dict[str, Any]:
            project = self._project(session, project_id, actor.user_id, write=True)
            first_id, second_id = sorted((ticket_id, related_ticket_id))
            first = self._row(session, project.id, first_id, write=True)
            second = self._row(session, project.id, second_id, write=True)
            key = (project.workspace_id, project.id, first_id, second_id)
            link = session.get(SqlProjectTicketLink, key)
            if action == "attach" and link is None:
                session.add(
                    SqlProjectTicketLink(
                        workspace_id=key[0],
                        project_id=key[1],
                        ticket_id=key[2],
                        related_ticket_id=key[3],
                        created_at=now_epoch(),
                    )
                )
            elif action == "remove" and link is not None:
                session.delete(link)
            else:
                return _ticket(first if first.id == ticket_id else second)
            for current, other in ((first, second), (second, first)):
                self._append(
                    session,
                    project,
                    current,
                    actor,
                    "updated",
                    {
                        "related_ticket_id": other.id,
                        "action": action,
                    },
                )
                current.latest_update = (
                    f"{'Related to' if action == 'attach' else 'Unlinked'} {other.title}"
                )[:300]
            return _ticket(first if first.id == ticket_id else second)

        return run_write_transaction(self._write, "link_related_tickets", write)

    def related(
        self,
        project_id: str,
        ticket_id: str,
        *,
        user_id: str | None,
        after: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, TICKET_PAGE_MAX))
        with self._session("list_related_tickets") as session:
            project = self._project(session, project_id, user_id)
            ticket = self._row(session, project.id, ticket_id)
            scope = (
                SqlProjectTicketLink.workspace_id == project.workspace_id,
                SqlProjectTicketLink.project_id == project.id,
            )
            neighbors = union_all(
                select(SqlProjectTicketLink.related_ticket_id).where(
                    *scope, SqlProjectTicketLink.ticket_id == ticket.id
                ),
                select(SqlProjectTicketLink.ticket_id).where(
                    *scope, SqlProjectTicketLink.related_ticket_id == ticket.id
                ),
            )
            stmt = select(SqlProjectTicket).where(
                SqlProjectTicket.workspace_id == project.workspace_id,
                SqlProjectTicket.project_id == project.id,
                SqlProjectTicket.id.in_(neighbors),
            )
            if after is not None:
                stmt = stmt.where(SqlProjectTicket.id > _identifier(after))
            rows = session.scalars(stmt.order_by(SqlProjectTicket.id).limit(limit + 1)).all()
            return {
                "data": [_ticket(row) for row in rows[:limit]],
                "has_more": len(rows) > limit,
                "last_id": rows[min(limit, len(rows)) - 1].id if rows else None,
            }

    def sessions(
        self,
        project_id: str,
        ticket_id: str,
        *,
        user_id: str | None,
        after: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, TICKET_PAGE_MAX))
        with self._session("list_ticket_sessions") as session:
            self._project(session, project_id, user_id)
            self._row(session, project_id, ticket_id)
            stmt = select(SqlProjectTicketSession).where(
                SqlProjectTicketSession.workspace_id == current_workspace_id(),
                SqlProjectTicketSession.project_id == _identifier(project_id),
                SqlProjectTicketSession.ticket_id == _identifier(ticket_id),
            )
            if after is not None:
                stmt = stmt.where(SqlProjectTicketSession.session_id > _identifier(after))
            rows = session.scalars(
                stmt.order_by(SqlProjectTicketSession.session_id).limit(limit + 1)
            ).all()
            return {
                "data": [
                    {
                        "session_id": row.session_id,
                        "created_at": row.created_at,
                        "involvement": row.involvement or "",
                    }
                    for row in rows[:limit]
                ],
                "has_more": len(rows) > limit,
                "last_id": rows[min(limit, len(rows)) - 1].session_id if rows else None,
            }

    def pending_notifications(
        self, *, after: tuple[int, str, str, int, str] | None = None, limit: int = 32
    ) -> builtins.list[dict[str, Any]]:
        """Privileged delivery worker: a bounded cross-workspace outbox scan."""
        with self._session("pending_ticket_notifications") as session:
            columns = (
                SqlProjectTicketEvent.workspace_id,
                SqlProjectTicketEvent.project_id,
                SqlProjectTicketEvent.ticket_id,
                SqlProjectTicketEvent.position,
                SqlProjectTicketEvent.id,
            )
            stmt = select(SqlProjectTicketEvent).where(
                SqlProjectTicketEvent.notification_state.in_(_UNDELIVERED)
            )
            if after is not None:
                stmt = stmt.where(keyset_after(self._dialect_name, columns, after))
            rows = session.scalars(
                stmt.with_hint(
                    SqlProjectTicketEvent,
                    "FORCE INDEX (ix_project_ticket_events_notification)",
                    "mysql",
                )
                .order_by(*columns)
                .limit(min(limit, 32))
            ).all()
            return [{**_event(row), "workspace_id": row.workspace_id} for row in rows]

    def pending_notification_projects(self) -> builtins.list[dict[str, Any]]:
        """Privileged delivery worker: projects with undelivered events, urgent or batched.

        ``person_edits`` marks a person's batched creates and edits, which the worker
        delivers on its own short cadence rather than the digest's.
        """
        with self._session("pending_ticket_notification_projects") as session:
            urgent = func.max(
                case((SqlProjectTicketEvent.notification_state.in_(_URGENT), 1), else_=0)
            )
            person_edits = func.max(
                case(
                    (
                        and_(
                            SqlProjectTicketEvent.notification_state == NOTIFICATION_DIGEST,
                            SqlProjectTicketEvent.session_id.is_(None),
                            SqlProjectTicketEvent.agent_id.is_(None),
                            SqlProjectTicketEvent.kind.in_(NEW_UPDATE_KINDS),
                        ),
                        1,
                    ),
                    else_=0,
                )
            )
            rows = session.execute(
                select(
                    SqlProjectTicketEvent.workspace_id,
                    SqlProjectTicketEvent.project_id,
                    urgent,
                    func.min(SqlProjectTicketEvent.created_at),
                    person_edits,
                )
                .where(SqlProjectTicketEvent.notification_state.in_(_UNDELIVERED))
                .group_by(SqlProjectTicketEvent.workspace_id, SqlProjectTicketEvent.project_id)
            ).all()
            return [
                {
                    "workspace_id": workspace_id,
                    "project_id": project_id,
                    "urgent": bool(has_urgent),
                    "oldest_at": oldest_at,
                    "person_edits": bool(has_person_edits),
                }
                for workspace_id, project_id, has_urgent, oldest_at, has_person_edits in rows
            ]

    def project_pending_notifications(
        self, project_id: str, *, limit: int = 200
    ) -> builtins.list[dict[str, Any]]:
        """Undelivered events for one project in arrival order, each with its ticket title."""
        with self._session("project_pending_ticket_notifications") as session:
            rows = session.execute(
                select(SqlProjectTicketEvent, SqlProjectTicket.title)
                .join(
                    SqlProjectTicket,
                    and_(
                        SqlProjectTicket.workspace_id == SqlProjectTicketEvent.workspace_id,
                        SqlProjectTicket.project_id == SqlProjectTicketEvent.project_id,
                        SqlProjectTicket.id == SqlProjectTicketEvent.ticket_id,
                    ),
                )
                .where(
                    SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                    SqlProjectTicketEvent.project_id == _identifier(project_id),
                    SqlProjectTicketEvent.notification_state.in_(_UNDELIVERED),
                )
                .order_by(
                    SqlProjectTicketEvent.created_at,
                    SqlProjectTicketEvent.ticket_id,
                    SqlProjectTicketEvent.position,
                )
                .limit(limit)
            ).all()
            return [
                {
                    **_event(row),
                    "ticket_title": title,
                    "urgent": row.notification_state in _URGENT,
                    "escalated": row.notification_state == NOTIFICATION_ESCALATED,
                }
                for row, title in rows
            ]

    def ticket_session_ids(self, project_id: str, ticket_id: str) -> builtins.list[str]:
        """Delivery worker: sessions linked to a ticket, oldest link first."""
        with self._session("list_ticket_worker_sessions") as session:
            return builtins.list(
                session.scalars(
                    select(SqlProjectTicketSession.session_id)
                    .where(
                        SqlProjectTicketSession.workspace_id == current_workspace_id(),
                        SqlProjectTicketSession.project_id == _identifier(project_id),
                        SqlProjectTicketSession.ticket_id == _identifier(ticket_id),
                    )
                    .order_by(
                        SqlProjectTicketSession.created_at, SqlProjectTicketSession.session_id
                    )
                ).all()
            )

    def person_comment_context(
        self, project_id: str, ticket_id: str, before_position: int
    ) -> dict[str, Any]:
        """Delivery worker: who a person's comment at *before_position* most likely answers.

        :returns: ``labels``, ``stage_id``, ``completed`` (the ticket is in its project's
            completed stage), ``in_review`` (it's in the project's review stage), ``asker``
            (the session that raised a still-open needs-human, if any) and ``commenters``
            (sessions that commented earlier, most recent first).
        """
        with self._session("ticket_person_comment_context") as session:
            ticket = self._row(session, project_id, ticket_id)
            project = session.scalar(
                select(SqlProject).where(
                    SqlProject.workspace_id == ticket.workspace_id,
                    SqlProject.id == ticket.project_id,
                )
            )
            stages = _stages(project).model_dump()["stages"] if project is not None else []
            completed = ticket.stage_id in end_stage_ids(stages)
            config = _decode_config(project.config) if project is not None else {}
            review_stage = review_stage_id(stages, config)
            asks = self._human_asks(session, ticket)
            # The ask open when the person commented, even if their comment then cleared it.
            open_ask = next(
                (
                    ask
                    for ask in reversed(asks)
                    if ask.start < before_position
                    and (ask.end is None or ask.end >= before_position)
                ),
                None,
            )
            authors = session.scalars(
                select(SqlProjectTicketEvent.session_id)
                .where(
                    SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
                    SqlProjectTicketEvent.project_id == ticket.project_id,
                    SqlProjectTicketEvent.ticket_id == ticket.id,
                    SqlProjectTicketEvent.kind.in_(NEW_COMMENT_KINDS),
                    SqlProjectTicketEvent.session_id.is_not(None),
                    SqlProjectTicketEvent.position < before_position,
                )
                .order_by(SqlProjectTicketEvent.position.desc())
                .limit(200)
            ).all()
            return {
                "labels": builtins.list(ticket.labels or []),
                "stage_id": ticket.stage_id,
                "completed": completed,
                "in_review": review_stage is not None and ticket.stage_id == review_stage,
                "asker": open_ask.session_id if open_ask is not None else None,
                "commenters": builtins.list(dict.fromkeys(authors)),
            }

    @staticmethod
    def _answer_receipt(
        session: Session,
        ticket: SqlProjectTicket,
        answer: SqlProjectTicketEvent,
        asks: builtins.list[_HumanAsk],
    ) -> dict[str, Any]:
        """What became of a person's answer to an ask, from stored delivery state only.

        ``delivery`` is ``waiting`` (not handed over yet), ``sent`` (handed to the asking
        session or the Lead), ``escalated`` (no reply in time, the Lead was told) or
        ``replied`` (the asking session commented after it).
        """
        ask = next(
            (
                ask
                for ask in reversed(asks)
                if ask.start < answer.position and (ask.end is None or ask.end >= answer.position)
            ),
            None,
        )
        asker = ask.session_id if ask is not None else None
        reply = session.scalar(
            select(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == ticket.workspace_id,
                SqlProjectTicketEvent.project_id == ticket.project_id,
                SqlProjectTicketEvent.ticket_id == ticket.id,
                SqlProjectTicketEvent.kind.in_(NEW_COMMENT_KINDS),
                SqlProjectTicketEvent.position > answer.position,
                SqlProjectTicketEvent.session_id == asker
                if asker is not None
                else SqlProjectTicketEvent.session_id.is_not(None),
            )
            .order_by(SqlProjectTicketEvent.position)
            .limit(1)
        )
        state = answer.notification_state
        if reply is not None:
            delivery = "replied"
        elif state == NOTIFICATION_ESCALATED:
            delivery = "escalated"
        elif state in (NOTIFICATION_AWAITING_WORKER, NOTIFICATION_QUEUED):
            delivery = "sent"
        else:
            delivery = "waiting"
        return {
            "position": answer.position,
            "text": str(answer.payload.get("text") or "")[:500],
            "answered_at": answer.created_at,
            "asker_session_id": asker,
            "delivery": delivery,
            "replied_at": reply.created_at if reply is not None else None,
            "replied_by_session_id": reply.session_id if reply is not None else None,
        }

    def _recent_answer_rows(
        self, session: Session, ticket: SqlProjectTicket, user_id: str, since: int
    ) -> builtins.list[SqlProjectTicketEvent]:
        """The person's own comments on *ticket* since *since* that answered an ask."""
        return self._recent_answers_by_ticket(
            session, ticket.workspace_id, ticket.project_id, [ticket.id], user_id, since
        )[ticket.id]

    @staticmethod
    def _recent_answers_by_ticket(
        session: Session,
        workspace_id: int,
        project_id: str,
        ticket_ids: Collection[str],
        user_id: str,
        since: int,
    ) -> dict[str, builtins.list[SqlProjectTicketEvent]]:
        """Per ticket, the person's newest own comments since *since* that answered an ask.

        One read for all the tickets; each keeps its newest ``ANSWER_SCAN`` comments.
        """
        recent: dict[str, builtins.list[SqlProjectTicketEvent]] = {
            ticket_id: [] for ticket_id in ticket_ids
        }
        if not recent:
            return {}
        for row in session.scalars(
            select(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == workspace_id,
                SqlProjectTicketEvent.project_id == project_id,
                SqlProjectTicketEvent.ticket_id.in_(builtins.list(recent)),
                SqlProjectTicketEvent.kind == EVENT_CODES["comment"],
                SqlProjectTicketEvent.session_id.is_(None),
                SqlProjectTicketEvent.agent_id.is_(None),
                SqlProjectTicketEvent.user_id == user_id,
                SqlProjectTicketEvent.created_at >= since,
            )
            .order_by(SqlProjectTicketEvent.ticket_id, SqlProjectTicketEvent.position.desc())
        ):
            if len(recent[row.ticket_id]) < ANSWER_SCAN:
                recent[row.ticket_id].append(row)
        return {
            ticket_id: [row for row in rows if row.payload.get("cleared_needs_human") is True]
            for ticket_id, rows in recent.items()
        }

    def my_answer(
        self, project_id: str, ticket_id: str, *, user_id: str | None
    ) -> dict[str, Any] | None:
        """The viewer's latest answer to an ask on this ticket in the last day, and its receipt."""
        if user_id is None:
            return None
        with self._session("get_ticket_answer_receipt") as session:
            self._project(session, project_id, user_id)
            ticket = self._row(session, project_id, ticket_id)
            rows = self._recent_answer_rows(
                session, ticket, user_id, now_epoch() - ANSWER_RECEIPT_SECONDS
            )
            if not rows:
                return None
            return self._answer_receipt(
                session, ticket, rows[0], self._human_asks(session, ticket)
            )

    def recent_answers(self, *, user_id: str | None) -> builtins.list[dict[str, Any]]:
        """The viewer's answers to asks across their projects in the last day, for the Inbox."""
        if user_id is None or user_id == RESERVED_USER_LOCAL:
            return []
        since = now_epoch() - ANSWER_RECEIPT_SECONDS
        event, ticket_row = SqlProjectTicketEvent, SqlProjectTicket
        entries: builtins.list[dict[str, Any]] = []
        with self._session("list_viewer_recent_answers") as session:
            projects = session.scalars(
                select(SqlProject).where(
                    SqlProject.workspace_id == current_workspace_id(),
                    SqlProject.id.in_(accessible_project_ids(user_id)),
                )
            ).all()
            for project in projects:
                ticket_ids = session.scalars(
                    select(event.ticket_id)
                    .where(
                        event.workspace_id == project.workspace_id,
                        event.project_id == project.id,
                        event.kind == EVENT_CODES["comment"],
                        event.session_id.is_(None),
                        event.user_id == user_id,
                        event.created_at >= since,
                    )
                    .distinct()
                    .limit(ANSWER_SCAN)
                ).all()
                stages = _stages(project)
                tickets_by_id = (
                    {
                        ticket.id: ticket
                        for ticket in session.scalars(
                            select(ticket_row).where(
                                ticket_row.workspace_id == project.workspace_id,
                                ticket_row.project_id == project.id,
                                ticket_row.id.in_(ticket_ids),
                            )
                        )
                    }
                    if ticket_ids
                    else {}
                )
                answers = self._recent_answers_by_ticket(
                    session, project.workspace_id, project.id, tickets_by_id, user_id, since
                )
                asks = self._human_asks_by_ticket(
                    session, project, [ticket_id for ticket_id, rows in answers.items() if rows]
                )
                for ticket_id in ticket_ids:
                    ticket = tickets_by_id.get(ticket_id)
                    if ticket is None:
                        continue
                    rows = answers[ticket.id]
                    if not rows:
                        continue
                    receipt = self._answer_receipt(session, ticket, rows[0], asks[ticket.id])
                    entries.append(
                        {
                            "project_id": project.id,
                            "project_name": project.name,
                            "ticket_id": ticket.id,
                            "title": ticket.title,
                            "stage": _stage_snapshot(_stage(stages, _stage_id(ticket))),
                            "reason": "answered",
                            "responders": [user_id],
                            "ask_position": receipt["position"],
                            "raised_at": receipt["answered_at"],
                            "raised_by_session_id": receipt["asker_session_id"],
                            "raised_by_user_id": user_id,
                            "question": receipt["text"],
                            "answer": receipt,
                        }
                    )
        return entries

    def mark_awaiting_worker(self, project_id: str, ticket_id: str, event_id: str) -> None:
        """A person's comment reached the ticket's workers; hold it until one replies."""
        with self._write("mark_ticket_comment_awaiting_worker") as session:
            event = session.get(
                SqlProjectTicketEvent, (current_workspace_id(), project_id, ticket_id, event_id)
            )
            if event is not None and event.notification_state == NOTIFICATION_PENDING:
                event.notification_state = NOTIFICATION_AWAITING_WORKER

    def escalate_unanswered(self, *, before: int) -> int:
        """Privileged delivery worker: comments no worker answered by ``before`` go urgent."""
        with self._write("escalate_unanswered_ticket_comments") as session:
            result = session.execute(
                update(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.notification_state == NOTIFICATION_AWAITING_WORKER,
                    SqlProjectTicketEvent.created_at <= before,
                )
                .values(notification_state=NOTIFICATION_ESCALATED)
            )
            return int(cast(CursorResult, result).rowcount or 0)

    def give_up_stale_notifications(
        self, *, before: int, limit: int = 500
    ) -> builtins.list[dict[str, Any]]:
        """Privileged delivery worker: stop retrying events still undelivered since *before*.

        Marks up to *limit* of them undeliverable, oldest first, in one transaction.

        :returns: Each given-up event's workspace, project, ticket, ID and creation time.
        """
        with self._write("give_up_stale_ticket_notifications") as session:
            rows = session.execute(
                select(
                    SqlProjectTicketEvent.workspace_id,
                    SqlProjectTicketEvent.project_id,
                    SqlProjectTicketEvent.ticket_id,
                    SqlProjectTicketEvent.id,
                    SqlProjectTicketEvent.created_at,
                )
                .where(
                    SqlProjectTicketEvent.notification_state.in_(_UNDELIVERED),
                    SqlProjectTicketEvent.created_at <= before,
                )
                .order_by(SqlProjectTicketEvent.created_at)
                .limit(limit)
            ).all()
            for workspace_id, project_id, ticket_id, event_id, _ in rows:
                session.execute(
                    update(SqlProjectTicketEvent)
                    .where(
                        SqlProjectTicketEvent.workspace_id == workspace_id,
                        SqlProjectTicketEvent.project_id == project_id,
                        SqlProjectTicketEvent.ticket_id == ticket_id,
                        SqlProjectTicketEvent.id == event_id,
                        SqlProjectTicketEvent.notification_state.in_(_UNDELIVERED),
                    )
                    .values(notification_state=NOTIFICATION_UNDELIVERABLE)
                )
            return [
                {
                    "workspace_id": workspace_id,
                    "project_id": project_id,
                    "ticket_id": ticket_id,
                    "event_id": event_id,
                    "created_at": created_at,
                }
                for workspace_id, project_id, ticket_id, event_id, created_at in rows
            ]

    def mark_notified_many(self, project_id: str, events: builtins.list[tuple[str, str]]) -> None:
        """Retire a delivered batch of ``(ticket_id, event_id)`` pairs in one transaction."""
        with self._write("mark_ticket_notifications_queued") as session:
            for ticket_id, event_id in events:
                event = session.get(
                    SqlProjectTicketEvent,
                    (current_workspace_id(), project_id, ticket_id, event_id),
                )
                if event is not None and event.notification_state in _UNDELIVERED:
                    event.notification_state = NOTIFICATION_QUEUED

    def hold_role_wake(
        self,
        project_id: str,
        session_id: str,
        *,
        stable_id: str,
        text: str,
        user_id: str | None,
        identity_id: str | None,
        now: int,
        delay: int,
    ) -> None:
        """Hold a routine turn for *session_id*, to go out with the others held for it.

        The session's first held turn sets when they all go: *delay* seconds after it.
        A retry with the same *stable_id* keeps the turn already held.

        :param user_id: The project's owner, to read the project back at delivery.
        :param identity_id: The role the session belongs to, if it moves to a new one.
        """
        workspace_id = current_workspace_id()
        session_key = _identifier(session_id)
        try:
            with self._write("hold_role_wake") as session:
                held = session.get(SqlProjectRoleWakeHold, (workspace_id, session_key, stable_id))
                if held is not None:
                    return
                deliver_at, last = session.execute(
                    select(
                        func.min(SqlProjectRoleWakeHold.deliver_at),
                        func.max(SqlProjectRoleWakeHold.sequence),
                    ).where(
                        SqlProjectRoleWakeHold.workspace_id == workspace_id,
                        SqlProjectRoleWakeHold.session_id == session_key,
                    )
                ).one()
                session.add(
                    SqlProjectRoleWakeHold(
                        workspace_id=workspace_id,
                        session_id=session_key,
                        stable_id=stable_id,
                        project_id=_identifier(project_id),
                        user_id=user_id,
                        identity_id=_identifier(identity_id) if identity_id else None,
                        text=text,
                        sequence=0 if last is None else last + 1,
                        created_at=now,
                        deliver_at=now + delay if deliver_at is None else deliver_at,
                    )
                )
        except IntegrityError:
            # A concurrent retry of the same turn already holds it.
            return

    def due_role_wakes(self, now: int) -> builtins.list[dict[str, Any]]:
        """Privileged delivery worker: sessions in any workspace whose held turns are due."""
        with self._session("due_role_wakes") as session:
            rows = session.execute(
                select(
                    SqlProjectRoleWakeHold.workspace_id,
                    SqlProjectRoleWakeHold.session_id,
                    func.min(SqlProjectRoleWakeHold.created_at),
                )
                .group_by(SqlProjectRoleWakeHold.workspace_id, SqlProjectRoleWakeHold.session_id)
                .having(func.min(SqlProjectRoleWakeHold.deliver_at) <= now)
            ).all()
        return [
            {"workspace_id": workspace_id, "session_id": session_id, "oldest_at": oldest_at}
            for workspace_id, session_id, oldest_at in rows
        ]

    def held_role_wakes(self, session_id: str) -> builtins.list[dict[str, Any]]:
        """The turns held for *session_id* in this workspace, oldest first."""
        with self._session("held_role_wakes") as session:
            rows = session.scalars(
                select(SqlProjectRoleWakeHold)
                .where(
                    SqlProjectRoleWakeHold.workspace_id == current_workspace_id(),
                    SqlProjectRoleWakeHold.session_id == _identifier(session_id),
                )
                .order_by(SqlProjectRoleWakeHold.sequence, SqlProjectRoleWakeHold.created_at)
            ).all()
            return [
                {
                    "stable_id": row.stable_id,
                    "text": row.text,
                    "project_id": row.project_id,
                    "user_id": row.user_id,
                    "identity_id": row.identity_id,
                    "created_at": row.created_at,
                }
                for row in rows
            ]

    def release_role_wakes(self, session_id: str, stable_ids: Collection[str]) -> None:
        """Forget held turns once they were delivered or can never be."""
        if not stable_ids:
            return
        with self._write("release_role_wakes") as session:
            session.execute(
                delete(SqlProjectRoleWakeHold).where(
                    SqlProjectRoleWakeHold.workspace_id == current_workspace_id(),
                    SqlProjectRoleWakeHold.session_id == _identifier(session_id),
                    SqlProjectRoleWakeHold.stable_id.in_(list(stable_ids)),
                )
            )

    def project_owner_id(self, project_id: str) -> str | None:
        """Privileged delivery worker: a project's current owner, or ``None`` if it is gone."""
        with self._session("project_owner_for_held_turns") as session:
            return session.scalar(
                select(SqlProject.user_id).where(
                    SqlProject.workspace_id == current_workspace_id(),
                    SqlProject.id == _identifier(project_id),
                )
            )

    def postpone_role_wakes(self, session_id: str, until: int) -> None:
        """Retry a session's held turns at *until*, after nothing could take them."""
        with self._write("postpone_role_wakes") as session:
            session.execute(
                update(SqlProjectRoleWakeHold)
                .where(
                    SqlProjectRoleWakeHold.workspace_id == current_workspace_id(),
                    SqlProjectRoleWakeHold.session_id == _identifier(session_id),
                )
                .values(deliver_at=until)
            )

    def mark_notified(self, project_id: str, ticket_id: str, event_id: str) -> None:
        with self._write("mark_ticket_notification_queued") as session:
            event = session.get(
                SqlProjectTicketEvent, (current_workspace_id(), project_id, ticket_id, event_id)
            )
            if event is not None:
                event.notification_state = NOTIFICATION_QUEUED
