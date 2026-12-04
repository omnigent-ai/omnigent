"""Needs you: the short list of things that need the caller's action, across both boards.

Fixed server rules, with no model call. Each source reader returns items for one kind:

- ``decision``: an open ask routed to the caller, on a feature board
  (``ProjectTicketStore.human_requests``) or a Factory project
  (:mod:`omnigent.factory.caller_asks`);
- ``approval``: an approval prompt in a session the caller owns;
- ``blocked``: a session that asked the caller a question and is waiting on the reply;
- ``reminder``, ``flagged`` and ``unreachable``: not built yet. Their readers return nothing.

Items vanish when their source is resolved, because every read is computed from the
source at call time. Order: decisions and approvals, then blocked, then the rest. Within
each group, watched projects come first (none are watched yet), then the longest wait.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from omnigent.entities import Project
from omnigent.factory.asks import QUESTION
from omnigent.factory.caller_asks import caller_asks
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.runtime.pending_elicitations import outstanding_for, pending_session_ids
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores import ConversationStore, ProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore

DECISION = "decision"
APPROVAL = "approval"
BLOCKED = "blocked"
REMINDER = "reminder"
FLAGGED = "flagged"
UNREACHABLE = "unreachable"

#: The group each kind sorts in. Lower groups come first.
GROUP_OF_KIND: dict[str, int] = {
    DECISION: 0,
    APPROVAL: 0,
    BLOCKED: 1,
    REMINDER: 2,
    FLAGGED: 2,
    UNREACHABLE: 2,
}

NEEDS_YOU_LIMIT_DEFAULT = 50
NEEDS_YOU_LIMIT_MAX = 100
TITLE_MAX_CHARS = 160
WHERE_MAX_CHARS = 160
SESSION_LABEL_MAX_CHARS = 80

BOARD_FACTORY = "factory"
BOARD_FEATURE = "board"


@dataclass(frozen=True)
class ProjectRef:
    """The project an item belongs to, and which board kind it's on."""

    id: str
    name: str
    board: str


@dataclass(frozen=True)
class NeedsYouItem:
    """One thing that needs the caller's action.

    :param waiting_since: When the item started waiting, epoch seconds.
    :param href: An in-app path to act on the item.
    :param refs: The ids the item points at, with only the known keys present.
    :param watched: Whether the project is watched. Nothing sets it yet.
    """

    id: str
    kind: str
    title: str
    where: str | None
    waiting_since: int
    href: str
    project: ProjectRef | None
    refs: Mapping[str, str] = field(default_factory=dict)
    watched: bool = False

    def view(self) -> dict[str, Any]:
        project = self.project
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "where": self.where,
            "waiting_since": self.waiting_since,
            # Server-built items carry no reason; the assistant adds one later.
            "why": None,
            "href": self.href,
            "project": (
                {"id": project.id, "name": project.name, "board": project.board}
                if project is not None
                else None
            ),
            "refs": dict(self.refs),
        }


@dataclass(frozen=True)
class SourceRead:
    """One source's items, and whether it was read in full.

    :param complete: False when a bound in the source cut the read short.
    """

    items: list[NeedsYouItem] = field(default_factory=list)
    complete: bool = True


@dataclass(frozen=True)
class NeedsYouInputs:
    """What the source readers read from, for one caller.

    :param user_id: The caller, or ``None`` on a server without auth.
    :param projects: The projects the caller owns or was shared, by id.
    """

    user_id: str | None
    projects: dict[str, Project]
    factory: FactoryRuntime | None
    ticket_store: ProjectTicketStore
    conversation_store: ConversationStore

    @property
    def session_viewer(self) -> str:
        """The owner id session ownership is checked against."""
        return self.user_id if self.user_id is not None else RESERVED_USER_LOCAL


SourceReader = Callable[[NeedsYouInputs], SourceRead]


@dataclass(frozen=True)
class NeedsYouPage:
    """The sorted items, capped, and whether the list holds everything.

    :param has_more: Whether items past the cap were left out.
    :param is_complete: False when a source's bound may have hidden an item. Not part of
        the HTTP response.
    """

    items: list[NeedsYouItem]
    has_more: bool
    is_complete: bool

    def view(self) -> dict[str, Any]:
        return {"items": [item.view() for item in self.items], "has_more": self.has_more}


