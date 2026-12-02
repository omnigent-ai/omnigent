"""Factory's tools for agent sessions: the board's tickets and the project's identities.

:class:`FactoryTools` serves them as the ``omnigent_factory`` MCP service (see
:class:`~omnigent.factory.runtime.FactoryToolProvider`), so a native harness shows each
as ``mcp__omnigent__omnigent_factory__<name>``. The gateway offers them only to a
Factory session, asks its runner for every call, and passes the turn's actor.

Each call works on the calling session's project, as the turn's user (``run_as``)
acting through an agent: the calling session is its one verified source, recorded on
any activity it causes. Tools call the same service functions as the board's routes,
in process, so every level and rule is the service's own. A side chat of a role's
session (the Lead or an identity) keeps the role's persona but not its authority, so
it reads and comments but makes no coordination writes.

Deleting, retiring and restoring identities, and choosing the router or Reviewer, take
the owner in person, so no tool offers them. File names and contents that people and
agents wrote come back inside the fence for file data, marked as data, not instructions.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import files, identities, tickets
from omnigent.factory.access import FactoryCaller, not_found
from omnigent.factory.identity_routes import IdentityCreate, IdentityEdit
from omnigent.factory.identity_sessions import start_identity_session
from omnigent.factory.identity_store import IDENTITY_PAGE_MAX, api_identity_id
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.stages import project_stages
from omnigent.factory.ticket_routes import CommentCreate, SessionLink, TicketCreate, TicketEdit
from omnigent.factory.ticket_store import EVENT_PAGE_MAX, TICKET_PAGE_MAX
from omnigent.runtime.content_resolver import MAX_TEXT_UPLOAD_BYTES
from omnigent.server.auth import LEVEL_READ
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores import ConversationStore

_logger = logging.getLogger(__name__)

_ID_MAX_CHARS = 64
_CURSOR_MAX_CHARS = 200
_QUERY_MAX_CHARS = 500
_PAGE = 50
#: How far up a session's parents and side-chat sources the role check looks.
_LINEAGE_MAX = 32
_SCOPE = " Works on this session's project."
#: Paging fields the services take as keywords whether or not a call sets them.
_PAGING = ("after", "limit")
#: Most characters of a text file one ``file_view`` call returns.
FILE_VIEW_MAX_CHARS = 50_000

Id = Field(min_length=1, max_length=_ID_MAX_CHARS)


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _NoArguments(_Arguments):
    pass


class _TicketPage(_Arguments):
    stage_id: str | None = Field(default=None, max_length=_ID_MAX_CHARS)
    after: str | None = Field(default=None, max_length=_CURSOR_MAX_CHARS)
    limit: int = Field(default=_PAGE, ge=1, le=TICKET_PAGE_MAX)


class _TicketSearch(_TicketPage):
    query: str = Field(min_length=1, max_length=_QUERY_MAX_CHARS)
    limit: int = Field(default=tickets.SEARCH_PAGE_DEFAULT, ge=1, le=TICKET_PAGE_MAX)


class _TicketRef(_Arguments):
    ticket_id: str = Id


class _TicketEvents(_TicketRef):
    after: str | None = Field(default=None, max_length=_CURSOR_MAX_CHARS)
    limit: int = Field(default=_PAGE, ge=1, le=EVENT_PAGE_MAX)


class _TicketSessions(_TicketRef):
    after: str | None = Field(default=None, max_length=_CURSOR_MAX_CHARS)
    limit: int = Field(default=_PAGE, ge=1, le=TICKET_PAGE_MAX)


class _TicketUpdate(TicketEdit):
    ticket_id: str = Id


class _TicketComment(CommentCreate):
    ticket_id: str = Id


class _SessionLink(SessionLink):
    ticket_id: str = Id
    session_id: str | None = Field(
        default=None,
        max_length=_ID_MAX_CHARS,
        description="The session to link; left out, this one.",
    )


class _SessionUnlink(_TicketRef):
    session_id: str = Id


class _IdentityPage(_Arguments):
    after: str | None = Field(default=None, max_length=_CURSOR_MAX_CHARS)
    limit: int = Field(default=_PAGE, ge=1, le=IDENTITY_PAGE_MAX)


class _IdentityUpdate(IdentityEdit):
    identity_id: str = Id


class _IdentityStart(_Arguments):
    identity_id: str = Field(
        min_length=1,
        max_length=_ID_MAX_CHARS,
        description="The identity to start; the Lead (orchestrator) can't be.",
    )


class _ArtifactSave(_Arguments):
    filename: str = Field(
        min_length=1,
        max_length=files.FILENAME_MAX_CHARS,
        description="Its name, with a text extension such as .md, .txt or .json.",
    )
    content: str = Field(min_length=1, max_length=MAX_TEXT_UPLOAD_BYTES)
    title: str | None = Field(default=None, max_length=files.TITLE_MAX_CHARS)
    description: str | None = Field(default=None, max_length=files.DESCRIPTION_MAX_CHARS)
    ticket_id: str | None = Field(
        default=None,
        max_length=_ID_MAX_CHARS,
        description="A ticket to attach it to, as one of the ticket's outputs.",
    )


class _ArtifactList(_Arguments):
    ticket_id: str | None = Field(
        default=None,
        max_length=_ID_MAX_CHARS,
        description="List this ticket's attachments instead of the project's files.",
    )
    kind: Literal["upload", "artifact"] | None = Field(
        default=None,
        description="upload keeps files people uploaded; artifact keeps files agents saved.",
    )
    since: int | None = Field(
        default=None, ge=0, description="Keep files saved at or after this time, in Unix seconds."
    )
    after: str | None = Field(default=None, max_length=_CURSOR_MAX_CHARS)
    limit: int = Field(default=files.ATTACHMENT_PAGE_DEFAULT, ge=1, le=files.FILE_PAGE_MAX)


class _FileView(_Arguments):
    file_id: str = Id
    offset: int = Field(
        default=0, ge=0, description="The character to start from, to read on in a long file."
    )


@dataclass(frozen=True)
class _ToolText:
    """A tool's output that is already text, such as fenced file data."""

    text: str


