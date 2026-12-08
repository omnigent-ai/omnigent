"""Needs you: the short list of things that need the caller's action, across both boards.

Fixed server rules, with no model call. Each source reader returns items for one kind:

- ``decision``: an open ask routed to the caller, on a feature board
  (``ProjectTicketStore.human_requests``) or a Factory project
  (:mod:`omnigent.factory.caller_asks`);
- ``approval``: an approval prompt in a session the caller owns;
- ``blocked``: a session that asked the caller a question and is waiting on the reply;
- ``reminder`` and ``unreachable``: the person's assistant mailbox, read from the
  database alone;
- ``flagged``: items Otto flagged for the caller, passed in by the caller.

Items vanish when their source is resolved, because every read is computed from the
source at call time. Order: decisions and approvals, then blocked, then the rest. Within
each group, watched projects come first (none are watched yet), then the longest wait.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import quote

from omnigent.entities import Project
from omnigent.factory.asks import QUESTION
from omnigent.factory.caller_asks import caller_asks
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.runtime.pending_elicitations import outstanding_for, pending_session_ids
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores import ConversationStore, ProjectStore
from omnigent.stores.assistant_mail_store import AssistantMailStore
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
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
#: Most pending sessions one read checks. A read past it reports itself incomplete.
PENDING_SESSIONS_MAX = 1000
#: Session ids per store lookup, so no single query takes an unbounded id list.
SESSION_LOOKUP_CHUNK = 200

BOARD_FACTORY = "factory"
BOARD_FEATURE = "board"

_Value = TypeVar("_Value")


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
class FlaggedRef:
    """One item Otto flagged for the caller, as stored.

    :param project_id: The project the flagged thing belongs to, or ``None`` for a session
        outside any project. The item is hidden once the caller can't read that project.
    """

    id: str
    kind: str
    ref_id: str
    project_id: str | None
    reason: str
    flagged_at: int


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
    :param factory_running_ids: The projects where Factory runs now, by the same
        predicate the server routes use. Every other project is on the feature board.
    :param assistant_mail: The assistant mailboxes, for the items they hold; ``None`` on
        a server without them.
    :param flags: The caller's flagged items, oldest first.
    """

    user_id: str | None
    projects: dict[str, Project]
    factory_running_ids: frozenset[str]
    factory: FactoryRuntime | None
    ticket_store: ProjectTicketStore
    conversation_store: ConversationStore
    assistant_mail: AssistantMailStore | None = None
    assistant_owner: str | None = None
    flags: Sequence[FlaggedRef] = ()

    @property
    def session_viewer(self) -> str:
        """The owner id session ownership is checked against."""
        return self.user_id if self.user_id is not None else RESERVED_USER_LOCAL


SourceReader = Callable[[NeedsYouInputs], SourceRead]


@dataclass(frozen=True)
class NeedsYouPage:
    """The sorted items, capped, and whether the list holds everything.

    :param has_more: Whether items past the cap were left out.
    :param is_complete: False when a source's bound may have hidden an item.
    :param dismissed: Items the person dismissed that still ask the same thing, so they can
        bring one back. Never counted, notified or shown to Otto.
    """

    items: list[NeedsYouItem]
    has_more: bool
    is_complete: bool
    dismissed: list[NeedsYouItem] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {
            "items": [item.view() for item in self.items],
            "has_more": self.has_more,
            "is_complete": self.is_complete,
            "dismissed": [item.view() for item in self.dismissed],
        }


def factory_configured(project: Project) -> bool:
    """Whether the project has Factory turned on in its settings."""
    return factory_settings(project.config).get("enabled") is True


def factory_running_ids(
    projects: Mapping[str, Project], factory: FactoryRuntime | None
) -> frozenset[str]:
    """The projects where Factory runs now, by the server's own predicate.

    Same test as the server's ``_factory_runs_for_project``: the deployment allows Factory,
    and the project is active. A project whose settings say on, but which is gated off,
    runs on the feature board.
    """
    if factory is None or not factory.may_be_enabled():
        return frozenset()
    return frozenset(
        project_id
        for project_id, project in projects.items()
        if factory_configured(project) and factory.project_active(project)
    )


