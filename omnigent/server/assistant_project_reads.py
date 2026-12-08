"""Otto's reads of the workspace: the overview, and one project's board, tickets, team, files and
mandate.

A person reads a project they own or that is shared with them, under the same rules their own
reads use. A project where Factory runs is read through Factory's services with the person's
Factory caller. Every other project is read through the feature board's stores. Each project
says whether the person may change it, as their own access gives them. Everything read back is
size-capped and fenced as untrusted data.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from omnigent.entities import Project
from omnigent.entities.mandate_sections import proposal_is_stale, proposal_target
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import files as factory_files
from omnigent.factory import identities as factory_identities
from omnigent.factory import tickets as factory_tickets
from omnigent.factory.access import FactoryCaller, project_access
from omnigent.factory.instructions import fenced_data
from omnigent.factory.runtime import FactoryRuntime
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.needs_you import BOARD_FACTORY, BOARD_FEATURE, factory_running_ids
from omnigent.server.routes.project_files import (
    FOLDER_KIND,
    LIBRARY_KEY,
    LINK_KIND,
    LINK_URL_KEY,
)
from omnigent.server.routes.project_ticket_attachments import PROJECT_METADATA_KEY
from omnigent.stores import ConversationStore, ProjectStore
from omnigent.stores.file_store import FileStore
from omnigent.stores.project_store import factory_opted_in, project_mandate
from omnigent.stores.project_store.access import can_write
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

OVERVIEW_PROJECTS_MAX = 50
#: Sessions read per project to count the running ones.
OVERVIEW_SESSION_SCAN = 200
OVERVIEW_RUNNING_LISTED = 5
RUNNING_STATUSES = frozenset({"running", "waiting"})
PROJECT_VIEWS = ("board", "tickets", "ticket", "team", "files", "mandate")
PAGE_DEFAULT = 10
PAGE_MAX = 25
#: Longest text kept from one field; a longer description is cut with an ellipsis.
FIELD_MAX_CHARS = 1_000
#: Largest fenced payload one read returns.
READ_MAX_CHARS = 40_000
#: Library rows read per project when listing its files.
FILES_SCAN = 200
DATA_LABEL = "WORKSPACE_DATA"
DATA_SOURCE = "Read from the person's workspace"


@dataclass(frozen=True)
class ReadProject:
    """A project the person can read, and the Factory caller when Factory runs on it.

    :param factory_caller: The person's Factory caller, or ``None`` on the feature board.
    """

    project: Project
    user_id: str | None
    factory_caller: FactoryCaller | None
    read_only: bool

    @property
    def board(self) -> str:
        return BOARD_FACTORY if self.factory_caller is not None else BOARD_FEATURE

    @property
    def owned(self) -> bool:
        """Whether the person owns the project, rather than having it shared with them."""
        return self.project.user_id == self.user_id

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.project.id,
            "name": self.project.name,
            "board": self.board,
            "access": "owner" if self.owned else "shared",
            "read_only": self.read_only,
        }


def reads_only(
    project: Project,
    user_id: str | None,
    factory_caller: FactoryCaller | None,
    project_store: ProjectStore,
) -> bool:
    """Whether the person may only read *project*, as a read-only share gives them."""
    if project.user_id == user_id:
        return False
    if factory_caller is not None:
        return factory_caller.level < LEVEL_EDIT
    return not can_write(project_store.role_of(project.id, user_id=user_id))


def _factory_caller(
    project: Project, factory: FactoryRuntime | None, user_id: str | None
) -> FactoryCaller | None:
    if factory is None or project.id not in factory_running_ids({project.id: project}, factory):
        return None
    return project_access(factory, project.id, user_id)


def resolve_project(
    reference: str,
    *,
    user_id: str | None,
    project_store: ProjectStore,
    factory: FactoryRuntime | None,
) -> ReadProject:
    """The project *reference* names, by ID first and then by name, if the person can read it.

    :raises OmnigentError: ``NOT_FOUND`` when no readable project matches, ``CONFLICT`` when
        several share the name.
    """
    text = reference.strip()
    if not text:
        raise OmnigentError("Name the project by its ID or name", code=ErrorCode.INVALID_INPUT)
    project = None
    try:
        project_id = uuid_to_bytes(text).hex()
    except InvalidUuidError:
        project_id = None
    if project_id is not None:
        project = project_store.get(project_id, user_id=user_id)
    if project is None:
        named = [
            candidate
            for candidate in project_store.list(user_id=user_id)
            if candidate.name.casefold() == text.casefold()
        ]
        if len(named) > 1:
            raise OmnigentError(
                "More than one project has that name; use its ID", code=ErrorCode.CONFLICT
            )
        project = named[0] if named else None
    if project is None:
        raise OmnigentError(
            "No project you can read has that ID or name", code=ErrorCode.NOT_FOUND
        )
    caller = _factory_caller(project, factory, user_id)
    return ReadProject(
        project, user_id, caller, reads_only(project, user_id, caller, project_store)
    )


def ticket_exists(
    read: ReadProject,
    ticket_id: str,
    *,
    ticket_store: ProjectTicketStore,
    factory: FactoryRuntime | None,
) -> None:
    """Raise ``NOT_FOUND`` unless *ticket_id* is a ticket of the project the person can read."""
    if read.factory_caller is not None and factory is not None:
        factory_tickets.get_ticket(factory, read.factory_caller, ticket_id)
    else:
        ticket_store.get(read.project.id, ticket_id, user_id=read.user_id)


def _clip_strings(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= FIELD_MAX_CHARS else value[:FIELD_MAX_CHARS] + "…"
    if isinstance(value, dict):
        return {key: _clip_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clip_strings(item) for item in value]
    return value


def fenced_read(payload: Any, source: str = DATA_SOURCE, *, clip: bool = True) -> str:
    """The payload as JSON inside an untrusted-data fence, cut at :data:`READ_MAX_CHARS`.

    :param clip: Cut each field at :data:`FIELD_MAX_CHARS`; a mandate is read whole.
    """
    text = json.dumps(_clip_strings(payload) if clip else payload, default=str, sort_keys=True)
    return fenced_data(DATA_LABEL, source, text, max_chars=READ_MAX_CHARS)


def _mandate_view(read: ReadProject) -> dict[str, Any]:
    """The project's mandate, and in a project the person owns its pending proposals."""
    mandate = project_mandate(read.project) or ""
    data: dict[str, Any] = {"mandate": mandate}
    # A Factory project's proposals would change a mandate its agents don't follow.
    if read.owned and not factory_opted_in(read.project.config):
        data["proposals"] = [
            {
                "id": proposal.id,
                "text": proposal.text,
                "mode": proposal.mode,
                "section": proposal.section,
                "replaces": proposal_target(mandate, proposal),
                "stale": proposal_is_stale(mandate, proposal),
                "from_session_id": proposal.session_id,
                "created_at": proposal.created_at,
            }
            for proposal in read.project.mandate_proposals
        ]
    return data