@dataclass(frozen=True)
class _Call:
    """One tool call: who makes it, from which session, with the server's request."""

    factory: FactoryRuntime
    caller: FactoryCaller
    conversation: Conversation
    request: Request | None


_Run = Callable[[_Call, Any], Awaitable[Any]]


@dataclass(frozen=True)
class _Tool:
    """A Factory tool.

    :param coordination: What it does, for the refusal, when a role's side chat may
        not; ``None`` for reads and comments.
    """

    name: str
    description: str
    arguments: type[_Arguments] | type[BaseModel]
    run: _Run
    coordination: str | None = None


def _in_thread(action: Callable[..., Any], *names: str, **fixed: Any) -> _Run:
    """Run *action* (``factory, caller, *args, **kwargs``) off the event loop, passing
    the arguments named in *names* positionally and the rest as keywords."""

    async def run(call: _Call, arguments: BaseModel) -> Any:
        values = arguments.model_dump(exclude_unset=True)
        positional = [values.pop(name) for name in names]
        for name in _PAGING:
            if name in type(arguments).model_fields:
                values[name] = getattr(arguments, name)
        return await asyncio.to_thread(
            action, call.factory, call.caller, *positional, **values, **fixed
        )

    return run


async def _project(call: _Call, _arguments: BaseModel) -> dict[str, Any]:
    """The project's mandate and stages, and the identity this session works as."""
    project = call.caller.project
    tickets.require_level(call.caller, LEVEL_READ)
    settings = factory_settings(project.config)
    mandate = settings.get("mandate")
    identity_id = (call.conversation.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY)
    identity = (
        await asyncio.to_thread(call.factory.identities.get_identity, project.id, identity_id)
        if identity_id
        else None
    )
    return {
        "project_id": project.id,
        "name": project.name,
        "mandate": mandate if isinstance(mandate, str) else "",
        "stages": project_stages(settings).document(),
        "identity": (
            {
                "id": api_identity_id(identity.id),
                "name": identity.name,
                "instructions": identity.instructions,
            }
            if identity is not None
            else None
        ),
    }


async def _link(call: _Call, arguments: BaseModel) -> Any:
    assert isinstance(arguments, _SessionLink)
    session_id = arguments.session_id or call.conversation.id
    return await asyncio.to_thread(
        tickets.link_session,
        call.factory,
        call.caller,
        arguments.ticket_id,
        session_id,
        involvement=arguments.involvement,
    )