def _project_ref(
    project: Project | None, factory_running_ids: frozenset[str]
) -> ProjectRef | None:
    if project is None:
        return None
    board = BOARD_FACTORY if project.id in factory_running_ids else BOARD_FEATURE
    return ProjectRef(project.id, project.name, board)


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

    Projects where Factory runs are left out: their tickets carry Factory's routing, which
    this read doesn't follow.
    """
    listed = inputs.ticket_store.human_requests(
        user_id=inputs.user_id,
        exclude_project_ids=sorted(inputs.factory_running_ids),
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
                project=_project_ref(project, inputs.factory_running_ids),
                refs=refs,
            )
        )
    return SourceRead(items, complete=listed["is_complete"] and not listed["has_more"])


def read_factory_decisions(inputs: NeedsYouInputs) -> SourceRead:
    """Open asks routed to the caller on Factory projects, from their newest tickets."""
    if inputs.factory is None or not inputs.factory.may_be_enabled():
        return SourceRead()
    running = [
        project
        for project_id, project in inputs.projects.items()
        if project_id in inputs.factory_running_ids
    ]
    scan = caller_asks(inputs.factory, inputs.user_id, running)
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
                project=_project_ref(found.project, inputs.factory_running_ids),
                refs=refs,
            )
        )
    return SourceRead(items, complete=scan.complete)


def has_question_form(params: Mapping[str, Any]) -> bool:
    """Whether a prompt asks a question, rather than asking to approve an action."""
    form = params.get("ask_user_question")
    return isinstance(form, dict) and isinstance(form.get("questions"), list)


def _is_otto_session(conversation: Any) -> bool:
    """Whether *conversation* is a person's Otto, whose prompts are answered on /otto."""
    return bool((conversation.labels or {}).get(ASSISTANT_LABEL_KEY))


def _otto_card_title(params: Mapping[str, Any], conversation: Any) -> str | None:
    """The card heading of an Otto prompt the person confirms on /otto, else ``None``.

    Only a prompt in Otto's own session, with a version 1 ``assistant_card``, qualifies.
    """
    if not _is_otto_session(conversation):
        return None
    card = params.get("assistant_card")
    if not isinstance(card, dict) or card.get("version") != 1:
        return None
    title = card.get("title")
    return title if isinstance(title, str) and title else None


#: The built-in policy that asks before an agent creates or changes an automation.
SCHEDULED_TASK_POLICY = "__ask_on_scheduled_task_change"
_NEW_AUTOMATION = re.compile(r"Agent wants to create scheduled task (['\"])(.+?)\1\.")


def _otto_prompt_href(elicitation_id: str) -> str:
    """/otto, scrolled to the prompt waiting in Otto's own chat."""
    return f"/otto#prompt-{quote(elicitation_id, safe='')}"


def _approval_title(params: Mapping[str, Any]) -> str:
    """What the person approves, in plain words: no policy's internal name, one line."""
    message = str(params.get("message") or params.get("content_preview") or "a tool call")
    names = [params.get("policy_name"), *(params.get("policy_names") or [])]
    if SCHEDULED_TASK_POLICY in names and "Agent wants to" in message:
        created = _NEW_AUTOMATION.search(message)
        if created:
            return f"Approve a new automation: {_clip(created.group(2), TITLE_MAX_CHARS - 27)}"
        if "Agent wants to set a reminder" in message:
            return "Approve a reminder"
        return "Approve a change to an automation"
    line = message.strip().splitlines()[0] if message.strip() else "a tool call"
    for name in names:
        if isinstance(name, str) and name and line.startswith(f"{name}: "):
            line = line[len(name) + 2 :]
            break
    return f"Approve: {_clip(line.replace('**', ''), TITLE_MAX_CHARS - 9)}"