def _feature_open_tickets(
    ticket_store: ProjectTicketStore, project_id: str, user_id: str | None
) -> int:
    total = 0
    for stage in ticket_store.stages(project_id, user_id=user_id)["stages"]:
        if stage.get("is_complete"):
            continue
        total += ticket_store.list(project_id, user_id=user_id, stage_id=stage["id"], limit=1)[
            "total"
        ]
    return total


def _factory_open_tickets(factory: FactoryRuntime, caller: FactoryCaller) -> int:
    """Open tickets across the stages that aren't complete, each counted up to Factory's bound."""
    summary = factory_tickets.ticket_summary(factory, caller)
    return sum(row["count"] for row in summary["stages"] if not row["is_complete"])


def _overview_row(
    project: Project,
    *,
    user_id: str | None,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    conversation_store: ConversationStore,
    factory: FactoryRuntime | None,
    running_ids: frozenset[str],
) -> dict[str, Any]:
    board = BOARD_FACTORY if project.id in running_ids else BOARD_FEATURE
    open_tickets: int | None = None
    caller: FactoryCaller | None = None
    if board == BOARD_FACTORY and factory is not None:
        try:
            caller = project_access(factory, project.id, user_id)
        except OmnigentError:
            # Shared on the project without a Factory level: its tickets stay unread here.
            caller = None
        if caller is not None:
            open_tickets = _factory_open_tickets(factory, caller)
    elif board == BOARD_FEATURE:
        open_tickets = _feature_open_tickets(ticket_store, project.id, user_id)
    # The filter names a project; its name is unique under the owner, who is passed alongside.
    sessions = conversation_store.list_conversations(
        project=project.name,
        project_owner=project.user_id,
        accessible_by=user_id,
        limit=OVERVIEW_SESSION_SCAN,
    ).data
    running = [session for session in sessions if session.live_status in RUNNING_STATUSES]
    return {
        "id": project.id,
        "name": project.name,
        "board": board,
        "access": "owner" if project.user_id == user_id else "shared",
        # On a Factory board without a Factory level, Factory gives the person nothing to change.
        "read_only": (board == BOARD_FACTORY and caller is None)
        or reads_only(project, user_id, caller, project_store),
        "lead_session_id": project.main_session_id,
        "open_tickets": open_tickets,
        "running_sessions": {
            "count": len(running),
            "sessions": [
                {"id": session.id, "title": session.title, "status": session.live_status}
                for session in running[:OVERVIEW_RUNNING_LISTED]
            ],
        },
    }