async def _unlink(call: _Call, arguments: BaseModel) -> dict[str, Any]:
    assert isinstance(arguments, _SessionUnlink)
    removed = await asyncio.to_thread(
        tickets.unlink_session,
        call.factory,
        call.caller,
        arguments.ticket_id,
        arguments.session_id,
    )
    return {"removed": removed}


async def _start(call: _Call, arguments: BaseModel) -> dict[str, Any]:
    assert isinstance(arguments, _IdentityStart)
    if call.request is None:
        raise OmnigentError(
            "This server can't start sessions here", code=ErrorCode.RUNNER_UNAVAILABLE
        )
    return await start_identity_session(
        call.request, call.factory, call.caller, arguments.identity_id
    )


async def _related(call: _Call, arguments: BaseModel) -> dict[str, Any]:
    assert isinstance(arguments, _TicketRef)
    related = await asyncio.to_thread(
        tickets.related_tickets, call.factory, call.caller, arguments.ticket_id
    )
    return {"data": related}


async def _artifact_save(call: _Call, arguments: BaseModel) -> dict[str, Any]:
    assert isinstance(arguments, _ArtifactSave)
    saved = await asyncio.to_thread(
        files.save_text,
        call.factory,
        call.caller,
        arguments.filename,
        arguments.content,
        title=arguments.title,
        description=arguments.description,
        ticket_id=arguments.ticket_id,
    )
    return {key: saved[key] for key in ("id", "filename", "content_type", "bytes", "ticket_id")}


async def _artifact_list(call: _Call, arguments: BaseModel) -> _ToolText:
    assert isinstance(arguments, _ArtifactList)
    filters = arguments.model_dump(include={"kind", "since", "after", "limit"})
    if arguments.ticket_id is None:
        page = await asyncio.to_thread(files.list_files, call.factory, call.caller, **filters)
    else:
        page = await asyncio.to_thread(
            files.list_attachments, call.factory, call.caller, arguments.ticket_id, **filters
        )
    return _ToolText(files.fenced(page))


async def _file_view(call: _Call, arguments: BaseModel) -> _ToolText:
    assert isinstance(arguments, _FileView)
    stored = await asyncio.to_thread(
        files.stored_file, call.factory, call.caller, arguments.file_id
    )
    found: dict[str, Any] = {"file": files.file_view(call.caller.project.id, stored)}
    if not files.is_text(stored):
        found["text"] = None
        found["note"] = "This tool returns the text of text files only."
        return _ToolText(files.fenced(found))
    content = await asyncio.to_thread(files.file_bytes, call.factory, stored)
    text = content.decode("utf-8", errors="replace")
    end = arguments.offset + FILE_VIEW_MAX_CHARS
    found["offset"] = arguments.offset
    found["next_offset"] = end if end < len(text) else None
    return _ToolText(files.fenced(found, text[arguments.offset : end]))


TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "project_get",
        "Read this project's mandate, its ordered stages, and the identity this session "
        "works as with its project-specific instructions. Re-read it when they may have "
        "changed: the newest text wins over what you were started with." + _SCOPE,
        _NoArguments,
        _project,
    ),
    _Tool(
        "ticket_list",
        "List the project's tickets, newest first, optionally in one stage. Pass "
        "next_cursor as after for the next page." + _SCOPE,
        _TicketPage,
        _in_thread(tickets.list_tickets),
    ),
    _Tool(
        "ticket_search",
        "Find tickets whose title or description holds every word of query, newest "
        "first. Each call reads a bounded window of the board, so a page can match few "
        "or none while next_cursor continues the search." + _SCOPE,
        _TicketSearch,
        _in_thread(tickets.search_tickets, "query"),
    ),
    _Tool(
        "ticket_summary",
        "Count the tickets in each stage, up to a bound per stage." + _SCOPE,
        _NoArguments,
        _in_thread(tickets.ticket_summary),
    ),
    _Tool(
        "ticket_get",
        "Read one ticket, with its open ask." + _SCOPE,
        _TicketRef,
        _in_thread(tickets.get_ticket, "ticket_id"),
    ),
    _Tool(
        "ticket_events",
        "Read a ticket's activity, oldest first." + _SCOPE,
        _TicketEvents,
        _in_thread(tickets.list_events, "ticket_id"),
    ),
    _Tool(
        "ticket_sessions",
        "List the sessions linked to a ticket and what each did there." + _SCOPE,
        _TicketSessions,
        _in_thread(tickets.list_sessions, "ticket_id"),
    ),
    _Tool(
        "ticket_related",
        "List the tickets a ticket names as related that still exist." + _SCOPE,
        _TicketRef,
        _related,
    ),
    _Tool(
        "ticket_create",
        "File a ticket; only title is needed. It starts in the first stage; labels, "
        "related tickets or a later stage need Editor. Tickets outlive sessions and "
        "can't be deleted." + _SCOPE,
        TicketCreate,
        _in_thread(tickets.create_ticket),
        coordination="Filing tickets",
    ),
    _Tool(
        "ticket_update",
        "Edit, move, label and comment on a ticket at once (Editor). A sign-off needs its "
        "giver: product-ok, risk-ok and push-ok a Manager in person, owner-ok the owner in "
        "person, and approved the owner or the project's Reviewer." + _SCOPE,
        _TicketUpdate,
        _in_thread(tickets.update_ticket, "ticket_id"),
        coordination="Editing tickets",
    ),
    _Tool(
        "ticket_comment",
        "Comment on a ticket. A final update, for the human, needs Editor and a ticket in "
        "its completed stage." + _SCOPE,
        _TicketComment,
        _in_thread(tickets.comment_on_ticket, "ticket_id"),
    ),
    _Tool(
        "ticket_link_session",
        "Link a session, this one unless named, to a ticket, or change what it did there "
        "(Editor)." + _SCOPE,
        _SessionLink,
        _link,
        coordination="Linking sessions to tickets",
    ),
    _Tool(
        "ticket_unlink_session",
        "Unlink a session from a ticket (Editor)." + _SCOPE,
        _SessionUnlink,
        _unlink,
        coordination="Unlinking sessions from tickets",
    ),
    _Tool(
        "identity_list",
        "List the project's identities, its Lead included, oldest first: each one's name, "
        "project-specific instructions, overrides and active session, and which receives "
        "routed events. Read it before adding one, to reuse a suitable role." + _SCOPE,
        _IdentityPage,
        _in_thread(identities.list_identities),
    ),
    _Tool(
        "identity_create",
        "Add an identity, a persistent role such as a PM, with its project-specific "
        "instructions (Manager). Names are unique, and Lead and Orchestrator are "
        "reserved. The overrides that choose what runs as the owner are the owner's to "
        "set." + _SCOPE,
        IdentityCreate,
        _in_thread(identities.create_identity),
        coordination="Adding identities",
    ),
    _Tool(
        "identity_update",
        "Rename an identity an agent created, or change its project-specific instructions "
        "or overrides (Manager). The Lead, the router and the Reviewer are the owner's to "
        "edit, in person. Running sessions keep the old instructions until they're "
        "updated." + _SCOPE,
        _IdentityUpdate,
        _in_thread(identities.update_identity, "identity_id"),
        coordination="Editing identities",
    ),
    _Tool(
        "identity_session",
        "Start an identity's session, or get its live one, to hand it a workstream; then "
        "message that session. The session runs with the identity's own settings. Only "
        "the owner's sessions may, and never for the Lead." + _SCOPE,
        _IdentityStart,
        _start,
        coordination="Starting identity sessions",
    ),
    _Tool(
        "artifact_save",
        "Save a text file you wrote, such as a plan, report or log, to the project's files "
        "(Editor). With ticket_id it's also attached to that ticket as an output. Text files "
        f"up to {MAX_TEXT_UPLOAD_BYTES // (1024 * 1024)} MB; returns the file's id." + _SCOPE,
        _ArtifactSave,
        _artifact_save,
    ),
    _Tool(
        "artifact_list",
        "List the project's files, newest first, or with ticket_id that ticket's attachments. "
        "kind and since filter one bounded page, so a page can hold few files while "
        "next_cursor goes on." + _SCOPE,
        _ArtifactList,
        _artifact_list,
    ),
    _Tool(
        "file_view",
        "Read a project file by its id: its name, type and size, and for a text file up to "
        f"{FILE_VIEW_MAX_CHARS:,} characters of its text from offset. Other files come back "
        "without their content." + _SCOPE,
        _FileView,
        _file_view,
    ),
)
_BY_NAME = {tool.name: tool for tool in TOOLS}


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema.pop("title", None)
    return schema


