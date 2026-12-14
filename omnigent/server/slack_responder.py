"""Each Slack thread is answered by its own fresh session, not by the Lead.

The Lead's long-running session has seen the whole board, so its Slack answers
could carry unrelated context into a channel other people read. A thread's
responder starts with only that thread: it may read the board, reply in its own
thread and ask the Lead for real work. The server refuses its board writes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.session_reads import SessionReader, request_session_reads
from omnigent.stores.conversation_store import (
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SLACK_RESPONDER_LABEL_KEY,
    SLACK_RESPONDER_ROLE_LABEL_KEY,
)
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, uuid_to_bytes

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from omnigent.entities import Conversation, Project
    from omnigent.stores import ConversationStore, ProjectStore
    from omnigent.stores.project_slack_store import SlackBinding

# New responder sessions one Slack link may start per rolling hour.
NEW_RESPONDERS_PER_LINK_HOUR = 20
# A responder whose thread has been quiet this long is archived; a later message
# in the thread starts a fresh one.
RESPONDER_IDLE_SECONDS = 7 * 24 * 3600
# How often one link's idle responders are looked for, at most.
IDLE_SWEEP_INTERVAL_SECONDS = 3600
# custom-lint: disable-next=workspace-scoped-cache -- keyed by Slack link IDs, unique uuid4s
_last_idle_sweep: dict[str, float] = {}
# The Omnigent tools a responder may call, with no person approving each call: read
# the board, reply in its thread and ask the Lead. Everything else is denied.
RESPONDER_ALLOWED_TOOLS = (
    "sys_slack_reply",
    "sys_slack_status",
    "sys_ticket_list",
    "sys_ticket_get",
    "sys_project_board_read",
    "sys_project_file_view",
    "sys_session_message",
    # Project memory, read only; the server limits it to the shared and the role's areas.
    "memory_get",
    "memory_list",
    "memory_search",
)
# Denied outright too, so no allow rule in the owner's own settings can turn them on:
# the host's shell and files, terminals, the browser, other sessions and their history.
RESPONDER_DENIED_TOOLS = (
    "sys_os_shell",
    "sys_os_read",
    "sys_os_write",
    "sys_os_edit",
    "sys_terminal_launch",
    "sys_terminal_send",
    "sys_terminal_read",
    "sys_terminal_list",
    "sys_terminal_close",
    "sys_session_create",
    "sys_session_send",
    "sys_session_share",
    "sys_session_close",
    "sys_session_list",
    "sys_session_get_history",
    "sys_session_get_info",
    "sys_agent_download",
    "sys_call_async",
    "sys_add_policy",
    "sys_workflow_save",
    "sys_workflow_update",
    "sys_workflow_delete",
    "sys_reminder_set",
    "memory_write",
    "memory_delete",
    "browser_navigate",
    "browser_click",
    "browser_type",
    "browser_snapshot",
    "browser_screenshot",
)
_OMNIGENT_MCP_PREFIX = "mcp__omnigent__"


def responder_launch_args() -> list[str]:
    """Claude Code args that leave a responder only its allowed Omnigent tools.

    No built-in tools (shell, files, web), no MCP server but Omnigent's, and every
    other tool denied without asking, since nobody is there to approve one. The
    owner's user, project and local settings aren't loaded, so none of their allow
    rules can widen the list; Omnigent's own settings file still applies.
    """
    return [
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "",
        "--tools",
        "",
        "--strict-mcp-config",
        "--allowedTools",
        ",".join(_OMNIGENT_MCP_PREFIX + name for name in RESPONDER_ALLOWED_TOOLS),
        "--disallowedTools",
        ",".join(_OMNIGENT_MCP_PREFIX + name for name in RESPONDER_DENIED_TOOLS),
    ]


async def responder_agent_id(request: Request, host_id: str | None) -> str:
    """The built-in Claude agent, the only harness whose tools a responder can be held to.

    :raises OmnigentError: ``RUNNER_UNAVAILABLE`` when the host can't run it.
    """
    from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT as claude

    unavailable = OmnigentError(
        "Slack answers need the Claude agent on the project's host; the watcher will retry",
        code=ErrorCode.RUNNER_UNAVAILABLE,
    )
    if claude.agent_name in getattr(request.app.state, "suppressed_agent_names", ()):
        raise unavailable
    registry = getattr(request.app.state, "host_registry", None)
    host = registry.get(host_id) if registry and host_id else None
    readiness = (host.hello.configured_harnesses or {}) if host else {}
    available = readiness.get(claude.harness)
    if available is not None and available not in (True, "cli-unresponsive"):
        raise unavailable
    agents = getattr(request.app.state, "agent_store", None)
    agent = await asyncio.to_thread(agents.get_by_name, claude.agent_name) if agents else None
    if agent is None or not agent.operator_authored:
        raise unavailable
    return agent.id


# How far up a caller's parents and side-chat sources the check looks.
_MAX_LINEAGE_DEPTH = 32
# One lock per link, so two deliveries for a new thread start one responder.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by Slack link IDs, unique uuid4s
_creation_locks: dict[str, asyncio.Lock] = {}


@dataclass(frozen=True)
class SlackResponder:
    """The session answering one Slack thread of a project's link.

    :param role_id: The role whose setup it answers with: an identity id, or
        ``"orchestrator"`` for the Lead; ``None`` when unknown.
    """

    session_id: str
    binding_id: str
    thread_ts: str
    role_id: str | None = None


# Project config naming the role whose setup answers Slack; absent means the Lead.
ANSWERING_ROLE_CONFIG_KEY = "slack_answering_role"


@dataclass(frozen=True)
class AnsweringRole:
    """The role a project's Slack responders answer as: its setup, never its conversation."""

    role_id: str
    name: str
    instructions: str = ""
    model: str | None = None
    effort: str | None = None