def overview(
    user_id: str | None,
    *,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    conversation_store: ConversationStore,
    factory: FactoryRuntime | None,
) -> dict[str, Any]:
    """The projects the person owns or is shared on, with their board, Lead, open tickets and
    running sessions."""
    projects = project_store.list(user_id=user_id)
    running_ids = factory_running_ids({project.id: project for project in projects}, factory)
    rows = [
        _overview_row(
            project,
            user_id=user_id,
            project_store=project_store,
            ticket_store=ticket_store,
            conversation_store=conversation_store,
            factory=factory,
            running_ids=running_ids,
        )
        for project in projects[:OVERVIEW_PROJECTS_MAX]
    ]
    return {
        "object": "assistant.overview",
        "more": len(projects) > OVERVIEW_PROJECTS_MAX,
        "content": fenced_read({"projects": rows}),
    }


def _ticket_row(ticket: dict[str, Any]) -> dict[str, Any]:
    """A ticket in a list: its fields without the full description."""
    return {key: value for key, value in ticket.items() if key != "description"}


def _feature_stage_count(
    ticket_store: ProjectTicketStore, project_id: str, user_id: str | None, stage_id: str
) -> int:
    return ticket_store.list(project_id, user_id=user_id, stage_id=stage_id, limit=1)["total"]


def _file_row(stored: Any) -> dict[str, Any]:
    metadata = stored.source_metadata or {}
    kind = metadata.get("kind", "ticket_attachment")
    return {
        "id": stored.id,
        "title": metadata.get("title") or stored.filename,
        "filename": stored.filename,
        "kind": kind,
        "ticket_id": metadata.get("ticket_id"),
        "content_type": stored.content_type,
        "bytes": stored.bytes,
        "created_at": stored.created_at,
        "updated_at": metadata.get("updated_at", stored.created_at),
        "link_url": metadata.get(LINK_URL_KEY) if kind == LINK_KIND else None,
    }


