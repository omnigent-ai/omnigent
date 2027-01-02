"""Factory's ticket rules over the ticket store: who may do what, and what it records.

Routes and tools both call these functions with a :class:`FactoryCaller` and get
plain data back. Reading needs Viewer; filing a ticket, commenting, editing, moving,
labeling, linking sessions and posting a final update need Editor. Levels compare as
ints: READ, EDIT and MANAGE, which the owner holds. Access is
checked before anything else, so a call that would change nothing still answers
only those allowed to make it.

A write that sets a stage, or posts a final update, locks the project row before
the ticket, the order a stage edit locks in, and checks the stage against the
project's stages under that lock, so a ticket never lands in a stage the edit
removes.

Text an agent's session writes on a ticket (its title, description, label values
and comments) is stored with any secret redacted. The activity entry that records
the write lists each field and rule that matched under ``redacted``, never the
secret. People's own writes are stored as written.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Literal, TypeVar
from urllib.parse import unquote

from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProjectIdentity, current_workspace_id
from omnigent.db.envelope import (
    FACTORY_ENVELOPE_DOMAIN,
    EnvelopeDecodeError,
    get_envelope_cipher,
)
from omnigent.db.envelope_rows import record_unreadable_row
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import redaction
from omnigent.factory.access import LEVEL_NAMES, FactoryCaller, creator_controls, manager_in_person
from omnigent.factory.asks import (
    ASK_EVENT,
    ASK_MEMBERS_MAX,
    ASK_OPTION_MAX_CHARS,
    ASK_OPTIONS_MAX,
    QUESTION,
    Ask,
    answers,
    needs_human,
    normalize_question,
    open_ask,
    raises_ask,
    route_ask,
    without_needs_human,
)
from omnigent.factory.assignees import (
    ASSIGNEE_LABEL,
    REMOVED_ROLE,
    Roles,
    names_a_role,
    project_roles,
    shown_labels,
    stored_assignee,
)
from omnigent.factory.board_scan import SYSTEM_ACTOR
from omnigent.factory.identity_store import (
    IDENTITY_PAGE_MAX,
    api_identity_id,
    effective_router,
    retired_identities,
    reviewer_identities,
)
from omnigent.factory.mentions import (
    outside_markdown_code,
    person_mention_resolver,
    resolved_person_mentions,
)
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.signoffs import (
    APPROVED_LABEL,
    GATE_LABELS,
    KIND_LABEL,
    NEEDS_HUMAN_LABEL,
    OWNER_OK_LABEL,
    RISK_LABEL,
    SIGN_OFFS,
    given_sign_offs,
    label_values,
    pending_sign_offs,
)
from omnigent.factory.stages import (
    CANCELLED,
    DONE,
    Stage,
    Stages,
    project_stages,
    stage_settings_fingerprint,
)
from omnigent.factory.ticket_outputs import (
    OUTPUT_EVENT,
    OUTPUT_URL_MAX_CHARS,
    PULL_REQUEST_OUTPUT,
    linked_pull_requests,
    output_events,
    pull_request_url,
)
from omnigent.factory.ticket_store import (
    EVENT_PAGE_MAX,
    FILTER_COUNT_LANES_MAX,
    FILTER_FIELDS,
    FILTER_NULL,
    RELATED_IDS_MAX,
    TICKET_EVENT_CAP,
    TICKET_PAGE_MAX,
    OwnerSelection,
    Ticket,
    TicketChange,
    TicketEvent,
    TicketEventCapError,
    TicketFilter,
    TicketNumberConflictError,
    TicketNumberCorruptionError,
    TicketNumberExhaustedError,
    TicketProjectNotFoundError,
    TicketSession,
    TicketStoreError,
    parse_id,
    public_event_payload,
    ticket_cursor,
    ticket_filter,
)
from omnigent.factory.work_rules import InvalidWorkRules, WorkRules, project_work_rules
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ

logger = logging.getLogger(__name__)

TITLE_MAX_CHARS = 160
DESCRIPTION_MAX_CHARS = 3_000
COMMENT_MAX_CHARS = 2_000
#: Maximum activity entries inspected for a pinned result, plus one truncation sentinel.
FINAL_RESULT_EVENT_LIMIT = 100
LABELS_MAX = 20
LABEL_KEY_MAX_CHARS = 64
LABEL_VALUE_MAX_CHARS = 256
INVOLVEMENT_MAX_CHARS = 500
#: Longest ticket summary a comment for the human leaves on the card.
LATEST_UPDATE_MAX_CHARS = 300
AUDIENCES = ("human", "agents")
#: A final update must read as plain sentences for a person.
FINAL_UPDATE_MIN_CHARS = 160
FINAL_UPDATE_MIN_PROSE_WORDS = 25
#: Most tickets the board summary counts in one stage; it says "more" past that.
SUMMARY_STAGE_COUNT_MAX = 500
#: Most tickets one filtered board cell counts; it says "more" past that ("100+").
FILTER_COUNT_MAX = 100
#: Marks a cursor bound to one filter; the store's own cursor follows its fingerprint.
_FILTER_CURSOR_PREFIX = "f1."
#: Marks a lanes cursor; its group and the page's last value, encoded, follow.
_LANE_CURSOR_PREFIX = "l1."
#: Most tickets one search or ``completed_since`` call reads, newest first; its cursor
#: resumes the scan.
SCAN_MAX = 500
SEARCH_PAGE_DEFAULT = 20
SEARCH_TERMS_MAX = 8
SEARCH_SNIPPET_CHARS = 160
#: Stage moves a completion-date read takes at a time, newest first: a few, then pages.
COMPLETION_FIRST_PAGE = 10
COMPLETION_PAGE = EVENT_PAGE_MAX
#: Activity reads one ``completed_since`` listing makes before it stops at a ticket:
#: each history read counts one, plus one per entry it returns.
COMPLETED_SINCE_EVENT_BUDGET = 1_000
#: Most of a ticket's latest pull requests its listing returns, from one bounded read.
PULL_REQUESTS_MAX = 20

_Hit = TypeVar("_Hit")

_CODE_OR_LINK = re.compile(r"`[^`]*`|https?://\S+|\S*/\S+")
_IDENTIFIER = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,}\b", re.IGNORECASE)
_PROSE_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]+")
_MENTION_AT = re.compile(r"(?<![\w@])@(?=[^\s@])")
#: What an agent's text becomes when the secret scan fails, and the rule its audit names.
_REDACTED_ALL = redaction.REDACTED_TEXT
SCAN_FAILED_RULE = redaction.SCAN_FAILED_RULE


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _ticket_not_found() -> OmnigentError:
    return OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)


def require_level(caller: FactoryCaller, min_level: int) -> None:
    """Refuse *caller* unless they hold *min_level*; nobody is anonymous but a
    single-user server's owner.

    :raises OmnigentError: ``FORBIDDEN``.
    """
    if caller.principal_id is None and caller.project.user_id is not None:
        raise OmnigentError("Sign in to work on this board", code=ErrorCode.FORBIDDEN)
    if caller.level < min_level:
        raise OmnigentError(
            f"This needs {LEVEL_NAMES[min_level]} access to the project",
            code=ErrorCode.FORBIDDEN,
        )


@contextmanager
def _store_errors(cap_hint: str = "") -> Iterator[None]:
    try:
        yield
    except TicketEventCapError as exc:
        raise OmnigentError(f"{exc}{cap_hint}", code=ErrorCode.CONFLICT) from exc
    except (TicketNumberConflictError, TicketNumberExhaustedError) as exc:
        raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
    except TicketNumberCorruptionError as exc:
        raise OmnigentError(
            "Ticket numbering is unavailable", code=ErrorCode.INTERNAL_ERROR
        ) from exc
    except TicketProjectNotFoundError as exc:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND) from exc
    except TicketStoreError as exc:
        raise _invalid(str(exc)) from exc


# ── Checks ──────────────────────────────────────────────────────────────────


def _text(value: str, name: str, max_chars: int) -> str:
    trimmed = value.strip()
    if not trimmed:
        raise _invalid(f"The {name} must not be empty")
    if len(trimmed) > max_chars:
        raise _invalid(f"The {name} can be at most {max_chars} characters")
    return trimmed


def _description(value: str) -> str:
    if len(value) > DESCRIPTION_MAX_CHARS:
        raise _invalid(f"The description can be at most {DESCRIPTION_MAX_CHARS} characters")
    return value


def _label(label: Mapping[str, Any]) -> dict[str, str]:
    key, value = label.get("key"), label.get("value") or ""
    if not isinstance(key, str) or not key.strip() or len(key.strip()) > LABEL_KEY_MAX_CHARS:
        raise _invalid(f"A label key must be 1-{LABEL_KEY_MAX_CHARS} characters")
    if not isinstance(value, str) or len(value) > LABEL_VALUE_MAX_CHARS:
        raise _invalid(f"A label value must be text of at most {LABEL_VALUE_MAX_CHARS} characters")
    return {"key": key.strip(), "value": value}


def _labels(
    factory: FactoryRuntime, project: Project, labels: Sequence[Mapping[str, Any]]
) -> list[dict[str, str]]:
    """*labels* checked, with an assignee in its stored form."""
    checked = [_label(label) for label in labels]
    if len({label["key"] for label in checked}) != len(checked):
        raise _invalid("Label keys must be unique")
    if len(checked) > LABELS_MAX:
        raise _invalid(f"A ticket can have at most {LABELS_MAX} labels")
    factory.validate_ticket_labels(project, checked)
    if any(label["key"] == ASSIGNEE_LABEL for label in checked):
        roles = project_roles(factory.identities, project)
        checked = [
            {**label, "value": stored_assignee(label["value"], roles)}
            if label["key"] == ASSIGNEE_LABEL
            else label
            for label in checked
        ]
    return checked


def labels_after(
    current: Sequence[Mapping[str, str]],
    add: Sequence[Mapping[str, str]],
    remove: Sequence[str],
) -> list[dict[str, str]]:
    """The labels left after adding *add* (replacing same-key labels in place) and
    removing the keys *remove* from *current*."""
    added = {label["key"]: dict(label) for label in add}
    result = [
        added.pop(label["key"], dict(label)) for label in current if label["key"] not in remove
    ]
    result += added.values()
    if len(result) > LABELS_MAX:
        raise _invalid(f"A ticket can have at most {LABELS_MAX} labels")
    return result


def _related(ticket_id: str | None, related_ids: Sequence[str]) -> list[str]:
    if len(related_ids) > RELATED_IDS_MAX:
        raise _invalid(f"A ticket can list at most {RELATED_IDS_MAX} related tickets")
    parsed = [parse_id(value) for value in related_ids]
    if any(value is None for value in parsed):
        raise _invalid("A related ticket must be a ticket id")
    if ticket_id is not None and ticket_id in parsed:
        raise _invalid("A ticket can't be related to itself")
    return list(dict.fromkeys(value for value in parsed if value is not None))


def _scanned(
    caller: FactoryCaller,
    field: str,
    text: str,
    max_chars: int | None,
    found: list[dict[str, Any]],
) -> str:
    """Leave human text unchanged; fail closed for agents and bound the redacted text."""
    session_id = caller.actor.session_id
    if session_id is None or not text:
        return text
    count = len(found)
    stored = redaction.scan_text(text, field, found)
    if len(found) == count:
        return text
    rules = found[-1]["rules"]
    logger.info(
        "Secret scan matched the %s field for a ticket write in project %s, session %s: %s",
        field,
        caller.project.id,
        session_id,
        ", ".join(rules),
    )
    return stored[:max_chars]


# Control, format (bidi, zero-width), surrogate, private-use, unassigned and line or
# paragraph separator characters.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def _ask_options(options: Sequence[str] | None) -> tuple[str, ...]:
    """Validate choices before and after scanning, counting Unicode code points."""
    if options is None or options == [] or options == ():
        return ()
    if isinstance(options, str) or not 2 <= len(options) <= ASK_OPTIONS_MAX:
        raise _invalid("ask_options needs 2–6 unique choices")
    if any(not isinstance(option, str) for option in options):
        raise _invalid("Each ask_options choice must be text")
    trimmed = tuple(option.strip() for option in options)
    if any(not 1 <= len(option) <= ASK_OPTION_MAX_CHARS for option in trimmed):
        raise _invalid("Each ask_options choice needs 1–120 Unicode code points after trimming")
    # A click posts the choice as the person's own comment, so it must read exactly as shown.
    if any(
        unicodedata.category(char) in _HIDDEN_CATEGORIES for option in trimmed for char in option
    ):
        raise _invalid(
            "ask_options choices must be one line with no control or invisible characters"
        )
    # A mention hidden in a link would route the posted answer to someone it doesn't show.
    if any("@" in option for option in trimmed):
        raise _invalid("ask_options choices can't contain @")
    if len({unicodedata.normalize("NFKC", option).casefold() for option in trimmed}) != len(
        trimmed
    ):
        raise _invalid("ask_options choices must be unique after trimming and secret scanning")
    return trimmed


def _outputs(
    caller: FactoryCaller, outputs: Sequence[Mapping[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    """The output events for *outputs*. An agent's link must pass the secret scan whole,
    since a redacted link wouldn't open."""
    events = output_events(outputs)
    # Canonical links may lower-case the path, which hides a mixed-case secret: scan both.
    written = [str(output.get("url", "")) for output in outputs]
    stored = [payload["url"] for _, payload in events]
    for index, url in [*enumerate(written), *enumerate(stored)]:
        if _scanned(caller, f"output:{index}", url, OUTPUT_URL_MAX_CHARS, []) != url:
            raise _invalid(
                "A pull request link cannot be stored because it matched the secret scan"
            )
    return events