def lead_answering_role(project: Project) -> AnsweringRole:
    from omnigent.entities.project_routing import LEAD_IDENTITY_ID, LEAD_NAME

    return AnsweringRole(LEAD_IDENTITY_ID, LEAD_NAME, project.lead_charter or "")


def answering_role(project: Project, projects: ProjectStore) -> AnsweringRole:
    """The configured role, or the Lead when none is set or it no longer exists."""
    configured = (project.config or {}).get(ANSWERING_ROLE_CONFIG_KEY)
    if isinstance(configured, str) and configured:
        identity = projects.get_identity(project.id, configured, user_id=project.user_id)
        if identity is not None:
            return AnsweringRole(
                identity.id,
                identity.name,
                identity.instructions or "",
                identity.model,
                identity.effort,
            )
    return lead_answering_role(project)


def responder_memory_prefixes(responder: SlackResponder) -> tuple[str, ...]:
    """The memory a responder may read: the shared area and its role's; none if unknown."""
    from omnigent.server.project_memory import SHARED_AREA, identity_area

    if not responder.role_id:
        return ()
    return (SHARED_AREA, identity_area(responder.role_id))


def responder_label(binding_id: str, thread_ts: str) -> str:
    return f"{binding_id}:{thread_ts}"


def responder_title(thread_ts: str) -> str:
    """A stable title, so the thread's later messages find the same responder."""
    return f"Slack thread {thread_ts}"


def responder_of(conversation: Conversation) -> SlackResponder | None:
    """The thread *conversation* answers, from its server-owned label, else ``None``."""
    labels = conversation.labels or {}
    value = labels.get(SLACK_RESPONDER_LABEL_KEY) or ""
    binding_id, _, thread_ts = value.partition(":")
    if not binding_id or not thread_ts:
        return None
    role_id = labels.get(SLACK_RESPONDER_ROLE_LABEL_KEY) or None
    return SlackResponder(normalize_uuid(conversation.id), binding_id, thread_ts, role_id)