def _params(event: Mapping[str, Any]) -> Mapping[str, Any]:
    params = event.get("params")
    return params if isinstance(params, dict) else {}


def _is_own_entry(session_id: str, event: Mapping[str, Any]) -> bool:
    """Whether *session_id* holds this prompt itself, rather than mirroring another's.

    A runner sets ``target_session_id``, so it is never trusted to name another
    session: an entry naming one is a mirror or a forgery and is skipped. The
    server mirrors a child's prompt only while the child's own entry exists, so the
    child is still listed once.
    """
    params = event.get("params")
    target = params.get("target_session_id") if isinstance(params, dict) else None
    return target is None or target == "" or target == session_id


def _chunks(ids: Sequence[str]) -> Iterator[list[str]]:
    for start in range(0, len(ids), SESSION_LOOKUP_CHUNK):
        yield list(ids[start : start + SESSION_LOOKUP_CHUNK])


def _looked_up(
    ids: Sequence[str], read: Callable[[list[str]], Mapping[str, _Value]]
) -> dict[str, _Value]:
    """*read* over *ids* one bounded chunk at a time, merged."""
    found: dict[str, _Value] = {}
    for chunk in _chunks(ids):
        found.update(read(chunk))
    return found


def read_session_prompts(inputs: NeedsYouInputs) -> SourceRead:
    """Approval prompts and questions the caller's own sessions are waiting on.

    Both come from the pending-elicitation index. A prompt with a question form blocks
    its session until the caller replies; any other prompt is an approval. A mirror of a
    child's prompt on an ancestor is listed once, against the child that holds it.
    """
    pending = sorted(pending_session_ids())
    complete = len(pending) <= PENDING_SESSIONS_MAX
    prompts = outstanding_for(pending[:PENDING_SESSIONS_MAX])
    if not prompts:
        return SourceRead(complete=complete)
    prompts = [prompt for prompt in prompts if _is_own_entry(prompt[0], prompt[2])]
    holders = sorted({session_id for session_id, _, _, _ in prompts})
    owners = _looked_up(
        holders,
        lambda ids: inputs.conversation_store.get_session_owners(ids, owner_only=True),
    )
    mine = [holder for holder in holders if owners.get(holder) == inputs.session_viewer]
    conversations = _looked_up(
        mine,
        lambda ids: inputs.conversation_store.get_conversations(
            ids, label_keys=(ASSISTANT_LABEL_KEY,)
        ),
    )
    earliest: dict[tuple[str, str], tuple[Mapping[str, Any], int]] = {}
    for session_id, elicitation_id, event, raised_at in prompts:
        holder = session_id
        conversation = conversations.get(holder)
        if conversation is None or conversation.archived:
            continue
        key = (holder, elicitation_id)
        if key not in earliest or raised_at < earliest[key][1]:
            earliest[key] = (event, raised_at)
    items: list[NeedsYouItem] = []
    for (holder, elicitation_id), (event, raised_at) in sorted(earliest.items()):
        conversation = conversations[holder]
        params = _params(event)
        project = inputs.projects.get(conversation.project_id or "")
        project_ref = _project_ref(project, inputs.factory_running_ids)
        session_label = _clip(conversation.title or "", SESSION_LABEL_MAX_CHARS)
        refs = {"session_id": holder, "elicitation_id": elicitation_id}
        if has_question_form(params):
            items.append(
                NeedsYouItem(
                    id=f"{BLOCKED}:{holder}:{elicitation_id}",
                    kind=BLOCKED,
                    title=f"Reply to {session_label or 'a session'}",
                    where=_where(project.name if project else None, session_label),
                    waiting_since=raised_at,
                    href=_otto_prompt_href(elicitation_id)
                    if _is_otto_session(conversation)
                    else f"/c/{quote(holder, safe='')}",
                    project=project_ref,
                    refs=refs,
                )
            )
            continue
        confirm_title = _otto_card_title(params, conversation)
        if confirm_title is not None:
            title = f"Confirm: {_clip(confirm_title, TITLE_MAX_CHARS - 9)}"
            href = _otto_prompt_href(elicitation_id)
        else:
            title = _approval_title(params)
            href = (
                _otto_prompt_href(elicitation_id)
                if _is_otto_session(conversation)
                else f"/approve/{quote(holder, safe='')}/{quote(elicitation_id, safe='')}"
            )
        items.append(
            NeedsYouItem(
                id=f"{APPROVAL}:{holder}:{elicitation_id}",
                kind=APPROVAL,
                title=title,
                where=_where(project.name if project else None, session_label),
                waiting_since=raised_at,
                href=href,
                project=project_ref,
                refs=refs,
            )
        )
    return SourceRead(items, complete=complete)