def _feature_view(
    read: ReadProject,
    view: str,
    *,
    ticket_store: ProjectTicketStore,
    project_store: ProjectStore,
    file_store: FileStore,
    ticket_id: str | None,
    stage_id: str | None,
    cursor: str | None,
    limit: int,
) -> dict[str, Any]:
    project_id, user_id = read.project.id, read.user_id
    if view == "board":
        stages = ticket_store.stages(project_id, user_id=user_id)["stages"]
        page = ticket_store.list(project_id, user_id=user_id, limit=limit)
        return {
            "stages": [
                {
                    "id": stage["id"],
                    "name": stage["name"],
                    "is_complete": stage.get("is_complete", False),
                    "count": _feature_stage_count(ticket_store, project_id, user_id, stage["id"]),
                }
                for stage in stages
            ],
            "tickets": [_ticket_row(ticket) for ticket in page["data"]],
            "tickets_more": page["has_more"],
        }
    if view == "tickets":
        page = ticket_store.list(
            project_id, user_id=user_id, stage_id=stage_id, after=cursor, limit=limit
        )
        return {
            "tickets": [_ticket_row(ticket) for ticket in page["data"]],
            "next_cursor": page["last_id"] if page["has_more"] else None,
        }
    if view == "ticket":
        return {"ticket": ticket_store.get(project_id, ticket_id or "", user_id=user_id)}
    if view == "team":
        identities = project_store.list_identities(project_id, user_id=user_id)
        return {
            "roles": [
                {
                    "id": identity.id,
                    "name": identity.name,
                    "instructions": identity.instructions,
                }
                for identity in identities
            ]
        }
    stored = file_store.list_by_metadata(
        PROJECT_METADATA_KEY,
        project_id,
        FILES_SCAN,
        containing=[f'"{LIBRARY_KEY}": true'],
    )
    files = [
        _file_row(item)
        for item in stored
        if (item.source_metadata or {}).get("kind") != FOLDER_KIND
    ]
    return {"files": files[:limit], "files_more": len(files) > limit}


def _factory_view(
    read: ReadProject,
    view: str,
    *,
    factory: FactoryRuntime,
    ticket_id: str | None,
    stage_id: str | None,
    cursor: str | None,
    limit: int,
) -> dict[str, Any]:
    caller = read.factory_caller
    assert caller is not None
    if view == "board":
        summary = factory_tickets.ticket_summary(factory, caller)
        page = factory_tickets.list_tickets(factory, caller, limit=limit)
        return {
            "stages": summary["stages"],
            "tickets": page["data"],
            "tickets_more": page["next_cursor"] is not None,
        }
    if view == "tickets":
        page = factory_tickets.list_tickets(
            factory, caller, stage_id=stage_id, after=cursor, limit=limit
        )
        return {"tickets": page["data"], "next_cursor": page["next_cursor"]}
    if view == "ticket":
        return {"ticket": factory_tickets.get_ticket(factory, caller, ticket_id or "")}
    if view == "team":
        page = factory_identities.list_identities(factory, caller, after=cursor, limit=limit)
        return {"roles": page["data"], "next_cursor": page["next_cursor"]}
    page = factory_files.list_files(factory, caller, after=cursor, limit=limit)
    return {"files": page["data"], "next_cursor": page["next_cursor"]}


def project_view(
    read: ReadProject,
    view: str,
    *,
    ticket_store: ProjectTicketStore,
    project_store: ProjectStore,
    file_store: FileStore,
    factory: FactoryRuntime | None,
    ticket_id: str | None = None,
    stage_id: str | None = None,
    cursor: str | None = None,
    limit: int = PAGE_DEFAULT,
) -> dict[str, Any]:
    """One view of the project: its ``board``, ``tickets``, a ``ticket``, ``team``, ``files`` or
    ``mandate``.

    :raises OmnigentError: ``INVALID_INPUT`` for an unknown view, or a ``ticket`` view with no
        ticket ID.
    """
    if view not in PROJECT_VIEWS:
        raise OmnigentError(
            f"view must be one of {', '.join(PROJECT_VIEWS)}", code=ErrorCode.INVALID_INPUT
        )
    if view == "ticket" and not ticket_id:
        raise OmnigentError("The ticket view needs ticket_id", code=ErrorCode.INVALID_INPUT)
    if view == "mandate":
        return {
            "object": "assistant.project",
            "view": view,
            "project": read.summary(),
            "content": fenced_read({"view": view, **_mandate_view(read)}, clip=False),
        }
    if read.factory_caller is not None and factory is not None:
        data = _factory_view(
            read,
            view,
            factory=factory,
            ticket_id=ticket_id,
            stage_id=stage_id,
            cursor=cursor,
            limit=limit,
        )
    else:
        data = _feature_view(
            read,
            view,
            ticket_store=ticket_store,
            project_store=project_store,
            file_store=file_store,
            ticket_id=ticket_id,
            stage_id=stage_id,
            cursor=cursor,
            limit=limit,
        )
    return {
        "object": "assistant.project",
        "view": view,
        "project": read.summary(),
        "content": fenced_read({"view": view, **data}),
    }