def _names_a_session(source: str) -> bool:
    """Whether *source* is a session ID in a form the store accepts."""
    try:
        uuid_to_bytes(source)
    except InvalidUuidError:
        return False
    return True


def calling_responder_lineage(
    request: Request, conversations: SessionReader
) -> SlackResponder | None:
    """The responder the calling agent runs under, itself or as a sub-agent or side chat.

    Requests without the orchestration-source header (people) never are. A source that
    names no session, or a lineage deeper than the bound, can't be checked, so it is
    treated as a responder and refused rather than let in.
    """
    raw_source = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
    if raw_source and not _names_a_session(raw_source):
        return SlackResponder("", "", "")
    current_id = normalize_uuid(raw_source) if raw_source else None
    seen: set[str] = set()
    while current_id is not None:
        if current_id in seen or len(seen) >= _MAX_LINEAGE_DEPTH:
            return SlackResponder(current_id, "", "")
        seen.add(current_id)
        current = conversations.get_conversation(current_id)
        if current is None:
            return None
        found = responder_of(current)
        if found is not None:
            return found
        source = current.side_chat_parent_id or (current.labels or {}).get(
            SIDE_CHAT_SOURCE_LABEL_KEY
        )
        parent = source or current.parent_conversation_id
        current_id = normalize_uuid(parent) if parent else None
    return None


def refuse_slack_responder(request: Request, conversations: SessionReader, action: str) -> None:
    """Raise 403 when the caller runs under a Slack thread's responder.

    :param action: What was attempted, for the message, e.g. ``"Commenting"``.
    """
    if ORCHESTRATION_SOURCE_HEADER not in request.headers:
        return
    source = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
    if source and not _names_a_session(source):
        raise OmnigentError(
            f"{action} is refused: the calling session's ID isn't a valid session ID",
            code=ErrorCode.FORBIDDEN,
        )
    if calling_responder_lineage(request, conversations) is not None:
        raise OmnigentError(
            f"{action} is refused for a Slack thread's responder. Ask the project's Lead "
            'with sys_session_message(session_id="lead") and say what the person wants.',
            code=ErrorCode.FORBIDDEN,
        )


# Project config: whether only project members are in the Slack channel; absent means
# they are, so answers may use the board as before.
MEMBERS_ONLY_CONFIG_KEY = "slack_members_only"
_OPEN_CHANNEL_REFUSAL = (
    "This project's Slack channel includes people outside the project, so a Slack "
    "answer may use only this thread's own ticket and the project's name and description"
)


def channel_is_members_only(project: Project) -> bool:
    return (project.config or {}).get(MEMBERS_ONLY_CONFIG_KEY) is not False


@dataclass(frozen=True)
class OpenChannelScope:
    """What a responder of a channel open to outsiders may read: its thread's own ticket."""

    ticket_ids: frozenset[str]


def responder_link_project(
    request: Request, responder: SlackResponder, projects: ProjectStore | None
) -> Project | None:
    """The project of *responder*'s Slack link, read now, or ``None`` when it can't be found."""
    links = getattr(getattr(request.app, "state", None), "project_slack_store", None)
    binding = links.get_by_id(responder.binding_id) if links and responder.binding_id else None
    if binding is None or projects is None:
        return None
    return projects.get(binding.project_id, user_id=binding.owner_user_id)


def responder_channel_is_open(
    request: Request, responder: SlackResponder, projects: ProjectStore | None
) -> bool:
    """Whether *responder*'s channel may include people outside the project; unknown counts."""
    project = responder_link_project(request, responder, projects)
    return project is None or not channel_is_members_only(project)