def _result(payload: Any) -> dict[str, Any]:
    output = (
        payload.text if isinstance(payload, _ToolText) else json.dumps(payload, ensure_ascii=False)
    )
    return {"result": {"output": output}, "isError": False}


def _error(message: str) -> dict[str, Any]:
    return {"result": {"output": message}, "isError": True}


class FactoryTools:
    """The board's ticket and identity tools, served to Factory sessions.

    :param factory: The server's Factory runtime.
    :param conversations: The conversation store, read to place a calling side chat.
    """

    def __init__(self, factory: FactoryRuntime, conversations: ConversationStore) -> None:
        self._factory = factory
        self._conversations = conversations
        self._schemas = [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": _schema(tool.arguments),
            }
            for tool in TOOLS
        ]

    def tools(self) -> list[dict[str, Any]]:
        return self._schemas

    async def call(
        self,
        conversation: Conversation,
        name: str,
        arguments: dict[str, Any],
        actor: dict[str, str] | None,
        *,
        request: Request | None = None,
    ) -> dict[str, Any]:
        tool = _BY_NAME.get(name)
        if tool is None:
            return _error(f"Unknown Factory tool {name!r}")
        try:
            parsed = tool.arguments.model_validate(arguments)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(map(str, error['loc'])) or 'arguments'}: {error['msg']}"
                for error in exc.errors(include_context=False)
            )
            return _error(f"Invalid arguments: {problems}")
        try:
            caller = await asyncio.to_thread(self._caller, conversation, actor)
            if tool.coordination is not None:
                await asyncio.to_thread(self._refuse_role_side_chat, conversation, tool)
            payload = await tool.run(_Call(self._factory, caller, conversation, request), parsed)
        except OmnigentError as exc:
            return _error(exc.message)
        except Exception:
            _logger.exception("Factory tool %s failed", name)
            return _error(f"{name} failed; try again")
        return _result(payload)

    def _caller(self, conversation: Conversation, actor: dict[str, str] | None) -> FactoryCaller:
        """The turn's user on the session's project, as an agent working from the session."""
        user_id = (actor or {}).get("run_as") or None
        factory = self._factory
        if not conversation.project_id or not factory.enabled_for(user_id):
            raise not_found()
        project = factory.project(conversation.project_id)
        if project is None or not factory.project_active(project):
            raise not_found()
        level = factory.project_level(project, user_id)
        if level is None:
            raise not_found()
        return FactoryCaller(user_id, project, level, source_session_id=conversation.id)

    def _refuse_role_side_chat(self, conversation: Conversation, tool: _Tool) -> None:
        """Refuse a coordination write from a side chat of a role's session, or from
        anything started under one.

        :raises OmnigentError: ``FORBIDDEN`` naming the role's session to ask instead.
        """
        current: Conversation | None = conversation
        seen: set[str] = set()
        while current is not None:
            if current.id in seen or len(seen) >= _LINEAGE_MAX:
                raise OmnigentError(
                    f"{tool.coordination} isn't open to a session this far down its chain",
                    code=ErrorCode.FORBIDDEN,
                )
            seen.add(current.id)
            source_id = current.side_chat_parent_id or (current.labels or {}).get(
                SIDE_CHAT_SOURCE_LABEL_KEY
            )
            if source_id:
                source = self._conversations.get_conversation(source_id)
                if source is not None and self._holds_role(source):
                    raise OmnigentError(
                        f"{tool.coordination} is for the role's own session, {source.id}; "
                        "a side chat of it can read and comment. Ask that session instead",
                        code=ErrorCode.FORBIDDEN,
                    )
            next_id = source_id or current.parent_conversation_id
            current = self._conversations.get_conversation(next_id) if next_id else None

    def _holds_role(self, session: Conversation) -> bool:
        """Whether *session* is an identity's live session, the Lead's included."""
        identity_id = (session.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY)
        if not identity_id or not session.project_id:
            return False
        identity = self._factory.identities.get_identity(session.project_id, identity_id)
        return identity is not None and identity.active_session_id == session.id