def factory_configured(project: Project) -> bool:
    """Whether the project has Factory turned on in its settings."""
    return factory_settings(project.config).get("enabled") is True


def board_of(project: Project) -> str:
    return BOARD_FACTORY if factory_configured(project) else BOARD_FEATURE


def _project_ref(project: Project | None) -> ProjectRef | None:
    if project is None:
        return None
    return ProjectRef(project.id, project.name, board_of(project))


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _where(*parts: str | None) -> str | None:
    shown = [part for part in parts if part]
    return _clip(" · ".join(shown), WHERE_MAX_CHARS) if shown else None


def _decision_title(is_question: bool, ticket_title: str) -> str:
    prefix = "Answer the question on" if is_question else "Review the sign-off on"
    return f"{prefix} {_clip(ticket_title, TITLE_MAX_CHARS - len(prefix) - 1)}"


def _decision_id(project_id: str, ticket_id: str, position: int | None, raised_at: int) -> str:
    """Stable while the ask stays open; a new ask on the ticket gets a new id."""
    return f"{DECISION}:{project_id}:{ticket_id}:{position if position is not None else raised_at}"


def _ticket_href(project_id: str, ticket_id: str) -> str:
    """The project's board with the ticket open, as the web app links it."""
    return f"/projects/{quote(project_id, safe='')}?ticket={quote(ticket_id, safe='')}"


def read_board_decisions(inputs: NeedsYouInputs) -> SourceRead:
    """Open asks routed to the caller on feature boards, as the Inbox lists them.

    Factory projects are left out: their tickets carry Factory's routing, which this
    read doesn't follow.
    """
    factory_ids = [pid for pid, project in inputs.projects.items() if factory_configured(project)]
    listed = inputs.ticket_store.human_requests(
        user_id=inputs.user_id, exclude_project_ids=factory_ids
    )
    items = []
    for request in listed["data"]:
        project = inputs.projects.get(request["project_id"])
        refs = {"ticket_id": request["ticket_id"]}
        if request["raised_by_session_id"]:
            refs["session_id"] = request["raised_by_session_id"]
        items.append(
            NeedsYouItem(
                id=_decision_id(
                    request["project_id"],
                    request["ticket_id"],
                    request["ask_position"],
                    request["raised_at"],
                ),
                kind=DECISION,
                title=_decision_title(request["ask_kind"] == "question", request["title"]),
                where=_where(project.name if project else None, request["title"]),
                waiting_since=request["raised_at"],
                href=_ticket_href(request["project_id"], request["ticket_id"]),
                project=_project_ref(project),
                refs=refs,
            )
        )
    return SourceRead(items, complete=listed["is_complete"] and not listed["has_more"])


def read_factory_decisions(inputs: NeedsYouInputs) -> SourceRead:
    """Open asks routed to the caller on Factory projects, from their newest tickets."""
    if inputs.factory is None or not inputs.factory.may_be_enabled():
        return SourceRead()
    configured = [project for project in inputs.projects.values() if factory_configured(project)]
    scan = caller_asks(inputs.factory, inputs.user_id, configured)
    items = []
    for found in scan.asks:
        ask = found.ask
        ticket = found.ticket
        refs = {"ticket_id": ticket.id}
        if ask.raised_by_session_id:
            refs["session_id"] = ask.raised_by_session_id
        items.append(
            NeedsYouItem(
                id=_decision_id(found.project.id, ticket.id, ask.position, ask.raised_at or 0),
                kind=DECISION,
                title=_decision_title(ask.reason == QUESTION, ticket.title),
                where=_where(found.project.name, ticket.title),
                waiting_since=ask.raised_at if ask.raised_at is not None else ticket.updated_at,
                href=_ticket_href(found.project.id, ticket.id),
                project=_project_ref(found.project),
                refs=refs,
            )
        )
    return SourceRead(items, complete=scan.complete)


def _has_question_form(params: Mapping[str, Any]) -> bool:
    """Whether a prompt asks a question, rather than asking to approve an action."""
    form = params.get("ask_user_question")
    return isinstance(form, dict) and isinstance(form.get("questions"), list)