def open_channel_scope(
    request: Request, conversations: ConversationStore, projects: ProjectStore | None
) -> OpenChannelScope | None:
    """The calling responder's limits when its channel isn't members-only, else ``None``.

    The setting is read at every call, so turning it off applies at once. A responder whose
    project or link can't be resolved gets an empty scope, which reads nothing.
    """
    if ORCHESTRATION_SOURCE_HEADER not in request.headers:
        return None
    responder = calling_responder_lineage(request, conversations)
    if responder is None:
        return None
    project = responder_link_project(request, responder, projects)
    if project is None:
        return OpenChannelScope(frozenset())
    if channel_is_members_only(project):
        return None
    relay = getattr(getattr(request.app, "state", None), "project_slack_relay_store", None)
    thread = (
        relay.thread(responder.binding_id, responder.thread_ts)
        if relay is not None and responder.binding_id
        else None
    )
    ticket_id: str | None = getattr(thread, "ticket_id", None)
    return OpenChannelScope(frozenset({normalize_uuid(ticket_id)} if ticket_id else ()))


def responder_write_guard(
    conversations: ConversationStore | None,
    action: str,
    *,
    projects: ProjectStore | None = None,
    open_reads: str = "none",
) -> Callable[[Request], Awaitable[None]]:
    """A router dependency refusing every write a responder lineage makes.

    Reads pass, unless the responder's channel is open to outsiders. Then *open_reads*
    decides: ``"thread_ticket"`` allows only ``GET …/tickets/<its thread's ticket>``, and
    ``"none"`` refuses every read.
    """

    async def guard(request: Request) -> None:
        if conversations is None:
            return
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            reads = request_session_reads(request, conversations)
            await asyncio.to_thread(refuse_slack_responder, request, reads, action)
            return
        if projects is None:
            return
        scope = await asyncio.to_thread(open_channel_scope, request, conversations, projects)
        if scope is None:
            return
        route = getattr(request.scope.get("route"), "path", "")
        ticket = request.path_params.get("ticket_id")
        allowed = (
            open_reads == "thread_ticket"
            and route.endswith("/{ticket_id}")
            and isinstance(ticket, str)
            and (normalize_uuid(ticket) or ticket) in scope.ticket_ids
        )
        if not allowed:
            raise OmnigentError(_OPEN_CHANNEL_REFUSAL, code=ErrorCode.FORBIDDEN)

    return guard


async def find_responder(
    conversations: ConversationStore, project: Project, binding_id: str, thread_ts: str
) -> str | None:
    """The live responder session for the thread, if one was started."""
    page = await asyncio.to_thread(
        conversations.list_conversations,
        limit=20,
        title=responder_title(thread_ts),
        owned_by=project.user_id,
    )
    label = responder_label(binding_id, thread_ts)
    for conversation in page.data:
        if (
            conversation.project_id == project.id
            and not conversation.archived
            and (conversation.labels or {}).get(SLACK_RESPONDER_LABEL_KEY) == label
        ):
            return normalize_uuid(conversation.id)
    return None