def _scanned_labels(
    caller: FactoryCaller, labels: list[dict[str, str]], found: list[dict[str, Any]]
) -> list[dict[str, str]]:
    stored = []
    for index, label in enumerate(labels):
        value = _scanned(caller, f"label:{index}", label["value"], LABEL_VALUE_MAX_CHARS, found)
        if label["key"] == ASSIGNEE_LABEL and value != label["value"]:
            raise _invalid("The assignee cannot be stored because it matched the secret scan")
        stored.append({**label, "value": value})
    return stored


def _redacted_writes(
    found: list[dict[str, Any]], changes: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The hits in *found* on fields that *changes* writes."""
    return [
        entry
        for entry in found
        if ("labels" if entry["field"].startswith("label:") else entry["field"]) in changes
    ]


def _audience(caller: FactoryCaller, requested: str | None, *, final: bool) -> str:
    """People write for the human by default and agent sessions for agents; a final
    update is always for the human."""
    if requested is not None and requested not in AUDIENCES:
        raise _invalid(f"audience must be one of {', '.join(AUDIENCES)}")
    if final:
        if requested == "agents":
            raise _invalid("A final update is for the human; omit audience or set it to human")
        return "human"
    if requested is not None:
        return requested
    return "agents" if caller.source_session_id is not None else "human"


def final_update_problem(text: str) -> str | None:
    """Why *text* doesn't read as a final update written for a person, or ``None``."""
    if len(text.strip()) < FINAL_UPDATE_MIN_CHARS:
        return "too short to cover what was delivered, what it means, caveats and evidence"
    prose = _IDENTIFIER.sub(" ", _CODE_OR_LINK.sub(" ", text))
    if len(_PROSE_WORD.findall(prose)) < FINAL_UPDATE_MIN_PROSE_WORDS:
        return "mostly ids, hashes, paths or code rather than plain-language sentences"
    return None


def _require_final_prose(text: str) -> None:
    problem = final_update_problem(text)
    if problem is not None:
        raise _invalid(
            f"A final update is for the human, so it wasn't posted: it reads as {problem}. "
            "Say in a few plain sentences what was delivered or decided, what it means "
            "for them, any caveats or follow-ups, and where the evidence is."
        )


def _stages(project: Project | None) -> Stages:
    """The stages of *project*, as locked by the write; it's gone when ``None``."""
    if project is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    return project_stages(factory_settings(project.config))


def _stage(stages: Stages, stage_id: str) -> Stage:
    stage = stages.get(stage_id)
    if stage is None:
        raise _invalid(f"{stage_id!r} isn't one of this project's stages")
    return stage


def _require_complete(stage: Stage | None) -> None:
    if stage is None or not stage.is_complete:
        raise _invalid(
            "A final update is only for a ticket in an end stage; "
            "move it to one in the same edit, or post an ordinary comment"
        )


def _answers_person(factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str) -> bool:
    """Whether an agent's comment answers a person's comment handed to a worker."""
    return caller.source_session_id is not None and factory.tickets.awaiting_worker(
        caller.project.id, ticket_id, session_id=caller.source_session_id
    )


def _agent_default(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    requested: str | None,
    *,
    final: bool,
    answering: bool,
) -> str | None:
    """``human`` for an agent's comment that names no audience, when it answers a
    person's comment or comes from the project's router session; else ``None``."""
    if requested is not None or final or caller.source_session_id is None:
        return None
    if answering:
        return "human"
    identity = factory.session_identity(caller.source_session_id, caller.project.id)
    if identity is None:
        return None
    page = factory.identities.list_identities(caller.project.id, limit=IDENTITY_PAGE_MAX)
    router = effective_router(
        factory_settings(caller.project.config), [item.id for item in page.items]
    )
    return "human" if identity == router else None


def _comment(
    caller: FactoryCaller, text: str, audience: str | None, final: bool
) -> dict[str, Any]:
    shown_to = _audience(caller, audience, final=final)
    found: list[dict[str, Any]] = []
    field = "final_update" if final else "comment"
    stored = _scanned(caller, field, text, COMMENT_MAX_CHARS, found)
    payload: dict[str, Any] = {"text": stored, "audience": shown_to}
    if final:
        _require_final_prose(stored)
        payload["final"] = True
    if found:
        payload["redacted"] = found
    return payload


def _summary(comment: dict[str, Any] | None, original: str | None) -> str | None:
    if comment is None or comment["audience"] != "human":
        return None
    summary = comment["text"][:LATEST_UPDATE_MAX_CHARS]
    found = comment.get("redacted", [])
    if found and original is not None and summary != original[:LATEST_UPDATE_MAX_CHARS]:
        if SCAN_FAILED_RULE in found[0]["rules"]:
            rules = (SCAN_FAILED_RULE,)
        else:
            try:
                _, rules = redaction.redact_log_text_with_hits(
                    original, hit_prefix_chars=LATEST_UPDATE_MAX_CHARS
                )
            except Exception:  # noqa: BLE001 — the stored comment is already sanitized
                rules = (SCAN_FAILED_RULE,)
        comment["redacted"] = [entry for entry in found if entry["field"] != "latest_update"] + [
            {"field": "latest_update", "rules": list(rules)}
        ]
    return summary


# ── Views ───────────────────────────────────────────────────────────────────


def _roles_for(
    factory: FactoryRuntime, project: Project, label_lists: Sequence[Sequence[Mapping[str, Any]]]
) -> Roles:
    """The project's roles, read only when some label assigns one."""
    if any(names_a_role(labels) for labels in label_lists):
        return project_roles(factory.identities, project)
    return Roles()


def ticket_view(ticket: Ticket, roles: Roles) -> dict[str, Any]:
    """A ticket as plain data, its assignee shown by the role's current name."""
    return {
        "id": ticket.id,
        "project_id": ticket.project_id,
        "number": ticket.number,
        "title": ticket.title,
        "description": ticket.description,
        "stage_id": ticket.stage_id,
        "priority": ticket.priority,
        "labels": shown_labels(ticket.labels, roles),
        "related_ids": list(ticket.related_ids),
        "latest_update": ticket.latest_update,
        "requested_by": ticket.requested_by,
        "owner_id": ticket.owner_id,
        "comment_count": ticket.comment_count,
        "last_position": ticket.next_event_position - 1,
        "created_at": ticket.created_at,
        "updated_at": ticket.updated_at,
    }


def _event_labels(event: TicketEvent) -> list[Mapping[str, Any]]:
    changes = event.payload.get("changes")
    labels = changes.get("labels") if isinstance(changes, dict) else event.payload.get("labels")
    return labels if isinstance(labels, list) else []


def _event_body(event: TicketEvent) -> str | None:
    """The text the activity feed presents for an event."""
    field = "question" if event.kind == ASK_EVENT else "text"
    body = event.payload.get(field)
    return (
        body
        if event.kind in ("comment", "execution", ASK_EVENT) and isinstance(body, str)
        else None
    )


def event_view(
    event: TicketEvent,
    roles: Roles,
    *,
    people: Iterable[str] = (),
    mention_roles: Iterable[str] = (),
    visible_people: Iterable[str] | None = None,
    resolve_person_mentions: Callable[[str], list[dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """An activity entry as plain data; labels it records show roles by current name."""
    payload = public_event_payload(event)
    payload.pop("person_mentions", None)
    changes = payload.get("changes")
    if isinstance(changes, dict) and isinstance(changes.get("labels"), list):
        payload["changes"] = {**changes, "labels": shown_labels(changes["labels"], roles)}
    elif isinstance(payload.get("labels"), list):
        payload["labels"] = shown_labels(payload["labels"], roles)
    body = _event_body(event)
    if body is not None:
        person_mentions = (
            resolve_person_mentions(body)
            if resolve_person_mentions is not None
            else resolved_person_mentions(
                body, people, roles=mention_roles, visible=visible_people
            )
        )
        if person_mentions:
            payload["person_mentions"] = person_mentions
    view = {
        "id": event.id,
        "ticket_id": event.ticket_id,
        "position": event.position,
        "kind": event.kind,
        "user_id": event.actor.user_id,
        "session_id": event.actor.session_id,
        "payload": payload,
        "created_at": event.created_at,
    }
    # The reserved system writer's user id is the owner's; only the display uses this.
    if event.actor.agent_id == SYSTEM_ACTOR:
        view["system"] = True
    return view


def _event_views(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket: Ticket,
    events: Sequence[TicketEvent],
) -> list[dict[str, Any]]:
    """Public event views, enriching only pages that contain a possible person mention."""
    bodies = [_event_body(event) for event in events]
    roles = _roles_for(factory, caller.project, [_event_labels(event) for event in events])
    resolve_people = any(
        body is not None and _MENTION_AT.search(outside_markdown_code(body)) for body in bodies
    )
    if not resolve_people:
        return [event_view(event, roles) for event in events]
    try:
        mention_roles = roles if roles.names else project_roles(factory.identities, caller.project)
        people, complete = factory.project_members_with_completeness(
            caller.project, limit=ASK_MEMBERS_MAX
        )
    except Exception:
        logger.warning("Could not resolve ticket person mentions", exc_info=True)
        return [event_view(event, roles) for event in events]
    if not complete:
        return [event_view(event, roles) for event in events]
    visible_people = None
    if caller.level < LEVEL_MANAGE:
        visible_people = {
            person
            for person in (
                caller.user_id,
                ticket.owner_id,
                ticket.requested_by,
                *(event.actor.user_id for event in events),
            )
            if person is not None
        }
    resolve_person_mentions = person_mention_resolver(
        people,
        roles=mention_roles.names.values(),
        visible=visible_people,
    )
    return [
        event_view(
            event,
            roles,
            people=people,
            mention_roles=mention_roles.names.values(),
            visible_people=visible_people,
            resolve_person_mentions=resolve_person_mentions,
        )
        for event in events
    ]


def _session_view(link: TicketSession) -> dict[str, Any]:
    return {
        "ticket_id": link.ticket_id,
        "session_id": link.session_id,
        "involvement": link.involvement,
        "created_at": link.created_at,
    }


def _shown(factory: FactoryRuntime, project: Project, ticket: Ticket) -> dict[str, Any]:
    return ticket_view(ticket, _roles_for(factory, project, [ticket.labels]))


def _with_ask(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket: Ticket,
    raised: TicketEvent | None = None,
    *,
    previous_stage_id: str | None = None,
) -> dict[str, Any]:
    """*ticket* with its open ask, why, who it's routed to and its question, and when it
    finished (see :func:`completed_at`).

    Reads the latest ``ask`` event, by index, only while ``needs-human`` is set, and its
    stage moves only while it's in an end stage.
    """
    ask = None
    if needs_human(ticket.labels) is not None:
        latest = raised or factory.tickets.latest_event(ticket.project_id, ticket.id, ASK_EVENT)
        ask = open_ask(
            ticket.labels,
            latest,
            requested_by=ticket.requested_by,
            stage_id=ticket.stage_id,
            previous_stage_id=previous_stage_id,
            owner=caller.project.user_id,
            settings=factory_settings(caller.project.config),
        )
    return {
        **_shown(factory, caller.project, ticket),
        "ask": ask.view(owner=caller.project.user_id) if ask is not None else None,
        "completed_at": completed_at(factory, ticket, _stages(caller.project)),
    }


# ── Sign-offs and asks ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Reads:
    """What a write reads before its transaction: who an ask it raises can be routed
    to, and whether the caller's session is one of the project's reviewers or its router."""

    members: Mapping[str, int] = field(default_factory=dict)
    role_names: tuple[str, ...] = ()
    from_reviewer: bool = False
    from_router: bool = False
    #: Whether the caller has the creator's controls in person, read before the transaction.
    creator: bool = field(kw_only=True)


def _reads(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    labels: Sequence[Mapping[str, Any]],
    removed: Collection[str] = (),
    *,
    creator: bool,
    session: Session | None = None,
) -> _Reads:
    keys = {label["key"] for label in labels} | set(removed)
    # *creator* was read before the transaction; recheck only who is acting, as it stands now.
    creator = creator and manager_in_person(caller)
    members: Mapping[str, int] = {}
    role_names: tuple[str, ...] = ()
    if NEEDS_HUMAN_LABEL in keys:
        members = factory.project_members(caller.project, limit=ASK_MEMBERS_MAX)
        role_names = tuple(project_roles(factory.identities, caller.project).names.values())
    acting_as = None
    if keys & {APPROVED_LABEL, RISK_LABEL, KIND_LABEL} and caller.source_session_id is not None:
        acting_as = factory.session_identity(
            caller.source_session_id,
            caller.project.id,
            session=session,
            lock=session is not None and APPROVED_LABEL in keys,
        )
    if acting_as is None:
        return _Reads(members, role_names, creator=creator)
    settings = factory_settings(caller.project.config)
    from_router = False
    if KIND_LABEL in keys:
        identities = factory.identities.list_identities(caller.project.id, limit=IDENTITY_PAGE_MAX)
        from_router = acting_as == effective_router(
            settings, [item.id for item in identities.items]
        )
    return _Reads(
        members,
        role_names,
        from_reviewer=acting_as in reviewer_identities(settings),
        from_router=from_router,
        creator=creator,
    )


def _approval_context(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    project: Project,
    session: Session,
    labels: Sequence[Mapping[str, Any]],
    removed: Collection[str] = (),
    *,
    creator: bool,
) -> tuple[FactoryCaller, _Reads]:
    """Recheck approval authority under the project's lock, retaining the turn cap."""
    if not factory.project_active(project):
        raise _ticket_not_found()
    if caller.source_session_id is not None:
        from omnigent.factory.access import agent_caller

        current = agent_caller(
            factory,
            project,
            caller.source_session_id,
            caller.user_id,
            caller.level_cap,
            session=session,
        )
    else:
        level = factory.project_level(project, caller.user_id, session=session) or 0
        if caller.level_cap is not None:
            level = min(level, caller.level_cap)
        current = replace(caller, project=project, level=level)
    require_level(current, LEVEL_EDIT)
    return current, _reads(factory, current, labels, removed, creator=creator, session=session)


@dataclass(frozen=True)
class _Settled:
    """The labels a write leaves, the ask it raises, and what answered an open ask.

    :param previous: The ask that was open before the write.
    :param acted: Someone who may answer *previous* made this write.
    """

    labels: list[dict[str, str]]
    raised: Ask | None = None
    cleared_by: str | None = None
    previous: Ask | None = None
    acted: bool = False


def _settle(
    caller: FactoryCaller,
    reads: _Reads,
    *,
    before: Sequence[Mapping[str, Any]],
    after: list[dict[str, str]],
    requested_by: str | None,
    stage_id: str,
    previous_stage_id: str | None = None,
    latest_ask: TicketEvent | None,
    comment: str | None,
    explicit: bool,
    choice_question: bool = False,
    original_comment: str | None = None,
    original_labels: Sequence[Mapping[str, Any]] | None = None,
    filing: bool = False,
) -> _Settled:
    """Check the sign-offs a write gives, and raise or answer an ask, from locked labels.

    :param explicit: The write itself adds or removes ``needs-human``, so it never
        answers an ask on its own.
    """
    owner = caller.project.user_id
    given = given_sign_offs(
        caller,
        before,
        after,
        from_reviewer=reads.from_reviewer,
        from_router=reads.from_router,
        filing=filing,
        creator=reads.creator,
    )
    settings = factory_settings(caller.project.config)
    current = open_ask(
        before,
        latest_ask,
        requested_by=requested_by,
        owner=owner,
        stage_id=stage_id,
        previous_stage_id=previous_stage_id,
        settings=settings,
    )
    routing_labels = original_labels if original_labels is not None else after
    # Raw secret equality is not stored, so resubmitting a redacted question refreshes routing.
    if raises_ask(before, routing_labels):
        routing_question = original_comment if original_comment is not None else comment
        ask = route_ask(
            routing_labels,
            requested_by=requested_by,
            owner=owner,
            members=reads.members,
            asker=caller.user_id if caller.source_session_id is None else None,
            question=routing_question
            if routing_question is not None
            else needs_human(routing_labels),
            choice_question=choice_question,
            roles=reads.role_names,
            stage_id=stage_id,
            previous_stage_id=previous_stage_id,
            settings=settings,
        )
        stored_question = comment if comment is not None else needs_human(after)
        ask = replace(ask, question=normalize_question(stored_question))
        if (
            caller.source_session_id is not None
            and ask.reason == QUESTION
            and ask.question is None
        ):
            raise _invalid(
                "A needs-human ask needs the exact question: "
                "put it in the `needs-human` label value, "
                "or create the ticket first and ask with ticket_update and `comment`."
                if filing
                else "A needs-human ask needs the exact question: put it in `comment`, "
                "with an @mention of the person who decides."
            )
        return _Settled(after, raised=ask, previous=current)
    acted = current is not None and answers(caller, current, creator=reads.creator)
    if explicit or not acted:
        return _Settled(after, previous=current, acted=acted)
    signed = [
        key
        for key in given
        if key in GATE_LABELS or (key == APPROVED_LABEL and current.reason == APPROVED_LABEL)
    ]
    if comment is not None:
        cleared_by = "comment"
    elif signed:
        owed = set(
            pending_sign_offs(
                after,
                requested_by=requested_by,
                owner=owner,
                stage_id=stage_id,
                previous_stage_id=previous_stage_id,
                agent_ask=current.asker is None,
                settings=settings,
            )
        )
        if current.reason != APPROVED_LABEL:
            owed.discard(APPROVED_LABEL)
        if current.reason in SIGN_OFFS and current.reason not in label_values(after):
            owed.add(current.reason)
        if owed:
            return _Settled(after, previous=current, acted=True)
        cleared_by = signed[-1]
    else:
        return _Settled(after, previous=current, acted=True)
    return _Settled(
        without_needs_human(after), cleared_by=cleared_by, previous=current, acted=True
    )


def _marked(
    comment: dict[str, Any] | None,
    settled: _Settled,
    audience: str | None,
    caller: FactoryCaller,
) -> Any:
    """*comment* as an ask or an answer records it. An agent writing on the ask it
    raised, which is still open, writes for the human unless it says otherwise."""
    if comment is None:
        return None
    if settled.raised is not None:
        return {**comment, "audience": audience or "human", "ask": True}
    if settled.cleared_by == "comment":
        return {**comment, "cleared_needs_human": True}
    asked = settled.previous
    own_ask = asked is not None and asked.raised_by_session_id == caller.source_session_id
    if audience is None and caller.source_session_id is not None and own_ask:
        return {**comment, "audience": "human"}
    return comment


def _ask_events(
    settled: _Settled, *, redacted: Sequence[dict[str, Any]] = ()
) -> tuple[tuple[str, dict[str, Any]], ...]:
    if settled.raised is None:
        return ()
    payload = settled.raised.payload()
    if redacted:
        payload["redacted"] = list(redacted)
    return ((ASK_EVENT, payload),)


# ── Writes ──────────────────────────────────────────────────────────────────


def create_ticket(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    title: str,
    description: str = "",
    stage_id: str | None = None,
    priority: int = 0,
    labels: Sequence[Mapping[str, Any]] = (),
    related_ids: Sequence[str] = (),
    external_ref: str | None = None,
    source_ticket_id: str | None = None,
    follow_up_for: str | None = None,
) -> dict[str, Any]:
    """File a ticket, in the project's initial stage unless *stage_id* names another.

    Filing needs Editor, as do its labels, related tickets and another stage.
    """
    require_level(caller, LEVEL_EDIT)
    factory.require_coordination(caller.source_session_id, "Filing tickets")
    linked: list[tuple[str, dict[str, Any]]] = []
    if external_ref is not None:
        # The file service imports ticket permissions, so load its validator after initialization.
        from omnigent.factory.files import validated_link_url

        url = validated_link_url(external_ref)
        for candidate in (external_ref, url, unquote(url)):
            if _scanned(caller, "external_ref", candidate, OUTPUT_URL_MAX_CHARS, []) != candidate:
                raise _invalid(
                    "The external link cannot be stored because it matched the secret scan"
                )
        linked.append((OUTPUT_EVENT, {"type": "link", "url": url}))
        try:
            pull_request_url(url)
        except OmnigentError:
            pass
        else:
            # A pull request also lists among the ticket's pull requests, as a linked output does.
            linked.extend(_outputs(caller, [{"type": PULL_REQUEST_OUTPUT, "url": url}]))
    found: list[dict[str, Any]] = []
    title = _scanned(
        caller, "title", _text(title, "title", TITLE_MAX_CHARS), TITLE_MAX_CHARS, found
    )
    description = _scanned(
        caller, "description", _description(description), DESCRIPTION_MAX_CHARS, found
    )
    validated_labels = _labels(factory, caller.project, labels)
    stored = _scanned_labels(caller, validated_labels, found)
    created: dict[str, Any] = {"title": title, "description": description, "labels": stored}
    if priority:
        created["priority"] = priority
    if found:
        created["redacted"] = found
    related = _related(None, related_ids)
    if follow_up_for not in (None, "source_owner", "caller"):
        raise _invalid("Choose source_owner or caller for follow-up attribution")
    if follow_up_for is not None and source_ticket_id is None:
        raise _invalid("Follow-up attribution requires a source ticket")
    if follow_up_for == "source_owner" and caller.source_session_id is None:
        raise _invalid("Direct human follow-ups use the caller as requester and owner")
    attribution = follow_up_for or ("source_owner" if caller.source_session_id else "caller")
    source_id = parse_id(source_ticket_id) if source_ticket_id is not None else None
    if source_ticket_id is not None:
        if source_id is None:
            raise _ticket_not_found()
        related = _related(None, list(dict.fromkeys([*related, source_id])))
        created["source_ticket_id"] = source_id
    current = caller
    current_reads: _Reads | None = None

    def settle_creation(requester: str | None, reads: _Reads) -> list[tuple[str, dict[str, Any]]]:
        settled = _settle(
            current,
            reads,
            before=[],
            after=stored,
            filing=True,
            requested_by=requester,
            stage_id=stage_id or _stages(current.project).initial.id,
            latest_ask=None,
            comment=None,
            explicit=True,
            original_labels=validated_labels,
        )
        return [*_ask_events(settled), *linked]

    # Read before the transaction, and only for a ticket filed with owner-ok.
    creator = creator_controls(
        factory, caller, needed=OWNER_OK_LABEL in {label["key"] for label in stored}
    )
    events = (
        settle_creation(caller.user_id, _reads(factory, caller, stored, creator=creator))
        if source_id is None
        else []
    )

    def check_project(session: Session, project: Project) -> None:
        nonlocal current, current_reads
        current, current_reads = _approval_context(
            factory, caller, project, session, stored, creator=creator
        )
        given_sign_offs(
            current,
            (),
            stored,
            from_reviewer=current_reads.from_reviewer,
            from_router=current_reads.from_router,
            filing=True,
            creator=current_reads.creator,
        )

    def choose_requester(
        session: Session,
    ) -> tuple[str | None, Sequence[tuple[str, dict[str, Any]]], dict[str, Any]]:
        assert source_id is not None and current_reads is not None
        source = factory.tickets.get_ticket(caller.project.id, source_id, session=session)
        if source is None:
            raise _ticket_not_found()
        audit = {"follow_up_for": attribution}
        requester = source.owner_id if attribution == "source_owner" else caller.user_id
        return requester, settle_creation(requester, current_reads), audit

    def choose(project: Project | None) -> tuple[str, dict[str, Any]]:
        stages = _stages(project)
        # Validate against the registry under the existing creation lock.
        kind = next((label["value"] for label in stored if label["key"] == KIND_LABEL), None)
        if kind is not None and project is not None:
            rules = project_work_rules(factory_settings(project.config))
            if not any(item.id == kind for item in rules.kinds):
                raise _invalid("Choose an existing ticket kind or file without one")
        stage = stages.initial if stage_id is None else _stage(stages, stage_id)
        if stage.id != stages.initial.id:
            require_level(caller, LEVEL_EDIT)
        return stage.id, {"stage": stage.snapshot()}

    with _store_errors():
        ticket, recorded = factory.tickets.create_ticket_recording(
            caller.project.id,
            title=title,
            description=description,
            priority=priority,
            choose_stage=choose,
            check_project=check_project
            if source_id is not None or any(label["key"] in SIGN_OFFS for label in stored)
            else None,
            actor=caller.actor,
            labels=stored,
            related_ids=related,
            requested_by=caller.user_id,
            choose_requester=choose_requester if source_id is not None else None,
            payload=created,
            events=events,
        )
    # Published as soon as the commit returns, before any read that could still fail.
    factory.ticket_events_written(ticket, recorded)
    factory.queue_usage(
        "ticket.filed",
        project_id=caller.project.id,
        user_id=None if caller.source_session_id else caller.user_id,
        session_id=caller.source_session_id,
        author=caller.author_kind,
        subject_id=ticket.id,
    )
    for event in recorded:
        if event.kind == ASK_EVENT:
            name, properties = "ticket.asked", {"reason": event.payload["reason"]}
        elif event.kind == "comment":
            name, properties = "ticket.commented", {"audience": event.payload["audience"]}
        else:
            continue
        factory.queue_usage(
            name,
            project_id=caller.project.id,
            user_id=None if caller.source_session_id else caller.user_id,
            session_id=caller.source_session_id,
            author=caller.author_kind,
            subject_id=ticket.id,
            props=properties,
        )
    return _with_ask(factory, current, ticket)


def _outcome_change(events: Sequence[TicketEvent]) -> str | None:
    """The outcome a stage move gave the ticket, ``reopened`` if it left its end stage, or
    ``None`` if its outcome didn't change, as when it moves between two done stages."""
    move = next((e.payload for e in events if e.kind == "updated" and "stage" in e.payload), None)
    if move is None:
        return None
    before = move.get("previous_stage", {}).get("outcome")
    after = move["stage"].get("outcome")
    return None if after == before else after or "reopened"


def _check_position(ticket: Ticket, expected: int | None) -> None:
    if expected is not None and ticket.next_event_position - 1 != expected:
        raise OmnigentError("Ticket changed; reload before writing", code=ErrorCode.CONFLICT)


def update_ticket(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
    stage_id: str | None = None,
    priority: int | None = None,
    expected_last_position: int | None = None,
    add_labels: Sequence[Mapping[str, Any]] = (),
    remove_labels: Sequence[str] = (),
    related_ids: Sequence[str] | None = None,
    comment: str | None = None,
    ask_options: Sequence[str] | None = None,
    audience: str | None = None,
    final: bool = False,
    outputs: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Edit a ticket's fields, move it, change its labels, post a comment and add its
    outputs (the pull requests its work opened), at once.

    Label adds and removes apply to the labels as they are when the write commits,
    so concurrent label edits all survive. A final update is valid only when the
    ticket is in, or this edit moves it into, an end stage, done or cancelled. A stage
    move on its own may use the activity entries kept for moves; one batched with other
    edits can't, except a final update posted with a lone move into an end stage, which
    counts as part of the move.
    """
    require_level(caller, LEVEL_EDIT)
    factory.require_coordination(caller.source_session_id, "Editing tickets")
    ticket_key = parse_id(ticket_id)
    if ticket_key is None:
        raise _ticket_not_found()
    if final and comment is None:
        raise _invalid("A final update needs its comment")
    found: list[dict[str, Any]] = []
    options = _ask_options(ask_options)
    options = _ask_options(
        [
            _scanned(caller, f"ask_options:{index}", option, None, found)
            for index, option in enumerate(options)
        ]
    )
    new_title = (
        _scanned(caller, "title", _text(title, "title", TITLE_MAX_CHARS), TITLE_MAX_CHARS, found)
        if title is not None
        else None
    )
    new_description = (
        _scanned(caller, "description", _description(description), DESCRIPTION_MAX_CHARS, found)
        if description is not None
        else None
    )
    validated_labels = _labels(factory, caller.project, add_labels)
    added = _scanned_labels(caller, validated_labels, found)
    removed = {key.strip() for key in remove_labels}
    if removed & {label["key"] for label in added}:
        raise _invalid("A label key can't be both added and removed")
    related = _related(ticket_key, related_ids) if related_ids is not None else None
    linked = _outputs(caller, outputs)
    answering = comment is not None and _answers_person(factory, caller, ticket_key)
    default = (
        _agent_default(factory, caller, audience, final=final, answering=answering)
        if comment is not None
        else None
    )
    comment = _text(comment, "comment", COMMENT_MAX_CHARS) if comment is not None else None
    posted = _comment(caller, comment, audience or default, final) if comment is not None else None
    requested = (new_title, new_description, stage_id, priority, related, posted)
    no_changes = all(value is None for value in requested) and not (
        added or removed or linked or options
    )
    if no_changes and expected_last_position is None:
        return get_ticket(factory, caller, ticket_key)
    # Read before the transaction, and only for a write that gives a gate sign-off or comments,
    # since either may answer an open ask as the creator. `approved` never needs the answer.
    creator = creator_controls(
        factory,
        caller,
        needed=comment is not None or any(label["key"] in GATE_LABELS for label in added),
    )
    reads = _reads(factory, caller, added, removed, creator=creator)
    current, current_reads = caller, reads
    approving = any(label["key"] in SIGN_OFFS for label in added)

    def check_project(session: Session, project: Project) -> None:
        nonlocal current, current_reads
        current, current_reads = _approval_context(
            factory, caller, project, session, added, removed, creator=creator
        )

    explicit = NEEDS_HUMAN_LABEL in removed | {label["key"] for label in added}
    ask_field = next(
        (
            f"label:{index}"
            for index, label in enumerate(added)
            if label["key"] == NEEDS_HUMAN_LABEL
        ),
        None,
    )

    def edit(project: Project | None, ticket: Ticket, latest: TicketEvent | None) -> TicketChange:
        _check_position(ticket, expected_last_position)
        if no_changes:
            return TicketChange()
        stages = _stages(project) if project is not None else None
        previous = stages.get(ticket.stage_id) if stages is not None else None
        target = _stage(stages, stage_id) if stages is not None and stage_id is not None else None
        if final:
            _require_complete(target or previous)
        moved_to = target if target is not None and target.id != ticket.stage_id else None
        settled = _settle(
            current,
            current_reads,
            before=ticket.labels,
            after=labels_after(ticket.labels, added, sorted(removed)),
            requested_by=ticket.requested_by,
            stage_id=moved_to.id if moved_to else ticket.stage_id,
            previous_stage_id=ticket.stage_id if moved_to else None,
            latest_ask=latest,
            comment=posted["text"] if posted is not None else None,
            explicit=explicit,
            choice_question=bool(options),
            original_comment=comment,
            original_labels=labels_after(ticket.labels, validated_labels, sorted(removed)),
        )
        if options:
            # _settle recognizes a refreshed question from the unsanitized labels, so its
            # result decides; the choices must come with the comment that asks them.
            if settled.raised is None or settled.raised.reason != QUESTION:
                raise _invalid(
                    "ask_options requires a new question ask: add or change needs-human"
                )
            if posted is None:
                raise _invalid("ask_options requires a comment with the question")
            settled = replace(settled, raised=replace(settled.raised, options=options))
        comment_payload = _marked(posted, settled, audience, caller)
        labels = settled.labels if settled.labels != ticket.labels else None
        # A refreshed ask can be the only write when sanitized labels are unchanged.
        ask_redacted = [
            entry
            for entry in found
            if (labels is None and entry["field"] == ask_field)
            or entry["field"].startswith("ask_options:")
        ]
        changes: dict[str, Any] = {
            name: value
            for name, value, previous_value in (
                ("title", new_title, ticket.title),
                ("description", new_description, ticket.description),
                ("labels", labels, ticket.labels),
                ("related_ids", related, ticket.related_ids),
            )
            if value is not None and value != previous_value
        }
        if priority is not None and priority != ticket.priority:
            changes["priority"] = {"before": ticket.priority, "after": priority}
        payload: dict[str, Any] = {"changes": changes}
        if settled.cleared_by is not None:
            payload["cleared_by"] = settled.cleared_by
        if redacted := _redacted_writes(found, changes):
            payload["redacted"] = redacted
        if moved_to is not None:
            changes["stage_id"] = moved_to.id
            payload["stage"] = moved_to.snapshot()
            if previous is not None:
                payload["previous_stage"] = previous.snapshot()
        summary = _summary(comment_payload, comment)
        if summary is None and changes:
            summary = f"Moved to {moved_to.name}" if moved_to is not None else "Updated the ticket"
        if summary is None and linked:
            summary = "Linked a pull request" if len(linked) == 1 else "Linked pull requests"
        return TicketChange(
            title=new_title,
            description=new_description,
            priority=priority,
            stage_id=changes.get("stage_id"),
            labels=labels,
            related_ids=related,
            latest_update=summary,
            payload=payload,
            comment=comment_payload,
            comment_with_move=final and moved_to is not None,
            settles_handoffs_for=_settles_handoffs(current, comment_payload, answering),
            events=(*_ask_events(settled, redacted=ask_redacted), *linked),
        )

    with _store_errors():
        written = factory.tickets.edit_ticket(
            caller.project.id,
            ticket_key,
            actor=caller.actor,
            edit=edit,
            lock_project=stage_id is not None or final or approving,
            check_project=check_project if approving else None,
            latest_kind=ASK_EVENT if explicit else _answerable(caller, posted, audience),
        )
    if written is None:
        raise _ticket_not_found()
    ticket, events = written
    if no_changes:
        return _with_ask(factory, caller, ticket)
    asked = next((event for event in events if event.kind == ASK_EVENT), None)
    factory.ticket_events_written(ticket, events)
    if any(event.kind == "updated" for event in events):
        changes = {
            {"stage_id": "stage", "related_ids": "related"}.get(field, field)
            for event in events
            if event.kind == "updated"
            for field in event.payload.get("changes", {})
        }
        factory.queue_usage(
            "ticket.updated",
            project_id=caller.project.id,
            user_id=None if caller.source_session_id else caller.user_id,
            session_id=caller.source_session_id,
            author=caller.author_kind,
            subject_id=ticket.id,
            props={"changes": sorted(changes), "outcome": _outcome_change(events)},
        )
    commented = next((event for event in events if event.kind == "comment"), None)
    if commented is not None:
        factory.queue_usage(
            "ticket.commented",
            project_id=caller.project.id,
            user_id=None if caller.source_session_id else caller.user_id,
            session_id=caller.source_session_id,
            author=caller.author_kind,
            subject_id=ticket.id,
            props={"audience": commented.payload["audience"]},
        )
    if asked is not None:
        factory.queue_usage(
            "ticket.asked",
            project_id=caller.project.id,
            user_id=None if caller.source_session_id else caller.user_id,
            session_id=caller.source_session_id,
            author=caller.author_kind,
            subject_id=ticket.id,
            props={"reason": asked.payload["reason"]},
        )
    previous_stage_id = next(
        (
            event.payload["previous_stage"]["id"]
            for event in events
            if event.kind == "updated" and "previous_stage" in event.payload
        ),
        None,
    )
    return _with_ask(factory, current, ticket, asked, previous_stage_id=previous_stage_id)


def comment_on_ticket(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    text: str,
    audience: str | None = None,
    final: bool = False,
    outputs: Sequence[Mapping[str, Any]] = (),
    expected_last_position: int | None = None,
) -> dict[str, Any]:
    """Comment on a ticket (Editor), adding any *outputs* it reports; *final* posts its
    final update for the human.

    :returns: The ticket and the comment.
    """
    require_level(caller, LEVEL_EDIT)
    linked = _outputs(caller, outputs)
    answering = _answers_person(factory, caller, ticket_id)
    default = _agent_default(factory, caller, audience, final=final, answering=answering)
    text = _text(text, "comment", COMMENT_MAX_CHARS)
    posted = _comment(caller, text, audience or default, final)
    # A comment may answer an open ask; read before the edit's transaction.
    creator = creator_controls(factory, caller, needed=True)

    def edit(project: Project | None, ticket: Ticket, latest: TicketEvent | None) -> TicketChange:
        _check_position(ticket, expected_last_position)
        if final:
            _require_complete(_stages(project).get(ticket.stage_id))
        settled = _settle(
            caller,
            _Reads(creator=creator),
            before=ticket.labels,
            after=[dict(label) for label in ticket.labels],
            requested_by=ticket.requested_by,
            stage_id=ticket.stage_id,
            latest_ask=latest,
            comment=posted["text"],
            explicit=False,
        )
        comment_payload = _marked(posted, settled, audience, caller)
        settles = _settles_handoffs(caller, comment_payload, answering)
        if settled.cleared_by is None:
            return TicketChange(
                latest_update=_summary(comment_payload, text),
                comment=comment_payload,
                settles_handoffs_for=settles,
                events=linked,
            )
        return TicketChange(
            labels=settled.labels,
            payload={"changes": {"labels": settled.labels}, "cleared_by": settled.cleared_by},
            latest_update=_summary(comment_payload, text),
            comment=comment_payload,
            settles_handoffs_for=settles,
            events=linked,
        )

    hint = "; post the final update with the move into an end stage" if final else ""
    with _store_errors(hint):
        written = factory.tickets.edit_ticket(
            caller.project.id,
            ticket_id,
            actor=caller.actor,
            edit=edit,
            lock_project=final,
            latest_kind=_answerable(caller, posted, audience),
        )
    if written is None:
        raise _ticket_not_found()
    ticket, events = written
    [event] = [event for event in events if event.kind == "comment"]
    factory.ticket_events_written(ticket, events)
    factory.queue_usage(
        "ticket.commented",
        project_id=caller.project.id,
        user_id=None if caller.source_session_id else caller.user_id,
        session_id=caller.source_session_id,
        author=caller.author_kind,
        subject_id=ticket.id,
        props={"audience": event.payload["audience"]},
    )
    return {
        "ticket": _with_ask(factory, caller, ticket),
        "comment": _event_views(factory, caller, ticket, [event])[0],
    }


def _settles_handoffs(
    caller: FactoryCaller, comment: dict[str, Any] | None, answering: bool
) -> str | None:
    """The session whose earlier handoffs *comment* settles, in the same write as the
    comment: a worker's reply for the human to a person's comment handed to it."""
    if answering and comment is not None and comment.get("audience") == "human":
        return caller.source_session_id
    return None


def _answerable(
    caller: FactoryCaller, posted: dict[str, Any] | None, audience: str | None
) -> str | None:
    """The event kind a write reads under the lock: a person's may answer an open ask,
    and an agent's comment that names no audience may follow up on its own."""
    if caller.source_session_id is None or (posted is not None and audience is None):
        return ASK_EVENT
    return None


def link_session(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    session_id: str,
    *,
    involvement: str | None = None,
) -> dict[str, Any]:
    """Link a session to a ticket, or change what it did there."""
    require_level(caller, LEVEL_EDIT)
    factory.require_coordination(caller.source_session_id, "Linking sessions to tickets")
    if involvement is not None and len(involvement) > INVOLVEMENT_MAX_CHARS:
        raise _invalid(f"involvement can be at most {INVOLVEMENT_MAX_CHARS} characters")
    found: list[dict[str, Any]] = []
    if involvement is not None:
        involvement = _scanned(caller, "involvement", involvement, INVOLVEMENT_MAX_CHARS, found)
    with _store_errors():
        link = factory.tickets.link_session(
            caller.project.id, ticket_id, session_id, involvement=involvement
        )
    if link is None:
        raise _ticket_not_found()
    if found:
        logger.info(
            "Stored redacted ticket involvement in project %s, session %s: %s",
            caller.project.id,
            session_id,
            ", ".join(found[0]["rules"]),
        )
    return _session_view(link)


def unlink_session(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str, session_id: str
) -> bool:
    """Remove a session's link; returns whether there was one."""
    require_level(caller, LEVEL_EDIT)
    factory.require_coordination(caller.source_session_id, "Unlinking sessions from tickets")
    return factory.tickets.unlink_session(caller.project.id, ticket_id, session_id)


def reassign_owner(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    owner_id: str,
    expected_owner_id: str | None,
) -> dict[str, Any]:
    """A human Manager hands responsibility to an existing project member, atomically."""
    require_level(caller, LEVEL_MANAGE)
    if caller.source_session_id is not None:
        raise OmnigentError("Ticket ownership needs a person", code=ErrorCode.FORBIDDEN)
    if not factory.owner_handoffs_enabled():
        raise OmnigentError("Ticket ownership handoffs are unavailable", code=ErrorCode.NOT_FOUND)
    if not isinstance(owner_id, str) or not owner_id or len(owner_id) > 256:
        raise _invalid("Choose an existing project member")

    def check_project(session: Session, project: Project) -> None:
        if (factory.project_level(project, caller.user_id, session=session) or 0) < LEVEL_MANAGE:
            raise OmnigentError("Manager access is required", code=ErrorCode.FORBIDDEN)
        if factory.project_level(project, owner_id, session=session) is None:
            raise _invalid("That person no longer has access to this project")

    def edit(
        _project: Project | None, ticket: Ticket, _latest: TicketEvent | None
    ) -> TicketChange:
        if ticket.owner_id != expected_owner_id:
            raise OmnigentError(
                "Ticket owner changed; reload before reassigning", code=ErrorCode.CONFLICT
            )
        return TicketChange(
            owner_id=owner_id,
            payload={
                "changes": {"owner_id": owner_id},
                "owner": {"before": ticket.owner_id, "after": owner_id},
            },
        )

    with _store_errors():
        result = factory.tickets.edit_ticket(
            caller.project.id,
            ticket_id,
            actor=caller.actor,
            edit=edit,
            lock_project=True,
            check_project=check_project,
        )
    if result is None:
        raise _ticket_not_found()
    if result[1]:
        factory.ticket_events_written(result[0], result[1])
    return ticket_view(result[0], _roles_for(factory, caller.project, [result[0].labels]))


def owner_candidates(
    factory: FactoryRuntime, caller: FactoryCaller, *, after: str | None, limit: int
) -> dict[str, Any]:
    """Page existing project users, without offering a grant or an agent identity."""
    require_level(caller, LEVEL_MANAGE)
    if caller.source_session_id is not None:
        raise OmnigentError("Ticket ownership needs a person", code=ErrorCode.FORBIDDEN)
    if not factory.owner_handoffs_enabled():
        raise OmnigentError("Ticket ownership handoffs are unavailable", code=ErrorCode.NOT_FOUND)
    page = factory.project_grants(caller.project, after=after, limit=limit)
    people = [grant.user_id for grant in page.items if grant.level >= LEVEL_READ]
    if after is None and caller.project.user_id is not None:
        people = [caller.project.user_id] + [
            user for user in people if user != caller.project.user_id
        ]
    return {"data": [{"user_id": user} for user in people], "next_cursor": page.next_cursor}


# ── Reads ───────────────────────────────────────────────────────────────────


def _page(limit: int) -> int:
    if limit < 1:
        raise _invalid("limit must be positive")
    return min(limit, TICKET_PAGE_MAX)


def _found(factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str) -> Ticket:
    ticket = factory.tickets.get_ticket(caller.project.id, ticket_id)
    if ticket is None:
        raise _ticket_not_found()
    return ticket


def completed_at(factory: FactoryRuntime, ticket: Ticket, stages: Stages) -> int | None:
    """When *ticket* entered the end stages it's in now, or ``None`` outside them.

    That's the first move of its latest run of moves into end stages, so moving between
    end stages keeps the date and reopening starts a new one. A move counts by its
    stage as the project defines it now, or as the move recorded it for a stage since
    removed, so a stage made an end stage later dates its tickets from when they moved
    there, not from the edit. The moves are read newest first, a page at a time, back to the move
    before that run. A ticket created in an end stage and never moved into one has no
    date. A stage edit moves a ticket at its activity limit without an entry, so such
    a ticket may show no date, or the date it last entered the end stages on record.
    """
    return _completion(factory, ticket, stages)


@dataclass
class _EventBudget:
    """Activity reads a listing may still make, counting each read and its entries."""

    left: int


def _ends_tickets(stages: Stages, moved_to: Mapping[str, Any]) -> bool:
    stage = stages.get(str(moved_to.get("id")))
    return stage.is_complete if stage is not None else moved_to.get("is_complete") is True


def _completion(
    factory: FactoryRuntime,
    ticket: Ticket,
    stages: Stages,
    *,
    since: int | None = None,
    budget: _EventBudget | None = None,
) -> int | None:
    """:func:`completed_at`, or with *since*, ``None`` as soon as the date is known to be
    earlier than it. The entries it reads count against *budget*."""
    stage = stages.get(ticket.stage_id)
    if stage is None or not stage.is_complete:
        return None
    first: int | None = None
    before, page = ticket.next_event_position, COMPLETION_FIRST_PAGE
    while True:
        events = factory.tickets.recent_events(
            ticket.project_id, ticket.id, "updated", before=before, limit=page
        )
        if budget is not None:
            budget.left -= 1 + len(events)
        for event in events:
            older = since is not None and event.created_at < since
            moved_to = event.payload.get("stage")
            if not isinstance(moved_to, Mapping):
                # Its move into its stage is older still, so it finished before *since*.
                if older and first is None:
                    return None
                continue
            if first is None and moved_to.get("id") != ticket.stage_id:
                return None
            if not _ends_tickets(stages, moved_to):
                return first
            if older:
                return None
            first = event.created_at
        if len(events) < page:
            return first
        before, page = events[-1].position, COMPLETION_PAGE


def _view_roles(
    project: Project,
    names: dict[str, str | EnvelopeDecodeError],
    label_lists: Sequence[Sequence[Mapping[str, Any]]],
) -> Roles:
    if not any(names_a_role(labels) for labels in label_lists):
        return Roles()
    decoded: dict[str, str] = {}
    for identity_id, name in names.items():
        if isinstance(name, EnvelopeDecodeError):
            record_unreadable_row(
                SqlProjectIdentity, (current_workspace_id(), project.id, identity_id)
            )
            raise name
        decoded[identity_id] = name
    return Roles(decoded, frozenset(retired_identities(factory_settings(project.config))))


def final_result(factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str) -> dict[str, Any]:
    """Read at most one activity page; never mistake incomplete history for absence.

    The watermark identifies result-relevant state, not a unique generation. Its
    settings fingerprint covers resolved stage ids and completion flags, the only
    current stage fields selection reads. Restoring identical settings restores
    the same result, so A to B to A safely reuses A's fingerprint. Clients compare
    it together with the ticket's stage id and activity position.
    """
    require_level(caller, LEVEL_READ)
    ticket = _found(factory, caller, ticket_id)
    stages = _stages(caller.project)
    response: dict[str, Any] = {
        "stage_id": ticket.stage_id,
        "last_position": ticket.next_event_position - 1,
        "stage_settings_fingerprint": stage_settings_fingerprint(stages),
        "state": "not_completed",
        "result": None,
    }
    stage = stages.get(ticket.stage_id)
    if stage is None or not stage.is_complete:
        return response
    # Stage removal can move a full ticket without recording an event. Its old
    # final and unchanged watermark cannot establish lifecycle continuity.
    if ticket.next_event_position >= TICKET_EVENT_CAP:
        return {**response, "state": "unavailable", "reason": "history_limit"}
    try:
        page = factory.tickets.list_events(
            caller.project.id,
            ticket.id,
            limit=FINAL_RESULT_EVENT_LIMIT,
            newest_first=True,
            before_position=ticket.next_event_position,
        )
    except EnvelopeDecodeError:
        return {**response, "state": "unavailable", "reason": "unreadable_history"}
    for event in page.items:
        payload = event.payload
        if event.kind == "comment" and payload.get("final") is True:
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                return {**response, "state": "unavailable", "reason": "unreadable_history"}
            return {
                **response,
                "state": "present",
                "result": {
                    "event_id": event.id,
                    "position": event.position,
                    "text": text,
                    "user_id": event.actor.user_id,
                    "session_id": event.actor.session_id,
                    "created_at": event.created_at,
                },
            }
        if event.kind == "updated" and "stage" in payload:
            moved_to = payload["stage"]
            previous = payload.get("previous_stage")
            if not isinstance(moved_to, Mapping) or (
                previous is not None and not isinstance(previous, Mapping)
            ):
                return {**response, "state": "unavailable", "reason": "unreadable_history"}
            # Current definitions may reclassify a historical active stage as an
            # end stage; only its recorded flag can prove that interval's boundary.
            if not isinstance(moved_to.get("is_complete"), bool) or (
                isinstance(previous, Mapping) and not isinstance(previous.get("is_complete"), bool)
            ):
                return {**response, "state": "unavailable", "reason": "unreadable_history"}
            if moved_to["is_complete"] is False or (
                isinstance(previous, Mapping) and previous["is_complete"] is False
            ):
                return {**response, "state": "absent"}
    if page.next_cursor is not None:
        return {**response, "state": "unavailable", "reason": "history_limit"}
    return {**response, "state": "absent"}


def get_ticket_url(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str
) -> dict[str, Any]:
    """Return authorized coordinates; only the connected client can supply a browser base."""
    require_level(caller, LEVEL_READ)
    ticket = _found(factory, caller, ticket_id)
    return {
        "ticket_url": None,
        "workspace_id": current_workspace_id(),
        "project_id": caller.project.id,
        "number": ticket.number,
    }


def get_ticket(factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str) -> dict[str, Any]:
    """A ticket, with its open ask and when it finished (see :func:`completed_at`)."""
    require_level(caller, LEVEL_READ)
    if get_envelope_cipher(domain=FACTORY_ENVELOPE_DOMAIN) is None:
        return _with_ask(factory, caller, _found(factory, caller, ticket_id))
    ticket, names, latest = factory.tickets.get_ticket_with_context(caller.project.id, ticket_id)
    if ticket is None:
        raise _ticket_not_found()
    if isinstance(latest, EnvelopeDecodeError):
        if needs_human(ticket.labels) is not None:
            raise latest
        latest = None
    ask = (
        open_ask(
            ticket.labels,
            latest,
            requested_by=ticket.requested_by,
            stage_id=ticket.stage_id,
            owner=caller.project.user_id,
            settings=factory_settings(caller.project.config),
        )
        if needs_human(ticket.labels) is not None
        else None
    )
    return {
        **ticket_view(ticket, _view_roles(caller.project, names, [ticket.labels])),
        "ask": ask.view(owner=caller.project.user_id) if ask is not None else None,
        "completed_at": completed_at(factory, ticket, _stages(caller.project)),
    }


_TICKET_NUMBER_REFERENCE = re.compile(r"T-([1-9][0-9]{0,14})", re.IGNORECASE)


def get_ticket_by_number(
    factory: FactoryRuntime, caller: FactoryCaller, reference: str
) -> dict[str, Any]:
    """Resolve a project-qualified short reference without exposing other projects."""
    require_level(caller, LEVEL_READ)
    matched = _TICKET_NUMBER_REFERENCE.fullmatch(reference)
    if matched is None:
        raise _ticket_not_found()
    number = int(matched.group(1))
    ticket = factory.tickets.get_ticket_by_number(caller.project.id, number)
    if ticket is None:
        raise _ticket_not_found()
    return {"id": ticket.id, "project_id": ticket.project_id, "number": ticket.number}


def _require_exact(factory: FactoryRuntime, field: str) -> None:
    """Refuse a filter field this database can't compare exactly, such as owner ids
    on MySQL until the owner column compares them exactly.

    :raises OmnigentError: ``INVALID_INPUT`` for a field tickets don't filter on, before
        ``CONFLICT`` for one this database can't compare exactly.
    """
    if field not in FILTER_FIELDS:
        raise _invalid(f"{field} is not a ticket filter")
    if field not in factory.tickets.filter_groups():
        raise OmnigentError(
            f"Filtering by {field} isn't available on this database yet, because it "
            "doesn't compare those values exactly",
            code=ErrorCode.CONFLICT,
        )


def _require_assignee(
    factory: FactoryRuntime,
    assignee: str | None,
    *,
    owner: OwnerSelection = None,
    kind: str | None = None,
) -> None:
    """Refuse an assignee filter that isn't a role id, or that combines with owner or kind.

    :raises OmnigentError: ``INVALID_INPUT`` for a malformed or combined filter, or
        ``CONFLICT`` where this server doesn't filter by assignee.
    """
    if assignee is None:
        return
    if owner is not None or kind is not None:
        raise _invalid("An assignee filter doesn't combine with an owner or kind filter")
    with _store_errors():
        ticket_filter(assignee=assignee)
    _require_exact(factory, "assignee")


def _filter_fingerprint(lane: TicketFilter, stage_id: str | None) -> str:
    """A short digest of one filtered listing, so its cursors resume only that listing."""
    listing = json.dumps(
        [lane.field, lane.values if lane.values is not None else lane.value, stage_id],
        separators=(",", ":"),
    )
    return hashlib.sha256(listing.encode()).hexdigest()[:16]


def _store_cursor(after: str | None, fingerprint: str | None) -> str | None:
    """The store cursor *after* carries, when it belongs to this listing's filter.

    :raises OmnigentError: ``INVALID_INPUT`` for a cursor from a different filter.
    """
    if after is None:
        return None
    filtered = after.startswith(_FILTER_CURSOR_PREFIX)
    if fingerprint is None and not filtered:
        return after
    if fingerprint is not None and filtered:
        mark, _, cursor = after.removeprefix(_FILTER_CURSOR_PREFIX).partition(".")
        if mark == fingerprint:
            return cursor
    raise _invalid("This cursor belongs to a different filter; start again from the first page")


def _number_mark(mark: str, number: int) -> str:
    """A number search's cursor fingerprint. Servers that predate number search refuse it."""
    return hashlib.sha256(f"{mark}:number:{number}".encode()).hexdigest()[:16]


def _pending_mark(mark: str) -> str:
    """The fingerprint of a number search that hasn't shown its named ticket yet."""
    return hashlib.sha256(f"{mark}:pending".encode()).hexdigest()[:16]


def _number_cursor(after: str | None, mark: str, legacy: str | None) -> tuple[str | None, bool]:
    """The store cursor a number search's *after* carries, and whether the named ticket
    was already shown. A cursor marked *legacy*, or an unmarked one when *legacy* is
    ``None``, comes from an older server that never showed it.

    :raises OmnigentError: ``INVALID_INPUT`` for a cursor from a different filter.
    """
    if after is None:
        return None, True
    if after.startswith(_FILTER_CURSOR_PREFIX):
        found, _, cursor = after.removeprefix(_FILTER_CURSOR_PREFIX).partition(".")
        if found in (mark, _pending_mark(mark), legacy):
            return cursor, found == mark
    elif legacy is None:
        return after, False
    raise _invalid("This cursor belongs to a different filter; start again from the first page")


def _number_next(
    cursor: str | None,
    mark: str,
    shown: bool,
    found: list[tuple[Ticket, dict[str, str]]],
    number: int,
) -> str | None:
    """The next cursor of a number search: marked pending until the named ticket shows."""
    if cursor is None:
        return None
    if not (shown or any(ticket.number == number for ticket, _ in found)):
        mark = _pending_mark(mark)
    return f"{_FILTER_CURSOR_PREFIX}{mark}.{cursor}"


@dataclass(frozen=True)
class _BoardFilter:
    needs: str | None = None
    terms: tuple[str, ...] = ()
    number: int | None = None

    @property
    def active(self) -> bool:
        return self.needs is not None or bool(self.terms)


def _board_filter(
    caller: FactoryCaller, needs: str | None, query: str | None = None
) -> _BoardFilter:
    if needs not in (None, "you", "input"):
        raise _invalid("needs must be you or input")
    if needs == "you" and caller.user_id is None:
        raise _invalid("This filter requires an authenticated caller identity")
    terms = tuple(search_terms(query)) if query is not None else ()
    if query is not None and not terms:
        raise _invalid("Search for at least one word")
    return _BoardFilter(needs, terms, _number_query(query) if query is not None else None)


def _board_mark(
    caller: FactoryCaller,
    selected: _BoardFilter,
    mode: str,
    stage_id: str | None,
    owner: OwnerSelection,
    kind: str | None = None,
    assignee: str | None = None,
) -> str:
    scope = [
        current_workspace_id(),
        caller.project.id,
        caller.user_id,
        mode,
        selected.needs,
        selected.terms,
        stage_id,
        owner,
    ]
    if kind is not None:
        scope.extend(["kind", kind])
    if assignee is not None:
        scope.extend(["assignee", assignee])
    return hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()[:16]


def _owner_contains(owner: OwnerSelection, value: str | None) -> bool:
    return (
        owner is None
        or owner == ()
        or (value or "") in ((owner,) if isinstance(owner, str) else owner)
    )


def _board_hit(
    ticket: Ticket,
    caller: FactoryCaller,
    selected: _BoardFilter,
    asks: dict[str, TicketEvent],
    settings: Mapping[str, Any],
    rules: WorkRules | InvalidWorkRules | None = None,
) -> dict[str, str] | None:
    if selected.needs is not None:
        ask = open_ask(
            ticket.labels,
            asks.get(ticket.id),
            requested_by=ticket.requested_by,
            stage_id=ticket.stage_id,
            owner=caller.project.user_id,
            settings=settings,
            rules=rules,
        )
        if ask is None:
            return None
        if selected.needs == "you" and (
            # An approved ask needs no creator answer.
            not answers(caller, ask, creator=False)
            if ask.reason == APPROVED_LABEL
            else caller.user_id not in ask.responders or caller.user_id == ask.asker
        ):
            return None
    return _query_match(ticket, list(selected.terms), selected.number) if selected.terms else {}


def _board_scan(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    selected: _BoardFilter,
    *,
    stage_id: str | None,
    owner: OwnerSelection,
    after: str | None,
    limit: int,
    budget: list[int],
    kind: str | None = None,
    assignee: str | None = None,
    skip_number: int | None = None,
) -> tuple[list[tuple[Ticket, dict[str, str]]], str | None]:
    """Filter bounded source pages, resuming at the last candidate actually examined.

    Charge prefetched rows and the store's lookahead against the shared budget,
    including rows after a match cap. Sparse pages can be empty with a cursor.
    """
    settings = factory_settings(caller.project.config) if selected.needs is not None else {}
    rules: WorkRules | InvalidWorkRules | None = None
    found: list[tuple[Ticket, dict[str, str]]] = []
    cursor, more = after, True
    while budget[0] > 1 and more:
        source_limit = min(TICKET_PAGE_MAX, budget[0] - 1)
        with _store_errors():
            page = factory.tickets.list_tickets(
                caller.project.id,
                stage_id=stage_id,
                owner=owner if kind is None and assignee is None else None,
                kind=kind,
                assignee=assignee,
                stage_ids=[stage.id for stage in _stages(caller.project).stages]
                if owner is not None or kind is not None or assignee is not None
                else (),
                after=cursor,
                limit=source_limit,
            )
            # Owner rows can leave between selecting their keys and loading them.
            # A continuation proves a full key window even when some rows disappeared.
            budget[0] -= source_limit + 1 if page.next_cursor is not None else len(page.items)
            asks = (
                factory.tickets.board_asks(caller.project.id, page.items)
                if selected.needs == "you"
                else {}
            )
        more = page.next_cursor is not None
        for index, ticket in enumerate(page.items):
            cursor = ticket_cursor(ticket)
            if kind is not None and not _owner_contains(owner, ticket.owner_id):
                continue
            if skip_number is not None and ticket.number == skip_number:
                continue
            if (
                rules is None
                and selected.needs is not None
                and ticket.id not in asks
                and needs_human(ticket.labels) is not None
            ):
                rules = project_work_rules(settings)
            hit = _board_hit(ticket, caller, selected, asks, settings, rules)
            if hit is not None:
                found.append((ticket, hit))
                if len(found) == limit:
                    return found, cursor if more or index + 1 < len(page.items) else None
        cursor = page.next_cursor
    return found, cursor if more else None


def _named_board_hit(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    selected: _BoardFilter,
    number: int,
    *,
    stage_id: str | None,
    owner: OwnerSelection,
) -> tuple[Ticket, dict[str, str]] | None:
    """The ticket a number search names, read directly, when it passes the board filter."""
    with _store_errors():
        ticket = factory.tickets.get_ticket_by_number(caller.project.id, number)
        if (
            ticket is None
            or (stage_id is not None and ticket.stage_id != stage_id)
            or not _owner_contains(owner, ticket.owner_id)
        ):
            return None
        asks = (
            factory.tickets.board_asks(caller.project.id, [ticket])
            if selected.needs == "you"
            else {}
        )
    settings = factory_settings(caller.project.config) if selected.needs is not None else {}
    hit = _board_hit(ticket, caller, selected, asks, settings)
    return (ticket, hit) if hit is not None else None


def _board_listing(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    selected: _BoardFilter,
    *,
    stage_id: str | None,
    owner: OwnerSelection,
    after: str | None,
    limit: int,
    mode: str,
    kind: str | None = None,
    assignee: str | None = None,
) -> dict[str, Any]:
    if kind is not None:
        with _store_errors():
            ticket_filter(kind=kind)
            ticket_filter(owner=owner)
        _require_exact(factory, "kind")
    if owner is not None:
        _require_exact(factory, "owner")
    mark = _board_mark(caller, selected, mode, stage_id, owner, kind, assignee)
    number = selected.number if mode == "search" and kind is None and assignee is None else None
    if number is None:
        store_after, shown = _store_cursor(after, mark), False
    else:
        legacy, mark = mark, _number_mark(mark, number)
        store_after, shown = _number_cursor(after, mark, legacy)
    named = (
        _named_board_hit(factory, caller, selected, number, stage_id=stage_id, owner=owner)
        if number is not None and after is None
        else None
    )
    budget = [SCAN_MAX]
    found, cursor = _named_first(
        named,
        lambda size: _board_scan(
            factory,
            caller,
            selected,
            stage_id=stage_id,
            owner=owner,
            after=store_after,
            limit=size,
            budget=budget,
            kind=kind,
            assignee=assignee,
            skip_number=number if shown else None,
        ),
        _page(limit),
    )
    roles = _roles_for(factory, caller.project, [ticket.labels for ticket, _ in found])
    next_cursor = (
        _number_next(cursor, mark, shown, found, number)
        if number is not None
        else f"{_FILTER_CURSOR_PREFIX}{mark}.{cursor}"
        if cursor
        else None
    )
    return {
        "data": [
            {**ticket_view(ticket, roles), **({"match": hit} if mode == "search" else {})}
            for ticket, hit in found
        ],
        "next_cursor": next_cursor,
    }


def _board_counts(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    selected: _BoardFilter,
    owners: Sequence[OwnerSelection],
    *,
    owner_filter: OwnerSelection = None,
    field: str = "owner",
) -> dict[tuple[OwnerSelection, str], dict[str, Any]]:
    """Count cells with one shared candidate budget; unknown is never zero or a guess."""
    budget = [SCAN_MAX]
    result: dict[tuple[OwnerSelection, str], dict[str, Any]] = {}
    for owner in owners:
        for stage in _stages(caller.project).stages:
            if field == "owner" and not _owner_contains(
                owner_filter, owner if isinstance(owner, str) else None
            ):
                n, exhausted = 0, True
            elif budget[0] > 1:
                found, cursor = _board_scan(
                    factory,
                    caller,
                    selected,
                    stage_id=stage.id,
                    owner=owner if field == "owner" else owner_filter,
                    kind=owner if field == "kind" and isinstance(owner, str) else None,
                    assignee=owner if field == "assignee" and isinstance(owner, str) else None,
                    after=None,
                    limit=FILTER_COUNT_MAX + 1,
                    budget=budget,
                )
                n, exhausted = len(found), cursor is None
            else:
                n, exhausted = 0, False
            capped = n > FILTER_COUNT_MAX
            result[owner, stage.id] = {
                "count": min(n, FILTER_COUNT_MAX) if exhausted or capped else None,
                "more": capped,
                "complete": exhausted and not capped,
            }
    return result


def list_tickets(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    stage_id: str | None = None,
    order: Literal["newest", "priority"] = "newest",
    owner: OwnerSelection = None,
    kind: str | None = None,
    assignee: str | None = None,
    after: str | None = None,
    limit: int = 50,
    completed_since: int | None = None,
    needs: str | None = None,
) -> dict[str, Any]:
    """One page of the project's tickets, newest first, optionally in one stage and
    either finished since *completed_since* or narrowed by owner or kind.

    With ``order="priority"``, a stage is required and other filters are refused.
    Levels 1 through 4 precede 0, newest first within each level. Its cursor cannot
    resume a newest-first listing, or vice versa.

    With *completed_since*, only tickets that finished at or after it (see
    :func:`completed_at`), each with its ``completed_at``, still newest filed first. A
    call reads at most :data:`SCAN_MAX` tickets and about
    :data:`COMPLETED_SINCE_EVENT_BUDGET` activity reads, so a page can hold few or none
    while ``next_cursor`` continues. A ticket with only comments since then still costs
    one indexed read of up to :data:`COMPLETION_FIRST_PAGE` entries, so a call may make
    one per ticket it reads.

    Otherwise *owner* (the canonical user id of whoever filed the ticket, matched exactly)
    narrows it, an empty value selecting tickets without an owner; it doesn't combine
    with *completed_since*. A filtered page's ``next_cursor`` resumes only the same owner
    and stage. *kind* selects an indexed kind ID, with an empty value selecting the
    No kind lane. Kind combines with owner and action filters through the same bounded scan.
    *assignee* selects a role by its API id, with an empty value selecting tickets assigned
    to no role; it combines with action filters but not with owner or kind.

    :raises OmnigentError: ``INVALID_INPUT`` for an indexed filter with *completed_since*, or
        ``CONFLICT`` where this database can't compare owner ids exactly.
    """
    require_level(caller, LEVEL_READ)
    if order not in ("newest", "priority"):
        raise _invalid("Choose newest or priority order")
    if order == "priority" and (
        stage_id is None
        or owner is not None
        or kind is not None
        or assignee is not None
        or needs is not None
        or completed_since is not None
    ):
        raise _invalid("priority order requires stage_id and cannot combine with other filters")
    selected = _board_filter(caller, needs)
    if completed_since is not None:
        if selected.active:
            raise _invalid("completed_since doesn't combine with board action filters")
        if owner is not None:
            raise _invalid("completed_since doesn't combine with an owner filter")
        if kind is not None:
            raise _invalid("completed_since doesn't combine with a kind filter")
        if assignee is not None:
            raise _invalid("completed_since doesn't combine with an assignee filter")
        return _finished_since(
            factory, caller, completed_since, stage_id=stage_id, after=after, limit=limit
        )
    _require_assignee(factory, assignee, owner=owner, kind=kind)
    if selected.active or (kind is not None and owner is not None):
        return _board_listing(
            factory,
            caller,
            selected,
            stage_id=stage_id,
            owner=owner,
            after=after,
            limit=limit,
            mode="list",
            kind=kind,
            assignee=assignee,
        )
    with _store_errors():
        lane = ticket_filter(owner=owner, kind=kind, assignee=assignee)
    fingerprint, stage_ids = None, []
    if lane is not None:
        _require_exact(factory, lane.field)
        fingerprint = _filter_fingerprint(lane, stage_id)
        if stage_id is None:
            stage_ids = [stage.id for stage in _stages(caller.project).stages]
    with _store_errors():
        query: dict[str, Any] = {
            "stage_id": stage_id,
            "order": order,
            "owner": owner,
            "kind": kind,
            "assignee": assignee,
            "stage_ids": stage_ids,
            "after": _store_cursor(after, fingerprint),
            "limit": _page(limit),
        }
        if get_envelope_cipher(domain=FACTORY_ENVELOPE_DOMAIN) is None:
            page = factory.tickets.list_tickets(caller.project.id, **query)
            roles = _roles_for(factory, caller.project, [ticket.labels for ticket in page.items])
        else:
            page, names = factory.tickets.list_tickets_with_roles(caller.project.id, **query)
            roles = _view_roles(caller.project, names, [ticket.labels for ticket in page.items])
    next_cursor = page.next_cursor
    if next_cursor is not None and fingerprint is not None:
        next_cursor = f"{_FILTER_CURSOR_PREFIX}{fingerprint}.{next_cursor}"
    return {
        "data": [ticket_view(ticket, roles) for ticket in page.items],
        "next_cursor": next_cursor,
    }


def list_events(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    after: str | None = None,
    since_position: int | None = None,
    before_position: int | None = None,
    limit: int = 50,
    newest_first: bool = False,
) -> dict[str, Any]:
    """One page of activity; the cursor continues in the requested direction."""
    require_level(caller, LEVEL_READ)
    ticket = _found(factory, caller, ticket_id)
    with _store_errors():
        page = factory.tickets.list_events(
            caller.project.id,
            ticket.id,
            after=after,
            since_position=since_position,
            before_position=before_position,
            limit=_page(limit),
            newest_first=newest_first,
        )
    return {
        "data": _event_views(factory, caller, ticket, page.items),
        "next_cursor": page.next_cursor,
    }


def pull_requests(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str, *, after: str | None = None
) -> dict[str, Any]:
    """One page of the ticket's linked pull requests, newest first.

    A page is one indexed read of up to :data:`EVENT_PAGE_MAX` outputs before *after*,
    keeping up to :data:`PULL_REQUESTS_MAX` distinct links. ``next_cursor`` continues
    before the last output the page read; a link can recur on a later page.
    """
    require_level(caller, LEVEL_READ)
    ticket = _found(factory, caller, ticket_id)
    before = _output_position(after)
    with _store_errors():
        outputs = factory.tickets.recent_events(
            caller.project.id, ticket.id, OUTPUT_EVENT, before=before, limit=EVENT_PAGE_MAX
        )
    # One link past the limit, from the same read, says whether a later page has any.
    found = linked_pull_requests(
        ((event.position, event.payload) for event in outputs), PULL_REQUESTS_MAX + 1
    )
    links = found[:PULL_REQUESTS_MAX]
    stopped: int | None = None
    if len(found) > PULL_REQUESTS_MAX:
        stopped = links[-1][1]
    elif len(outputs) == EVENT_PAGE_MAX:
        stopped = outputs[-1].position
    return {
        "data": [{"url": url} for url, _ in links],
        "next_cursor": str(stopped) if stopped is not None else None,
    }


def _output_position(cursor: str | None) -> int:
    """The event position a pull request page reads before; the newest without a cursor."""
    if cursor is None:
        return TICKET_EVENT_CAP
    if not (cursor.isascii() and cursor.isdigit()) or int(cursor) > TICKET_EVENT_CAP:
        raise _invalid("Bad pull request cursor")
    return int(cursor)


def list_sessions(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    after: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """One page of a ticket's linked sessions."""
    require_level(caller, LEVEL_READ)
    ticket = _found(factory, caller, ticket_id)
    with _store_errors():
        page = factory.tickets.ticket_sessions(
            caller.project.id, ticket.id, after=after, limit=_page(limit)
        )
    return {"data": [_session_view(link) for link in page.items], "next_cursor": page.next_cursor}


def related_tickets(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    after: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """One ID-ordered page of related tickets, skipping missing rows."""
    require_level(caller, LEVEL_READ)
    ticket = _found(factory, caller, ticket_id)
    if after is not None:
        after = parse_id(after)
        if after is None:
            raise _invalid("malformed cursor")
    limit = _page(limit)
    candidates = sorted(value for value in ticket.related_ids if after is None or value > after)
    page_ids = candidates[:limit]
    related = [
        found
        for related_id in page_ids
        if (found := factory.tickets.get_ticket(caller.project.id, related_id)) is not None
    ]
    roles = _roles_for(factory, caller.project, [item.labels for item in related])
    return {
        "data": [ticket_view(item, roles) for item in related],
        "next_cursor": page_ids[-1] if len(candidates) > limit else None,
    }


def ticket_summary(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    needs: str | None = None,
    owner: OwnerSelection = None,
    query: str | None = None,
) -> dict[str, Any]:
    """How many tickets each of the project's stages holds, counted up to
    :data:`SUMMARY_STAGE_COUNT_MAX` each, with each stage's ``is_complete`` and
    ``outcome``. ``delivered`` totals the done end stages and ``cancelled`` the cancelled
    ones, so a ticket counts by the stage it's in now: one moved from a done stage to a
    cancelled one is no longer delivered."""
    require_level(caller, LEVEL_READ)
    stages = _stages(caller.project).stages
    selected = _board_filter(caller, needs, query)
    if owner is not None:
        _require_exact(factory, "owner")
    filtered = (
        _board_counts(factory, caller, selected, [owner])
        if selected.active or owner is not None
        else None
    )
    counts: dict[str, int] = (
        {}
        if filtered is not None
        else factory.tickets.stage_counts(
            caller.project.id, [stage.id for stage in stages], cap=SUMMARY_STAGE_COUNT_MAX
        )
    )
    rows: list[dict[str, Any]] = [
        {
            "id": stage.id,
            "name": stage.name,
            "is_complete": stage.is_complete,
            "outcome": stage.outcome,
            **(
                filtered[owner, stage.id]
                if filtered is not None
                else {
                    "count": min(counts[stage.id], SUMMARY_STAGE_COUNT_MAX),
                    "more": counts[stage.id] > SUMMARY_STAGE_COUNT_MAX,
                }
            ),
        }
        for stage in stages
    ]

    def total(outcome: str) -> dict[str, Any]:
        ended = [row for row in rows if row["outcome"] == outcome]
        return {
            "count": None
            if any(row["count"] is None for row in ended)
            else sum(row["count"] for row in ended),
            "more": any(row["more"] for row in ended),
            **(
                {"complete": all(row["complete"] for row in ended)} if filtered is not None else {}
            ),
        }

    return {"stages": rows, "delivered": total(DONE), "cancelled": total(CANCELLED)}


def _lane_cursor(field: str, value: str) -> str:
    encoded = base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")
    return f"{_LANE_CURSOR_PREFIX}{field}.{encoded}"


def _lane_after(field: str, cursor: str | None) -> str | None:
    """The last lane value a lanes cursor carries, when it belongs to *field*.

    :raises OmnigentError: ``INVALID_INPUT`` for a malformed cursor or another group's.
    """
    if cursor is None:
        return None
    if not cursor.startswith(_LANE_CURSOR_PREFIX):
        raise _invalid("malformed cursor")
    group, _, encoded = cursor.removeprefix(_LANE_CURSOR_PREFIX).partition(".")
    if group != field:
        raise _invalid("This cursor belongs to a different group; start again from the first page")
    try:
        value = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
    except ValueError as exc:
        raise _invalid("malformed cursor") from exc
    # Decoding skips stray characters, so only a cursor this listing issued is accepted.
    if _lane_cursor(field, value) != cursor:
        raise _invalid("malformed cursor")
    return value


def ticket_lanes(
    factory: FactoryRuntime, caller: FactoryCaller, field: str, *, after: str | None = None
) -> dict[str, Any]:
    """One page of the values the project's tickets hold for filter *field*: the board's
    lanes when it groups by owner, kind or assignee.

    Lists at most :data:`~omnigent.factory.ticket_store.FILTER_LANES_MAX` values in index
    order; past them ``next_cursor`` resumes the listing. The last page ends with the lane
    of tickets without a value: its ``value`` is empty, it is marked ``no_value``, and
    clients give it their own label, such as "No owner".

    :raises OmnigentError: ``CONFLICT`` for a field this database can't compare exactly.
    """
    require_level(caller, LEVEL_READ)
    _require_exact(factory, field)
    last = _lane_after(field, after)
    with _store_errors():
        found = factory.tickets.filter_lanes(caller.project.id, field, after=last)
    lanes: list[dict[str, Any]] = [{"value": value} for value in found.values]
    if field == "kind":
        rules = project_work_rules(factory_settings(caller.project.config))
        names = {kind.id: kind.name for kind in rules.kinds}
        lanes = [{**lane, "label": names.get(lane["value"], lane["value"])} for lane in lanes]
    elif field == "assignee" and lanes:
        # Lanes show the role's current name and take its API id, as assignee labels do.
        roles = project_roles(factory.identities, caller.project).names
        lanes = [
            {
                "value": api_identity_id(lane["value"]),
                "label": roles.get(lane["value"], REMOVED_ROLE),
            }
            for lane in lanes
        ]
    if found.has_none:
        lanes.append({"value": FILTER_NULL, "no_value": True})
    next_cursor = _lane_cursor(field, found.values[-1]) if found.has_more else None
    return {"group": field, "lanes": lanes, "has_more": found.has_more, "next_cursor": next_cursor}


def ticket_counts(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    field: str,
    values: Sequence[str],
    *,
    needs: str | None = None,
    owner: OwnerSelection = None,
    query: str | None = None,
) -> dict[str, Any]:
    """How many tickets each of *values* (lanes of filter *field*) holds in each of the
    project's stages, counted up to :data:`FILTER_COUNT_MAX` per cell; ``more`` marks a
    cell past it.

    :raises OmnigentError: ``CONFLICT`` for a field this database can't compare exactly.
    """
    require_level(caller, LEVEL_READ)
    _require_exact(factory, field)
    lanes = list(dict.fromkeys(values))
    if not 1 <= len(lanes) <= FILTER_COUNT_LANES_MAX:
        raise _invalid(f"Count between 1 and {FILTER_COUNT_LANES_MAX} lanes at once")
    if field == "kind":
        with _store_errors():
            for value in lanes:
                ticket_filter(kind=value)
            ticket_filter(owner=owner)
    elif field == "assignee":
        for value in lanes:
            _require_assignee(factory, value, owner=owner)
    stages = _stages(caller.project).stages
    selected = _board_filter(caller, needs, query)
    if selected.active or owner is not None:
        if owner is not None:
            _require_exact(factory, "owner")
        counted = _board_counts(factory, caller, selected, lanes, owner_filter=owner, field=field)
        return {
            "group": field,
            "lanes": [
                {
                    "value": value,
                    "stages": [{"id": stage.id, **counted[value, stage.id]} for stage in stages],
                }
                for value in lanes
            ],
        }
    with _store_errors():
        counts = factory.tickets.filter_counts(
            caller.project.id,
            field,
            lanes,
            [stage.id for stage in stages],
            cap=FILTER_COUNT_MAX,
        )
    return {
        "group": field,
        "lanes": [
            {
                "value": value,
                "stages": [
                    {
                        "id": stage.id,
                        "count": min(counts[value, stage.id], FILTER_COUNT_MAX),
                        "more": counts[value, stage.id] > FILTER_COUNT_MAX,
                    }
                    for stage in stages
                ],
            }
            for value in lanes
        ],
    }


def search_terms(query: str) -> list[str]:
    """The distinct case-folded words of *query*, at most :data:`SEARCH_TERMS_MAX`."""
    return list(dict.fromkeys(word.casefold() for word in query.split()))[:SEARCH_TERMS_MAX]


def search_snippet(text: str, term: str | re.Pattern[str]) -> str:
    """A one-line excerpt of *text* around the first *term*, clipped with ellipses."""
    flat = " ".join(text.split())
    if isinstance(term, str):
        at = flat.casefold().find(term)
    else:
        found = term.search(flat)
        at = found.start() if found else -1
    if at < 0 or len(flat) <= SEARCH_SNIPPET_CHARS:
        return flat[:SEARCH_SNIPPET_CHARS]
    end = min(len(flat), max(0, at - SEARCH_SNIPPET_CHARS // 3) + SEARCH_SNIPPET_CHARS)
    start = max(0, end - SEARCH_SNIPPET_CHARS)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def _match(ticket: Ticket, terms: list[str]) -> dict[str, str] | None:
    """Where the first term hits the title or description, when every term does."""
    title, description = ticket.title.casefold(), ticket.description.casefold()
    if not all(term in title or term in description for term in terms):
        return None
    if terms[0] in title:
        return {"field": "title", "snippet": ""}
    return {"field": "description", "snippet": search_snippet(ticket.description, terms[0])}


# "T-12", "T12" and "#12", in any case. A bare number such as "12" stays a word search.
_NUMBER_QUERY = re.compile(r"\s*(?:t-?|#)([1-9][0-9]{0,14})\s*", re.IGNORECASE)


def _number_query(query: str) -> int | None:
    """The ticket number *query* names on its own, or ``None`` for an ordinary search."""
    matched = _NUMBER_QUERY.fullmatch(query)
    return int(matched.group(1)) if matched else None


@functools.lru_cache(maxsize=64)
def _number_pattern(number: int) -> re.Pattern[str]:
    """Mentions of ticket *number* in any accepted form, but not of a longer number."""
    return re.compile(rf"(?<![0-9a-z])(?:t-?|#){number}(?![0-9])", re.IGNORECASE)


def _query_match(ticket: Ticket, terms: list[str], number: int | None) -> dict[str, str] | None:
    """Where a search hits *ticket*: by its own number, by a mention of that number,
    or, for an ordinary query, by every word in its title or description."""
    if number is None:
        return _match(ticket, terms)
    if ticket.number == number:
        return {"field": "number", "snippet": ""}
    pattern = _number_pattern(number)
    if pattern.search(ticket.title):
        return {"field": "title", "snippet": ""}
    if pattern.search(ticket.description) is None:
        return None
    return {"field": "description", "snippet": search_snippet(ticket.description, pattern)}


# Larger than any stored id, so a cursor at a ticket's second resumes before that ticket.
_TOP_ID = "f" * 32


def _named_first(
    named: tuple[Ticket, dict[str, str]] | None,
    scan: Callable[[int], tuple[list[tuple[Ticket, dict[str, str]]], str | None]],
    limit: int,
) -> tuple[list[tuple[Ticket, dict[str, str]]], str | None]:
    """*named* in the first of *limit* slots, then what *scan* finds. A one-ticket page
    holds only *named*, and its cursor resumes just before the first mention."""
    if named is None:
        return scan(limit)
    found, cursor = scan(max(1, limit - 1))
    if limit > 1:
        return [named, *found], cursor
    if not found:
        return [named], cursor
    return [named], f"{found[0][0].created_at}:{_TOP_ID}"


class _ScanStop(Exception):
    """Raised by a scan's *hit* to end the call before the ticket it was given."""


def _scan(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    hit: Callable[[Ticket], _Hit | None],
    *,
    stage_id: str | None,
    after: str | None,
    limit: int,
) -> tuple[list[tuple[Ticket, _Hit]], str | None]:
    """Up to *limit* of the project's tickets, newest first, that *hit* finds something
    in, reading at most :data:`SCAN_MAX` of them; the cursor resumes after the last one
    read, or is ``None`` when none are left. *hit* may raise :class:`_ScanStop` to end
    the call before a ticket, which the cursor then resumes at."""
    found: list[tuple[Ticket, _Hit]] = []
    cursor, scanned, more = after, 0, True
    while more and scanned < SCAN_MAX and len(found) < limit:
        with _store_errors():
            page = factory.tickets.list_tickets(
                caller.project.id,
                stage_id=stage_id,
                after=cursor,
                limit=min(TICKET_PAGE_MAX, SCAN_MAX - scanned),
            )
        more = page.next_cursor is not None
        for index, ticket in enumerate(page.items):
            try:
                found_in = hit(ticket)
            except _ScanStop:
                return found, cursor
            scanned += 1
            cursor = ticket_cursor(ticket)
            if found_in is not None:
                found.append((ticket, found_in))
                if len(found) == limit:
                    more = more or index < len(page.items) - 1
                    break
    return found, cursor if more else None


def _finished_since(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    since: int,
    *,
    stage_id: str | None,
    after: str | None,
    limit: int,
) -> dict[str, Any]:
    stages = _stages(caller.project)
    end_ids = {stage.id for stage in stages.end_stages}
    budget = _EventBudget(COMPLETED_SINCE_EVENT_BUDGET)

    def finished(ticket: Ticket) -> int | None:
        # A ticket that finished since then has changed since then, so the rest are skipped.
        if ticket.stage_id not in end_ids or ticket.updated_at < since:
            return None
        # A ticket that has begun always ends, so each call gets past at least one.
        if budget.left <= 0:
            raise _ScanStop
        return _completion(factory, ticket, stages, since=since, budget=budget)

    found, cursor = _scan(
        factory, caller, finished, stage_id=stage_id, after=after, limit=_page(limit)
    )
    roles = _roles_for(factory, caller.project, [ticket.labels for ticket, _ in found])
    return {
        "data": [
            {**ticket_view(ticket, roles), "completed_at": finished_at}
            for ticket, finished_at in found
        ],
        "next_cursor": cursor,
    }


def _number_search(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    number: int,
    *,
    stage_id: str | None,
    after: str | None,
    limit: int,
) -> tuple[list[tuple[Ticket, dict[str, str]]], str | None]:
    """The ticket numbered *number* first on the first page, read directly, then the
    newest tickets that mention that number. Its cursors carry a number-search mark."""
    mark = _number_mark(
        _board_mark(caller, _board_filter(caller, None, f"t-{number}"), "search", stage_id, None),
        number,
    )
    store_after, shown = _number_cursor(after, mark, None)
    named = None
    if after is None:
        with _store_errors():
            named = factory.tickets.get_ticket_by_number(caller.project.id, number)
        if named is not None and stage_id is not None and named.stage_id != stage_id:
            named = None
    found, cursor = _named_first(
        (named, {"field": "number", "snippet": ""}) if named is not None else None,
        lambda size: _scan(
            factory,
            caller,
            lambda ticket: (
                None if shown and ticket.number == number else _query_match(ticket, [], number)
            ),
            stage_id=stage_id,
            after=store_after,
            limit=size,
        ),
        limit,
    )
    return found, _number_next(cursor, mark, shown, found, number)


def search_tickets(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    query: str,
    *,
    stage_id: str | None = None,
    after: str | None = None,
    limit: int = SEARCH_PAGE_DEFAULT,
    needs: str | None = None,
    owner: OwnerSelection = None,
) -> dict[str, Any]:
    """Tickets whose title or description holds every word of *query*, newest first.

    A query that names a ticket number ("T-12", "T12" or "#12") puts that ticket
    first, then the tickets that mention that exact number. One call reads at most
    :data:`SCAN_MAX` tickets; ``next_cursor`` resumes from the last one it read, so a
    long board is searched page by page.
    """
    require_level(caller, LEVEL_READ)
    selected = _board_filter(caller, needs, query)
    if needs is not None or owner is not None:
        return _board_listing(
            factory,
            caller,
            selected,
            stage_id=stage_id,
            owner=owner,
            after=after,
            limit=limit,
            mode="search",
        )
    terms = search_terms(query)
    if not terms:
        raise _invalid("Search for at least one word")
    number = _number_query(query)
    if number is None:
        found, cursor = _scan(
            factory,
            caller,
            lambda ticket: _match(ticket, terms),
            stage_id=stage_id,
            after=after,
            limit=_page(limit),
        )
    else:
        found, cursor = _number_search(
            factory, caller, number, stage_id=stage_id, after=after, limit=_page(limit)
        )
    roles = _roles_for(factory, caller.project, [ticket.labels for ticket, _ in found])
    return {
        "data": [{**ticket_view(ticket, roles), "match": hit} for ticket, hit in found],
        "next_cursor": cursor,
    }