def read_session_prompts(inputs: NeedsYouInputs) -> SourceRead:
    """Approval prompts and questions the caller's own sessions are waiting on.

    Both come from the pending-elicitation index. A prompt with a question form blocks
    the session until the caller replies; any other prompt is an approval.
    """
    session_ids = pending_session_ids()
    if not session_ids:
        return SourceRead()
    owners = inputs.conversation_store.get_session_owners(session_ids, owner_only=True)
    mine = sorted(sid for sid in session_ids if owners.get(sid) == inputs.session_viewer)
    if not mine:
        return SourceRead()
    conversations = inputs.conversation_store.get_conversations(mine, label_keys=())
    prompts = sorted(outstanding_for(mine), key=lambda prompt: (prompt[0], prompt[1]))
    items: list[NeedsYouItem] = []
    listed_prompts: set[str] = set()
    for session_id, elicitation_id, event, raised_at in prompts:
        # An ancestor's mirror of a child's prompt shares its id; list it once.
        if elicitation_id in listed_prompts:
            continue
        conversation = conversations.get(session_id)
        if conversation is None or conversation.archived:
            continue
        listed_prompts.add(elicitation_id)
        params = event.get("params") if isinstance(event.get("params"), dict) else {}
        project = inputs.projects.get(conversation.project_id or "")
        session_label = _clip(conversation.title or "", SESSION_LABEL_MAX_CHARS)
        if _has_question_form(params):
            items.append(
                NeedsYouItem(
                    id=f"{BLOCKED}:{session_id}:{elicitation_id}",
                    kind=BLOCKED,
                    title=f"Reply to {session_label or 'a session'}",
                    where=_where(project.name if project else None, session_label),
                    waiting_since=raised_at,
                    href=f"/c/{quote(session_id, safe='')}",
                    project=_project_ref(project),
                    refs={"session_id": session_id, "elicitation_id": elicitation_id},
                )
            )
            continue
        message = params.get("message") or params.get("content_preview") or "a tool call"
        items.append(
            NeedsYouItem(
                id=f"{APPROVAL}:{session_id}:{elicitation_id}",
                kind=APPROVAL,
                title=f"Approve: {_clip(str(message).replace('**', ''), TITLE_MAX_CHARS - 9)}",
                where=_where(project.name if project else None, session_label),
                waiting_since=raised_at,
                href=(f"/approve/{quote(session_id, safe='')}/{quote(elicitation_id, safe='')}"),
                project=_project_ref(project),
                refs={"session_id": session_id, "elicitation_id": elicitation_id},
            )
        )
    return SourceRead(items)


def read_reminders(inputs: NeedsYouInputs) -> SourceRead:
    """Reminders the caller set, once due. Not built yet."""
    del inputs
    return SourceRead()


def read_flagged(inputs: NeedsYouInputs) -> SourceRead:
    """Items the assistant flagged for the caller. Not built yet."""
    del inputs
    return SourceRead()


def read_unreachable(inputs: NeedsYouInputs) -> SourceRead:
    """The assistant couldn't be reached. Not built yet."""
    del inputs
    return SourceRead()


#: Every source, read on each call. A new source adds its reader here.
SOURCE_READERS: tuple[SourceReader, ...] = (
    read_board_decisions,
    read_factory_decisions,
    read_session_prompts,
    read_reminders,
    read_flagged,
    read_unreachable,
)


def _sort_key(item: NeedsYouItem) -> tuple[int, int, int, str]:
    return (GROUP_OF_KIND[item.kind], 0 if item.watched else 1, item.waiting_since, item.id)


def collect_needs_you(inputs: NeedsYouInputs, *, limit: int) -> NeedsYouPage:
    """Every source's items, in the order Needs you shows them, cut to *limit*."""
    reads = [reader(inputs) for reader in SOURCE_READERS]
    items = sorted((item for read in reads for item in read.items), key=_sort_key)
    return NeedsYouPage(
        items=items[:limit],
        has_more=len(items) > limit,
        is_complete=all(read.complete for read in reads),
    )


def read_needs_you(
    user_id: str | None,
    *,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    conversation_store: ConversationStore,
    factory: FactoryRuntime | None,
    limit: int = NEEDS_YOU_LIMIT_DEFAULT,
) -> NeedsYouPage:
    """The caller's Needs you list. The one entry point; the route and any tool call it.

    Blocking: call it from a worker thread when on the event loop.
    """
    projects = {project.id: project for project in project_store.list(user_id=user_id)}
    inputs = NeedsYouInputs(
        user_id=user_id,
        projects=projects,
        factory=factory,
        ticket_store=ticket_store,
        conversation_store=conversation_store,
    )
    return collect_needs_you(inputs, limit=limit)