async def ensure_responder(
    request: Request,
    project: Project,
    binding: SlackBinding,
    thread_ts: str,
    *,
    conversations: ConversationStore,
    may_start: Callable[[], bool],
    role: AnsweringRole,
) -> str | None:
    """The thread's responder session, starting it on the project's agent and host if needed.

    :param may_start: Asked only when a new session is needed; ``False`` means the
        link has started too many this hour.
    :returns: The session id, or ``None`` when *may_start* refused a new one.
    :raises OmnigentError: ``RUNNER_UNAVAILABLE`` when it can't start, so the watcher retries.
    """
    from omnigent.server.project_main_session import project_session_payload

    lock = _creation_locks.setdefault(binding.id, asyncio.Lock())
    async with lock:
        found = await find_responder(conversations, project, binding.id, thread_ts)
        if found is not None:
            return found
        if not may_start():
            return None
        create = getattr(request.app.state, "project_session_create", None)
        unavailable = "This Slack thread's responder couldn't start; the watcher will retry"
        if create is None:
            raise OmnigentError(unavailable, code=ErrorCode.RUNNER_UNAVAILABLE)
        label = responder_label(binding.id, thread_ts)

        async def label_responder(session_id: str) -> None:
            # Server-owned, so it is written here before launch, never seeded by a client.
            # Not the role's identity label: the responder answers as the role but never
            # holds it, so it can't act for the role on the board.
            await asyncio.to_thread(
                conversations.set_labels,
                session_id,
                {SLACK_RESPONDER_LABEL_KEY: label, SLACK_RESPONDER_ROLE_LABEL_KEY: role.role_id},
            )

        try:
            payload = await project_session_payload(
                request,
                project,
                {"project_id": project.id, "title": responder_title(thread_ts)},
            )
            # Slack text is untrusted: the project's own agent, harness and permission
            # mode never apply here, only the locked-down Claude agent.
            for key in ("harness_override", "permission_mode", "sandbox_provider"):
                payload.pop(key, None)
            # An explicit null, since a missing git would take the project's default again.
            payload["git"] = None
            payload["agent_id"] = await responder_agent_id(request, payload.get("host_id"))
            payload["terminal_launch_args"] = responder_launch_args()
            if role.model:
                payload["model_override"] = role.model
            if role.effort:
                payload["reasoning_effort"] = role.effort
            created = await create(request, project.user_id, payload, label_responder)
        except OmnigentError as exc:
            raise OmnigentError(unavailable, code=ErrorCode.RUNNER_UNAVAILABLE) from exc
        session_id = getattr(created, "id", None) or getattr(created, "session_id", None)
        if not isinstance(session_id, str):
            raise OmnigentError(unavailable, code=ErrorCode.RUNNER_UNAVAILABLE)
        return normalize_uuid(session_id)


async def archive_idle_responders(
    app: object,
    conversations: ConversationStore,
    project: Project,
    binding_id: str,
    *,
    now: float,
) -> list[str]:
    """Archive the link's responders whose threads have been quiet for a week.

    A running responder is left alone. Archiving stops its runner the way a retired
    branch's is stopped; the thread's replies and outbox live in the relay store.

    :returns: The archived session ids.
    """
    from omnigent.server.routes._sessions.orchestration import _spawn_archive_stop

    prefix = f"{binding_id}:"
    cutoff = now - RESPONDER_IDLE_SECONDS
    archived: list[str] = []
    after: str | None = None
    # Held while archiving, so a message can't pick a responder this sweep is archiving.
    lock = _creation_locks.setdefault(binding_id, asyncio.Lock())
    async with lock:
        for _ in range(20):
            page = await asyncio.to_thread(
                conversations.list_conversations,
                limit=100,
                after=after,
                project=project.name,
                project_owner=project.user_id,
                owned_by=project.user_id,
            )
            for conversation in page.data:
                label = (conversation.labels or {}).get(SLACK_RESPONDER_LABEL_KEY) or ""
                if (
                    conversation.project_id != project.id
                    or not label.startswith(prefix)
                    or conversation.archived
                    or conversation.live_status == "running"
                    or conversation.updated_at > cutoff
                ):
                    continue
                await asyncio.to_thread(
                    conversations.update_conversation, conversation.id, archived=True
                )
                state = getattr(app, "state", None)
                _spawn_archive_stop(
                    conversation.id,
                    conversations,
                    getattr(state, "runner_router", None),
                    getattr(state, "host_registry", None),
                    host_store=getattr(state, "host_store", None),
                    sandbox_config=getattr(state, "sandbox_config", None),
                    host_session_recoverer=getattr(state, "host_session_recoverer", None),
                )
                archived.append(normalize_uuid(conversation.id))
            if not page.has_more or not page.data:
                break
            after = page.data[-1].id
    return archived


def idle_sweep_due(binding_id: str, *, now: float) -> bool:
    """Whether this link's idle responders are due a look; marks the look as taken."""
    last = _last_idle_sweep.get(binding_id)
    if last is not None and now - last < IDLE_SWEEP_INTERVAL_SECONDS:
        return False
    _last_idle_sweep[binding_id] = now
    return True