def read_reminders(inputs: NeedsYouInputs) -> SourceRead:
    """Reminders the caller set, from when they're due until they're marked done."""
    return _mailbox_items(inputs, REMINDER)


def read_flagged(inputs: NeedsYouInputs) -> SourceRead:
    """Items the assistant flagged for the caller, hidden once the caller loses their project."""
    items = []
    for flag in inputs.flags:
        project = inputs.projects.get(flag.project_id) if flag.project_id is not None else None
        if flag.project_id is not None and project is None:
            continue
        if flag.kind == "ticket":
            href = _ticket_href(flag.project_id or "", flag.ref_id)
            refs = {"ticket_id": flag.ref_id}
        elif flag.kind == "session":
            href = f"/c/{quote(flag.ref_id, safe='')}"
            refs = {"session_id": flag.ref_id}
        else:
            href = f"/projects/{quote(flag.ref_id, safe='')}"
            refs = {"project_id": flag.ref_id}
        items.append(
            NeedsYouItem(
                id=flag.id,
                kind=FLAGGED,
                title=_clip(flag.reason, TITLE_MAX_CHARS),
                where=_where(project.name if project else None),
                waiting_since=flag.flagged_at,
                href=href,
                project=_project_ref(project, inputs.factory_running_ids),
                refs=refs,
            )
        )
    return SourceRead(items)


def read_unreachable(inputs: NeedsYouInputs) -> SourceRead:
    """The assistant couldn't be reached, while its doorbell has given up."""
    return _mailbox_items(inputs, UNREACHABLE)


def _mailbox_items(inputs: NeedsYouInputs, kind: str) -> SourceRead:
    """The caller's assistant-mailbox items of *kind*, read from the database alone."""
    if inputs.assistant_mail is None:
        return SourceRead()
    from omnigent.server.assistant_mailbox import needs_you_items

    return SourceRead(
        [
            NeedsYouItem(
                id=item["id"],
                kind=item["kind"],
                title=_clip(item["title"], TITLE_MAX_CHARS),
                where=item["where"],
                waiting_since=item["waiting_since"],
                href=item["href"],
                project=None,
                refs=item["refs"],
            )
            for item in needs_you_items(
                inputs.assistant_mail, inputs.assistant_owner or inputs.session_viewer
            )
            if item["kind"] == kind
        ]
    )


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
    assistant_mail: AssistantMailStore | None = None,
    assistant_owner: str | None = None,
    flags: Sequence[FlaggedRef] = (),
) -> NeedsYouPage:
    """The caller's Needs you list. The one entry point; the route and any tool call it.

    Blocking: call it from a worker thread when on the event loop.

    :param assistant_mail: The assistant mailboxes, or ``None`` while the server runs none.
    :param assistant_owner: The caller's canonical owner id, which their mailbox is keyed
        by; ``None`` reads it as *user_id*.
    """
    projects = {project.id: project for project in project_store.list(user_id=user_id)}
    inputs = NeedsYouInputs(
        user_id=user_id,
        projects=projects,
        factory_running_ids=factory_running_ids(projects, factory),
        factory=factory,
        ticket_store=ticket_store,
        conversation_store=conversation_store,
        assistant_mail=assistant_mail,
        assistant_owner=assistant_owner,
        flags=flags,
    )
    return collect_needs_you(inputs, limit=limit)
