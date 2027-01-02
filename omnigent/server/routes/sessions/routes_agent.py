"""Agent sub-resource routes: get/update session agent, MCP proxy."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, cast

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import Response, StreamingResponse

from omnigent.automations_availability import (
    ACCEPTED_TOOL_GROUPS_HEADER,
    AUTOMATIONS_HEADER,
    NEGOTIATED_TOOL_GROUPS,
    SPACES_HEADER,
    USER_INBOX_HEADER,
)
from omnigent.db.utils import shared_read_scope
from omnigent.entities import Agent, Conversation
from omnigent.errors import SESSION_AGENT_MISSING_MESSAGE, ErrorCode, OmnigentError
from omnigent.factory.role_launch import role_requires_approval
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.mcp_selection import (
    FACTORY_MCP_SELECTION,
    MCP_SELECTION_HEADER,
    MCP_SELECTION_PREFIX,
    selected_mcp_spec,
)
from omnigent.memory_availability import (
    MEMORY_HEADER,
    MEMORY_OPT_OUT_HEADER,
    MEMORY_PREFERENCE_HEADER,
    MEMORY_SEARCH_HEADER,
)
from omnigent.native.native_coding_agents import native_coding_agent_for_agent_name
from omnigent.policies.builtins.safety import PI_NATIVE_ASK_ONLY_PATH_TOOLS
from omnigent.policies.registry import LOCAL_SINGLE_USER_HEADER, POLICY_MODULES_HEADER
from omnigent.runner.identity import (
    AGENT_DOWNLOAD_TOOL_HEADER,
    OMNIGENT_INTERNAL_WS_ORIGIN,
    RUNNER_TUNNEL_TOKEN_HEADER,
)
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.ask_only_mcp import PI_ASK_MCP_PATH_SUFFIX
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.runtime.policies.builder import pi_ask_path_required_policies
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
    effective_admin,
    local_single_user_enabled,
)
from omnigent.server.bundles import (
    bundle_location,
    bundle_without_tool_groups,
    redacted_agent_bundle,
    validate_agent_bundle,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.mcp_validation import validate_tool_call
from omnigent.server.permissions import (
    check_session_access,
    session_memory_owner_id,
    session_owner_id,
)
from omnigent.server.routes._auth_helpers import (
    can_mutate_session_agent as _can_mutate_session_agent,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._auth_helpers import require_access_and_level_sync
from omnigent.server.routes._auth_helpers import (
    require_agent_owner as _require_agent_owner,
)
from omnigent.server.routes._auth_helpers import (
    require_user as _require_user,
)
from omnigent.server.routes._content_type import (
    require_json_content_type,
)
from omnigent.server.routes._sessions.common import (
    _TURN_ACTOR_LABEL,
    _logger,
    get_server_runner_router,
    host_interactive_shells_for_request,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _build_actor,
    _handle_mcp_tools_list,
    _mcp_error_response,
    _mcp_ok_response,
)
from omnigent.server.routes._sessions.orchestration import (
    _handle_mcp_tools_call,
)
from omnigent.server.routes.sessions.routes_permissions import (
    _policy_description,
    _policy_type,
    _to_agent_object,
)
from omnigent.server.schemas import (
    AgentObject,
    MCPServerSummary,
    PolicySummary,
    SkillSummary,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import BoundedSessionOwner
from omnigent.stores.permission_store import PermissionStore

# Runner tools that read the server as the session owner for any caller-named target. Add new
# tools of that kind here so non-owner callers are scoped.
OWNER_CREDENTIALED_TOOL_NAMES = frozenset(
    {
        "sys_session_list",
        "sys_session_get_history",
        "sys_session_get_info",
        "sys_session_share",
        "sys_agent_get",
        "sys_agent_list",
        "sys_project_list",
    }
)
_SESSION_LIST_TOOL = "sys_session_list"
# Runs another tool in the background and delivers its result later, so the result can't be scoped.
_ASYNC_CALL_TOOL = "sys_call_async"
# The argument each session tool names its target with; get_info defaults to the calling session.
_TARGET_SESSION_ARGUMENTS = {
    "sys_session_get_info": "session_id",
    "sys_session_get_history": "conversation_id",
}
# Bounds the access checks one filtered listing makes; the runner returns at most 100 session rows
# a page, plus the caller's named sub-agents.
_LIST_FILTER_MAX_SESSIONS = 200
# Most sessions one access check walks up a sub-agent's parents; a longer chain reads as unreadable.
_ACCESS_MAX_ANCESTORS = 32
# Most session rows one filtered listing loads across all its checks; sessions checked after the
# budget is spent read as unreadable.
_LIST_FILTER_MAX_SESSION_READS = 2 * _LIST_FILTER_MAX_SESSIONS
# Most bytes of a sys_session_list result the filter parses, streamed or not; the runner bounds
# its discovery output to 100,000 characters, which JSON escaping can grow. A larger result is
# refused before it is parsed.
_LIST_FILTER_MAX_RESULT_BYTES = 400_000
# Opt-in switch for scoping those tools; unset or any other value keeps the earlier behavior.
MCP_PROXY_OWNER_TOOLS_OWNER_ONLY_ENV = "OMNIGENT_MCP_PROXY_OWNER_TOOLS_OWNER_ONLY"


def mcp_proxy_owner_tools_owner_only() -> bool:
    """Whether non-owner calls of :data:`OWNER_CREDENTIALED_TOOL_NAMES` are scoped (default off)."""
    return os.environ.get(MCP_PROXY_OWNER_TOOLS_OWNER_ONLY_ENV, "").strip() == "1"


class _KnownAdminStatus:
    """A permission store that answers one principal's admin status from a value read once.

    Every access check asks the store whether its principal is an admin; one request's checks
    for the same initiator reuse a single read instead of repeating it per session.
    """

    def __init__(self, store: PermissionStore, user_id: str, is_admin: bool) -> None:
        self._store = store
        self._user_id = user_id
        self._is_admin = is_admin

    def is_admin(self, user_id: str) -> bool:
        """Return the stored answer for the initiator; ask the store for anyone else."""
        if user_id == self._user_id:
            return self._is_admin
        return self._store.is_admin(user_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


def _initiator_permissions(
    initiator: str, permission_store: PermissionStore
) -> PermissionStore | None:
    """Read the initiator's admin status once; ``None`` when the initiator is an admin.

    An admin reads every session, so their calls are not scoped. A principal the permission
    store can't resolve (``INVALID_INPUT``) is not an admin.
    """
    try:
        is_admin = permission_store.is_admin(initiator)
    except OmnigentError as error:
        if error.code != ErrorCode.INVALID_INPUT:
            raise
        is_admin = False
    if effective_admin(is_admin):
        return None
    return cast(PermissionStore, _KnownAdminStatus(permission_store, initiator, is_admin))


def _initiator_has_access(
    initiator: str,
    conversation_id: str,
    level: int,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    *,
    conversation: Conversation | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> bool:
    """:func:`check_session_access`, where a principal the permission store can't resolve has no access.

    A turn's recorded actor may have left the workspace since, and a permission store may raise
    ``INVALID_INPUT`` for a principal it doesn't know. Session rows load without labels, and a
    parent walk longer than :data:`_ACCESS_MAX_ANCESTORS` sessions denies access.
    """
    try:
        return check_session_access(
            initiator,
            conversation_id,
            level,
            permission_store,
            conversation_store,
            conversation=conversation,
            label_keys=(),
            ancestry=ancestry,
            max_ancestors=_ACCESS_MAX_ANCESTORS,
        )
    except OmnigentError as error:
        if error.code != ErrorCode.INVALID_INPUT:
            raise
        return False


def _owner_tool_refusal(
    tool_name: str,
    arguments: dict[str, Any],
    session_id: str,
    initiator: str,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    *,
    conversation: Conversation | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> str | None:
    """Return why a non-owner's owner-credentialed call is refused, or ``None`` when it may run.

    *conversation* is the calling session's row and *ancestry* the rows the request loaded.
    """
    if tool_name == _ASYNC_CALL_TOOL:
        target_tool = arguments.get("tool")
        if isinstance(target_tool, str) and (
            target_tool.rsplit("__", 1)[-1] in OWNER_CREDENTIALED_TOOL_NAMES
        ):
            return "its initiator is not an owner of the session"
        return None
    if tool_name == _SESSION_LIST_TOOL:
        return None
    argument = _TARGET_SESSION_ARGUMENTS.get(tool_name)
    if argument is None:
        return "its initiator is not an owner of the session"
    target = arguments.get(argument, session_id if tool_name == "sys_session_get_info" else None)
    if not isinstance(target, str) or not _initiator_has_access(
        initiator,
        target,
        LEVEL_READ,
        permission_store,
        conversation_store,
        conversation=conversation if target == session_id else None,
        ancestry=ancestry,
    ):
        return "its initiator cannot read the session it names"
    return None


class _OwnerToolScope:
    """Decides one owner-credentialed ``tools/call`` for the actor it runs as.

    The handler calls :meth:`check` with the arguments and actor the call runs with, after
    policy and approval, so the latest check sets :attr:`listing_reader`. Admin status,
    ownership and verdicts are read once per request and initiator.
    """

    def __init__(
        self,
        tool_name: str,
        session_id: str,
        conversation: Conversation | None,
        ancestry: dict[str, Conversation | None],
        permission_store: PermissionStore,
        conversation_store: ConversationStore,
    ) -> None:
        self._tool_name = tool_name
        self._session_id = session_id
        self._conversation = conversation
        self._ancestry = ancestry
        self._permission_store = permission_store
        self._conversation_store = conversation_store
        self._non_owner_permissions: dict[str, PermissionStore | None] = {}
        self._verdicts: dict[tuple[str, str], str | None] = {}
        # The initiator whose sys_session_list result is filtered, and their permission view.
        self.listing_reader: tuple[str, PermissionStore] | None = None

    def _permissions_if_not_owner(self, initiator: str) -> PermissionStore | None:
        """The initiator's permission view when they are a non-admin non-owner, else ``None``."""
        if initiator not in self._non_owner_permissions:
            permissions = _initiator_permissions(initiator, self._permission_store)
            if permissions is not None and _initiator_has_access(
                initiator,
                self._session_id,
                LEVEL_OWNER,
                permissions,
                self._conversation_store,
                conversation=self._conversation,
                ancestry=self._ancestry,
            ):
                permissions = None
            self._non_owner_permissions[initiator] = permissions
        return self._non_owner_permissions[initiator]

    def _decide(self, arguments: dict[str, Any], initiator: str) -> str | None:
        permissions = self._permissions_if_not_owner(initiator)
        if permissions is None:
            self.listing_reader = None
            return None
        key = (initiator, json.dumps(arguments, sort_keys=True, default=str))
        if key not in self._verdicts:
            self._verdicts[key] = _owner_tool_refusal(
                self._tool_name,
                arguments,
                self._session_id,
                initiator,
                permissions,
                self._conversation_store,
                conversation=self._conversation,
                ancestry=self._ancestry,
            )
        refusal = self._verdicts[key]
        self.listing_reader = (initiator, permissions) if refusal is None else None
        return refusal

    async def check(self, arguments: dict[str, Any], actor: dict[str, str] | None) -> str | None:
        """Return a refusal message for *actor*'s call with *arguments*, or ``None`` to run it.

        An actor without ``run_as`` means no authenticated user (auth off): nothing is scoped.
        """
        initiator = (actor or {}).get("run_as")
        if initiator is None:
            self.listing_reader = None
            return None
        refusal = await asyncio.to_thread(self._decide, arguments, initiator)
        if refusal is None:
            return None
        _logger.info("Refusing %s on session %s: %s", self._tool_name, self._session_id, refusal)
        return (
            f"{self._tool_name} reads the session owner's sessions, agents and projects, "
            "so only an owner of this session, or a reader of the session it names, can run it."
        )


def _cursor_session_positions(cursor: object) -> list[str] | None:
    """The positions a ``sys_session_list`` continuation cursor resumes after.

    The runner's cursor is URL-safe base64 of JSON whose ``sections`` map each section to
    ``[tag, position]``. Returns ``None`` when the cursor can't be read that way.
    """
    if not isinstance(cursor, str) or not cursor:
        return None
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        sections = json.loads(raw.decode("utf-8"))["sections"]
        positions = []
        for value in sections.values():
            _tag, position = value
            if position is not None:
                if not isinstance(position, str):
                    return None
                positions.append(position)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return positions


def _readable_sessions_only(
    rpc_id: int | str | None,
    body: bytes,
    initiator: str,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
) -> Response | None:
    """Keep only the sessions *initiator* can read in a ``sys_session_list`` result.

    Returns ``None`` when *body* passes unchanged: an error, or a request for input such as an
    approval, which carries no listing. A result of any other shape, or one naming more than
    :data:`_LIST_FILTER_MAX_SESSIONS` sessions, is refused, so an unexpected result fails
    closed. A continuation cursor is kept only when every position it resumes after is a
    session the initiator can read.
    """
    try:
        data = json.loads(body)
    except ValueError:
        return _mcp_error_response(rpc_id, -32000, "sys_session_list result is unreadable")
    if not isinstance(data, dict):
        return _mcp_error_response(rpc_id, -32000, "sys_session_list result is unreadable")
    if "error" in data:
        return None
    result = data.get("result")
    if isinstance(result, dict) and result.get("resultType") == "input_required":
        return None
    try:
        content = data["result"]["content"]
        if len(content) != 1 or content[0].get("type") != "text":
            raise ValueError("unexpected content")
        listing = json.loads(content[0]["text"])
        if not isinstance(listing, dict):
            raise ValueError("unexpected listing")
        # Global rows name their session by session_id; sub-agent rows by conversation_id.
        sections = {"sessions": "session_id", "sub_agents": "conversation_id"}
        named = list(
            dict.fromkeys(
                row.get(key)
                for section, key in sections.items()
                for row in listing.get(section) or []
                if isinstance(row, dict)
            )
        )
        if len(named) > _LIST_FILTER_MAX_SESSIONS:
            return _mcp_error_response(
                rpc_id,
                -32000,
                "sys_session_list result names too many sessions; pass a smaller limit",
            )
        page = listing.get("page")
        cursor = page.get("next_cursor") if isinstance(page, dict) else None
        cursor_positions = _cursor_session_positions(cursor) if cursor is not None else []
        ancestry: dict[str, Conversation | None] = {}

        def readable(conversation_id: object) -> bool:
            return (
                isinstance(conversation_id, str)
                and len(ancestry) < _LIST_FILTER_MAX_SESSION_READS
                and _initiator_has_access(
                    initiator,
                    conversation_id,
                    LEVEL_READ,
                    permission_store,
                    conversation_store,
                    ancestry=ancestry,
                )
            )

        readable_ids = {conversation_id for conversation_id in named if readable(conversation_id)}
        for section, key in sections.items():
            if section not in listing:
                continue
            listing[section] = [
                row
                for row in listing[section]
                if isinstance(row, dict) and row.get(key) in readable_ids
            ]
        if (
            isinstance(page, dict)
            and cursor is not None
            and (
                cursor_positions is None
                or not all(
                    position in readable_ids or readable(position) for position in cursor_positions
                )
            )
        ):
            # The cursor carries the session ids it resumes after.
            page.pop("next_cursor", None)
        content[0]["text"] = json.dumps(listing)
    except (KeyError, TypeError, ValueError, AttributeError):
        return _mcp_error_response(rpc_id, -32000, "sys_session_list result is unreadable")
    return _mcp_ok_response(rpc_id, data["result"])


async def _response_body(response: Response) -> bytes | None:
    """The bytes of *response*, reading at most :data:`_LIST_FILTER_MAX_RESULT_BYTES`.

    Returns ``None`` when the body, streamed or not, is larger than that.
    """
    if not isinstance(response, StreamingResponse):
        body = bytes(response.body)
        return body if len(body) <= _LIST_FILTER_MAX_RESULT_BYTES else None
    chunks: list[bytes] = []
    size = 0
    iterator = response.body_iterator
    try:
        async for chunk in iterator:
            data = chunk.encode() if isinstance(chunk, str) else bytes(chunk)
            size += len(data)
            if size > _LIST_FILTER_MAX_RESULT_BYTES:
                return None
            chunks.append(data)
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()
    return b"".join(chunks)


async def _filtered_session_listing(
    rpc_id: int | str | None,
    response: Response,
    initiator: str,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
) -> Response:
    """Apply :func:`_readable_sessions_only` to a ``sys_session_list`` response."""
    body = await _response_body(response)
    if body is None:
        return _mcp_error_response(
            rpc_id, -32000, "sys_session_list result is too large; pass a smaller limit"
        )
    filtered = await asyncio.to_thread(
        _readable_sessions_only, rpc_id, body, initiator, permission_store, conversation_store
    )
    if filtered is not None:
        return filtered
    if isinstance(response, StreamingResponse):
        return Response(content=body, media_type=response.media_type)
    return response


# User-Agent products of Omnigent clients that read bundles as written (see agent/contents).
_SELF_NAMED_CLIENTS = ("omnigent-cli/", "omnigent-runner/", "omnigent-harness/")


def _tool_download_reads_verbatim(
    executing_id: str,
    user_id: str | None,
    session_id: str,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    target: Conversation,
) -> bool:
    """
    Return whether a sys_agent_download may read the bundle verbatim.

    The conversation named by the header must be reachable by the caller,
    so the header cannot borrow another session's actor. The actor who started
    that conversation's turn must be the caller or an owner of the requested
    session. Turns without a recorded actor are the owner's own. An unknown
    conversation is redacted.

    :param executing_id: Conversation whose turn runs the download, from the header.
    :param user_id: Authenticated caller.
    :param session_id: Session whose bundle is requested.
    :param permission_store: Permission store for access checks.
    :param conversation_store: Conversation store for access checks.
    :param target: The requested session's conversation.
    :returns: ``True`` to serve the bundle unredacted.
    """
    if executing_id == session_id:
        executing: Conversation | None = target
    else:
        try:
            executing = conversation_store.get_conversation(executing_id) if executing_id else None
        except Exception:
            executing = None
    if executing is None or not check_session_access(
        user_id,
        executing.id,
        LEVEL_READ,
        permission_store,
        conversation_store,
        conversation=executing,
    ):
        _logger.info(
            "Redacting sys_agent_download of %s: its conversation %r is unknown or unreachable",
            session_id,
            executing_id,
        )
        return False
    turn_actor = (executing.labels or {}).get(_TURN_ACTOR_LABEL)
    if not isinstance(turn_actor, str) or not turn_actor or turn_actor == user_id:
        return True
    if check_session_access(
        turn_actor,
        session_id,
        LEVEL_OWNER,
        permission_store,
        conversation_store,
        conversation=target,
    ):
        return True
    _logger.info(
        "Redacting sys_agent_download of %s: the turn in %s was started by a non-owner",
        session_id,
        executing.id,
    )
    return False


async def _factory_tools_on(
    request: Request, conv: Conversation, session_owner: Callable[[], Awaitable[str | None]]
) -> bool:
    """Whether to serve Factory tools to *conv*. Without registered tools it runs nothing."""
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.has_tool_providers():
        return False
    try:
        owner = await session_owner()
        return await asyncio.to_thread(factory.session_active, conv, owner)
    except Exception:
        _logger.warning("Factory gate check failed for session %s", conv.id, exc_info=True)
        return False


def register_agent_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    artifact_store: ArtifactStore | None = None,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_cache: AgentCache | None = None,
    host_registry: HostRegistry | None = None,
) -> None:
    """Register the agent sub-resource routes on router."""
    # ``AgentCache.replace`` swaps an agent's extracted directory and asks its
    # callers to coordinate. It runs in a worker thread, so keep replacements
    # one at a time, as they were on the event loop.
    replace_lock = asyncio.Lock()

    @router.get("/sessions/{session_id}/agent")
    async def get_session_agent(
        request: Request,
        session_id: str,
    ) -> AgentObject:
        """
        Return the :class:`AgentObject` for the session's bound agent.

        Replaces the standalone ``GET /api/agents/{id}`` endpoint by
        resolving the agent through the session's ``agent_id`` foreign
        key. The caller only needs to know the session id.

        :param request: The incoming FastAPI request.
        :param session_id: Session identifier, e.g.
            ``"conv_abc123"``.
        :returns: The bound agent's :class:`AgentObject`.
        :raises OmnigentError: If the session or agent is not found.
        """
        user_id = _require_user(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise OmnigentError(
                    f"Session not found: {session_id!r}",
                    code=ErrorCode.NOT_FOUND,
                )
        if conv.agent_id is None:
            raise OmnigentError(
                "Session has no agent binding",
                code=ErrorCode.INTERNAL_ERROR,
            )
        agent = await asyncio.to_thread(agent_store.get, conv.agent_id)
        if agent is None:
            raise OmnigentError(SESSION_AGENT_MISSING_MESSAGE, code=ErrorCode.NOT_FOUND)
        mcp_servers_editable = await asyncio.to_thread(
            _can_mutate_session_agent,
            user_id,
            session_id,
            agent,
            permission_store,
            conversation_store,
            conversation=conv,
        )
        terminals_override = None
        if (
            conv.host_id is not None
            and host_registry is not None
            and native_coding_agent_for_agent_name(agent.name) is not None
        ):
            # A host on another replica is detected from the host store, a DB read.
            normalized = await asyncio.to_thread(
                host_interactive_shells_for_request,
                conv.host_id,
                host_registry=host_registry,
                runner_router=runner_router or get_server_runner_router(),
            )
            terminals_override = normalized or None
        # On a cache miss the spec load reads the bundle from the artifact store.
        result = await asyncio.to_thread(
            _to_agent_object,
            agent,
            agent_cache,
            terminals_override=terminals_override,
            mcp_servers_editable=mcp_servers_editable,
            mcp_selection=conv.labels,
        )
        result.mcp_registry_editable = not conv.sub_agent_name and (
            mcp_servers_editable
            or permission_store is None
            or await asyncio.to_thread(
                check_session_access,
                user_id,
                session_id,
                LEVEL_OWNER,
                permission_store,
                conversation_store,
                conversation=conv,
            )
        )
        return result

    @router.get(
        "/sessions/{session_id}/agent/contents",
        response_class=Response,
        responses={
            200: {"content": {"application/gzip": {}}},
            404: {"description": "Session or agent not found"},
        },
    )
    async def get_session_agent_contents(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Download the ``.tar.gz`` agent bundle for the session's bound agent.
        READ-only callers receive a minimal redacted bundle.

        Replaces ``GET /api/agents/{id}/contents``. Runners call this
        on cache miss to fetch the spec + bundled files.

        :param request: The incoming FastAPI request.
        :param session_id: Session identifier, e.g.
            ``"conv_abc123"``.
        :returns: Bundle bytes as ``application/gzip``.
        :raises OmnigentError: If the session, agent, or bundle is
            not found.
        """

        def _read_for_user(user_id: str | None) -> tuple[Conversation, bool, Agent | None]:
            # One worker hop and one pool checkout: the access check, the edit
            # check that decides redaction, the session row and its agent.
            with shared_read_scope():
                access = require_access_and_level_sync(
                    user_id, session_id, LEVEL_READ, permission_store, conversation_store
                )
                conv = access.conversation
                # The bundle can carry its author's credentials, so only EDIT
                # callers get it verbatim; READ views elsewhere mask them too.
                redacted = permission_store is not None and not check_session_access(
                    user_id,
                    session_id,
                    LEVEL_EDIT,
                    permission_store,
                    conversation_store,
                    conversation=conv,
                )
                conv = conv or conversation_store.get_conversation(session_id)
                if conv is None:
                    raise OmnigentError(
                        f"Session not found: {session_id!r}",
                        code=ErrorCode.NOT_FOUND,
                    )
                # The runner authenticates as the session owner, so a collaborator's
                # sys_agent_download must not get the owner's unredacted bundle.
                executing_id = request.headers.get(AGENT_DOWNLOAD_TOOL_HEADER)
                if not redacted and permission_store is not None and executing_id is not None:
                    redacted = not _tool_download_reads_verbatim(
                        executing_id,
                        user_id,
                        session_id,
                        permission_store,
                        conversation_store,
                        conv,
                    )
                agent = agent_store.get(conv.agent_id) if conv.agent_id is not None else None
                return conv, redacted, agent

        managed_token = request.headers.get(MANAGED_HOST_TOKEN_HEADER)
        redacted = False
        if managed_token:
            # A sandbox host can read only bundles for sessions bound to it.
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            host_store = getattr(request.app.state, "host_store", None)
            managed = None
            if conv is not None and conv.host_id is not None and host_store is not None:
                managed = await asyncio.to_thread(
                    host_store.resolve_launch_token, conv.host_id, managed_token
                )
            if conv is None or managed is None:
                raise HTTPException(status_code=401, detail="unauthenticated host")
            agent = (
                await asyncio.to_thread(agent_store.get, conv.agent_id)
                if conv.agent_id is not None
                else None
            )
        else:
            conv, redacted, agent = await asyncio.to_thread(
                _read_for_user, _require_user(request, auth_provider)
            )
        if conv.agent_id is None:
            raise OmnigentError(
                "Session has no agent binding",
                code=ErrorCode.INTERNAL_ERROR,
            )
        if agent is None:
            raise OmnigentError(SESSION_AGENT_MISSING_MESSAGE, code=ErrorCode.NOT_FOUND)
        if artifact_store is None:
            raise OmnigentError(
                "Artifact store not configured",
                code=ErrorCode.INTERNAL_ERROR,
            )
        bundle_bytes = await asyncio.to_thread(artifact_store.get, agent.bundle_location)
        if bundle_bytes is None:
            raise OmnigentError(
                "Agent bundle not found in artifact store",
                code=ErrorCode.INTERNAL_ERROR,
            )
        if role_requires_approval(conv.labels):
            from omnigent.factory.agent_rules import require_cached_agent_keeps_approval

            await asyncio.to_thread(
                require_cached_agent_keeps_approval,
                agent_cache,
                agent,
                "This identity",
                sub_agent_name=conv.sub_agent_name,
                harness_override=conv.harness_override,
            )
        if redacted:
            bundle_bytes = await asyncio.to_thread(
                redacted_agent_bundle,
                agent.name,
                bundle_bytes,
                operator_authored=agent.operator_authored,
            )
        # Strip unknown tool groups only for legacy spec readers (a runner loading the spec, or
        # a host reading its skills); preserve original bundles for exports.
        runner_spec_fetch = request.headers.get(MCP_SELECTION_HEADER) == "1"
        host_skill_read = (
            request.headers.get("Origin") == OMNIGENT_INTERNAL_WS_ORIGIN
            and RUNNER_TUNNEL_TOKEN_HEADER not in request.headers
            and not request.headers.get("User-Agent", "").startswith(_SELF_NAMED_CLIENTS)
        )
        accepted = {
            group.strip()
            for group in request.headers.get(ACCEPTED_TOOL_GROUPS_HEADER, "").split(",")
        }
        unknown_groups = NEGOTIATED_TOOL_GROUPS - accepted
        if (runner_spec_fetch or host_skill_read) and unknown_groups:
            bundle_bytes = await asyncio.to_thread(
                bundle_without_tool_groups, bundle_bytes, frozenset(unknown_groups)
            )
        memory_available = getattr(request.app.state, "memory_available", None)
        memory_on = memory_available is not None and memory_available()
        memory_backend_on = memory_on
        settings_store = getattr(request.app.state, "user_settings_store", None)
        owner_lookup: list[str | None] = []
        memory_owner_lookup: list[BoundedSessionOwner] = []

        async def session_owner() -> str | None:
            if not owner_lookup:
                bounded_owner = None
                if memory_on and settings_store is not None and permission_store is not None:
                    if not memory_owner_lookup:
                        try:
                            memory_owner_lookup.append(
                                await asyncio.to_thread(
                                    session_memory_owner_id, conversation_store, conv
                                )
                            )
                        except Exception:
                            _logger.warning(
                                "Bounded memory owner lookup failed for session %s",
                                session_id,
                                exc_info=True,
                            )
                            memory_owner_lookup.append(
                                BoundedSessionOwner(user_id=None, complete=False)
                            )
                    if memory_owner_lookup:
                        bounded_owner = memory_owner_lookup[0]
                owner = (
                    bounded_owner.user_id
                    if bounded_owner is not None
                    and bounded_owner.complete
                    and bounded_owner.user_id is not None
                    else await asyncio.to_thread(
                        session_owner_id, conversation_store, permission_store, conv
                    )
                )
                owner_lookup.append(owner)
            return owner_lookup[0]

        selection_headers = {}
        if request.headers.get(MCP_SELECTION_HEADER) == "1":
            # Only the server selects the Factory service, for a session whose gate is open.
            selection = {
                key: value
                for key, value in conv.labels.items()
                if key.startswith(MCP_SELECTION_PREFIX) and key != FACTORY_MCP_SELECTION
            }
            if await _factory_tools_on(request, conv, session_owner):
                selection[FACTORY_MCP_SELECTION] = "1"
            selection_headers[MCP_SELECTION_HEADER] = json.dumps(selection)
        automations_available = getattr(request.app.state, "automations_available", None)
        if automations_available is not None:
            selection_headers[AUTOMATIONS_HEADER] = "1" if automations_available() else "0"
        inbox_enabled_for = getattr(request.app.state, "inbox_items_enabled_for", None)
        if inbox_enabled_for is not None:
            # Evaluate the caller's deployment gate for the root owner's Inbox;
            # a failing check turns the Inbox tools off.
            try:
                owner = (
                    await session_owner() if permission_store is not None else RESERVED_USER_LOCAL
                )
                inbox_on = owner is not None and await asyncio.to_thread(inbox_enabled_for, owner)
            except Exception:
                _logger.warning(
                    "Inbox settings check failed for session %s; offering no Inbox tools",
                    session_id,
                    exc_info=True,
                )
                inbox_on = False
            selection_headers[USER_INBOX_HEADER] = "1" if inbox_on else "0"
        spaces_available = getattr(request.app.state, "spaces_available", None)
        selection_headers[SPACES_HEADER] = (
            "1" if spaces_available is not None and spaces_available() else "0"
        )
        memory_opted_out = False
        preference_on = False
        if memory_on and settings_store is not None:
            try:
                preference_on = True
                if permission_store is not None:
                    if not memory_owner_lookup:
                        memory_owner_lookup.append(
                            await asyncio.to_thread(
                                session_memory_owner_id, conversation_store, conv
                            )
                        )
                    bounded_owner = memory_owner_lookup[0]
                    if not bounded_owner.complete or bounded_owner.user_id is None:
                        memory_opted_out = True
                    else:
                        memory_opted_out = not await asyncio.to_thread(
                            settings_store.get_managed_memory_enabled,
                            user_id=bounded_owner.user_id,
                        )
                else:
                    memory_opted_out = not await asyncio.to_thread(
                        settings_store.get_managed_memory_enabled, user_id=None
                    )
            except Exception:
                _logger.warning(
                    "Memory preference check failed for session %s; disabling memory",
                    session_id,
                    exc_info=True,
                )
                # Do not fall back to native memory when the user's choice is unknown.
                memory_opted_out = True
            memory_on = not memory_opted_out
        selection_headers[MEMORY_OPT_OUT_HEADER] = "1" if memory_opted_out else "0"
        selection_headers[MEMORY_PREFERENCE_HEADER] = "1" if preference_on else "0"
        selection_headers[MEMORY_HEADER] = "1" if memory_on else "0"
        memory_search_available = getattr(request.app.state, "memory_search_available", None)
        selection_headers[MEMORY_SEARCH_HEADER] = (
            "1"
            if memory_backend_on
            and memory_search_available is not None
            and memory_search_available()
            else "0"
        )
        return Response(
            content=bundle_bytes,
            media_type="application/gzip",
            headers={
                "Cache-Control": "no-store",
                "X-Agent-Bundle-Redacted": "true" if redacted else "false",
                **selection_headers,
                "X-Agent-Id": agent.id,
                "X-Agent-Version": str(agent.version),
                "X-Agent-Name": agent.name,
                # Provenance for the runner's env-expansion decision:
                # user agents are tenant input and must NOT have ${VAR}
                # expanded against the runner process env; only server
                # agents may. The runner fails safe (treats a
                # missing header as session-scoped → no expansion).
                "X-Agent-Session-Scoped": "false" if agent.operator_authored else "true",
                # Handler authority for the runner: the server's configured policy modules,
                # and whether this is a local single-user server (the runner skips the check).
                POLICY_MODULES_HEADER: json.dumps(
                    getattr(request.app.state, "policy_modules", [])
                ),
                LOCAL_SINGLE_USER_HEADER: "1" if local_single_user_enabled() else "0",
            },
        )

    @router.put(
        "/sessions/{session_id}/agent",
    )
    async def update_session_agent(
        request: Request,
        session_id: str,
        bundle: Annotated[UploadFile, File(...)],
    ) -> AgentObject:
        """
        Replace the session's agent bundle with a new upload.

        Validates the new bundle, checks that the spec name matches
        the existing agent, stores the bundle under a
        content-addressed key, updates the agent row, and warm-swaps
        the cache. Idempotent when the bundle content is unchanged.
        Requires session-owner permission because a bundle can replace MCP servers.

        :param request: The incoming FastAPI request.
        :param session_id: Session identifier, e.g.
            ``"conv_abc123"``.
        :param bundle: Uploaded ``.tar.gz`` agent bundle file.
        :returns: The updated :class:`AgentObject`.
        :raises OmnigentError: If the session or agent is not found,
            the bundle is invalid, or the spec name doesn't match.
        """
        user_id = _require_user(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise OmnigentError(
                    f"Session not found: {session_id!r}",
                    code=ErrorCode.NOT_FOUND,
                )
        if conv.agent_id is None:
            raise OmnigentError(
                "Session has no agent binding",
                code=ErrorCode.INTERNAL_ERROR,
            )
        agent = await asyncio.to_thread(agent_store.get, conv.agent_id)
        if agent is None:
            raise OmnigentError(SESSION_AGENT_MISSING_MESSAGE, code=ErrorCode.NOT_FOUND)

        # Shared/template agents are read-only here;
        # mirrors the guard in session_mcp_servers._editable_agent.
        if agent.session_id is None:
            raise OmnigentError(
                "Built-in agents are read-only through this endpoint.",
                code=ErrorCode.INVALID_INPUT,
            )

        # Owner-only: a session-scoped agent's bundle runs with runner
        # authority, so a LEVEL_EDIT grant on the session (shared editors,
        # reused-agent sessions) is not enough — only the creating user or an
        # admin may replace it.
        await asyncio.to_thread(_require_agent_owner, user_id, agent, permission_store)

        # A session-scoped agent row can be bound into several sessions, so
        # replacing its bundle through a session that does not own the row
        # needs EDIT on the owning session; READ there must not be enough to
        # overwrite another user's private agent.
        if agent.session_id != session_id:
            await _require_access(
                user_id,
                agent.session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
            )

        bundle_bytes = await bundle.read()
        # Run bundle validation (tar extraction + spec parse, both
        # blocking) off the event loop -- mirrors the POST
        # /sessions/bundled path. A malicious bundle that blocks here
        # must not hang the entire server loop. The
        # policy-handler allowlist is enforced only on a
        # shared / multi-user server; a trusted single-user/local server
        # keeps supporting custom handlers (see _create_session_from_bundle).
        spec = await asyncio.to_thread(
            validate_agent_bundle,
            bundle_bytes,
            enforce_handler_allowlist=True,
            validate_policy_params=True,
        )
        if spec.name is None:
            raise OmnigentError("spec missing name", code=ErrorCode.INVALID_INPUT)

        if spec.name != agent.name:
            raise OmnigentError(
                f"spec name '{spec.name}' does not match agent "
                f"name '{agent.name}'; name is immutable",
                code=ErrorCode.INVALID_INPUT,
            )

        if role_requires_approval(conv.labels):
            from omnigent.factory.agent_rules import require_spec_keeps_approval

            require_spec_keeps_approval(
                spec,
                "This identity",
                sub_agent_name=conv.sub_agent_name,
                harness_override=conv.harness_override,
            )

        from omnigent.runner.routing import routing_host_id
        from omnigent.server.runtime_compatibility import (
            registry_services,
            require_runtime_support,
            uses_tcp_egress,
        )

        routed_host_id = await asyncio.to_thread(routing_host_id, conv, conversation_store)
        # The wrong-replica check reads the host store; keep it off the event loop.
        await asyncio.to_thread(
            require_runtime_support,
            registry_services(selected_mcp_spec(spec, conv.labels)),
            tcp_egress_required=uses_tcp_egress(spec),
            host_id=routed_host_id,
            runner_id=conv.runner_id,
            host_registry=getattr(request.app.state, "host_registry", None),
            tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            runner_router=runner_router,
        )
        new_loc = bundle_location(agent.id, bundle_bytes)

        # Idempotency: same bundle content = no-op
        if new_loc == agent.bundle_location:
            return await asyncio.to_thread(
                _to_agent_object,
                agent,
                agent_cache,
                mcp_servers_editable=True,
                mcp_selection=conv.labels,
                mcp_registry_editable=not conv.sub_agent_name,
            )

        if artifact_store is None:
            raise OmnigentError(
                "Artifact store not configured",
                code=ErrorCode.INTERNAL_ERROR,
            )
        await asyncio.to_thread(artifact_store.put, new_loc, bundle_bytes)
        if agent_store.supports_config_edit:
            updated = await asyncio.to_thread(
                agent_store.update, agent.id, new_loc, user_id, description=spec.description
            )
        else:
            updated = await asyncio.to_thread(agent_store.update, agent.id, new_loc, user_id)
        if updated is None:
            raise OmnigentError(
                f"Agent not found: {agent.id!r}",
                code=ErrorCode.NOT_FOUND,
            )

        if agent_cache is not None:
            # Only server agents may expand ${VAR} against the server env;
            # user agents are tenant input. The swap re-extracts the whole
            # bundle and deletes the old one, so it runs off the loop; a
            # cancelled request still waits for it, leaving the cache in step
            # with the stored bundle.
            async with replace_lock:
                await to_thread_joined(
                    agent_cache.replace,
                    agent.id,
                    new_loc,
                    bundle_bytes,
                    expand_env=agent.operator_authored,
                )

        return await asyncio.to_thread(
            _to_agent_object,
            updated,
            agent_cache,
            mcp_servers_editable=True,
            mcp_selection=conv.labels,
            mcp_registry_editable=not conv.sub_agent_name,
        )

    # ── POST /sessions/{session_id}/mcp ──────────────────────────────────
    # MCP Streamable HTTP proxy endpoint. Only registered when a
    # ``runner_router`` is injected; returns 503 otherwise so test
    # setups that don't wire a runner skip the endpoint cleanly.

    async def _proxy_mcp(session_id: str, request: Request, *, pi_ask: bool) -> Response:
        """
        Answer one MCP JSON-RPC request for *session_id*, as :func:`mcp_proxy` documents.

        :param session_id: Session whose agent's MCP servers to proxy, e.g. ``"conv_abc123"``.
        :param request: The incoming FastAPI request.
        :param pi_ask: Whether this is Pi's ask-only path, which runs only
            :data:`PI_NATIVE_ASK_ONLY_PATH_TOOLS`, and only once the engine holds their guards.
        :returns: A ``application/json`` JSON-RPC 2.0 response.
        """
        if runner_router is None:
            raise HTTPException(
                status_code=503,
                detail="MCP proxy requires a runner_router; none configured on this server",
            )

        user_id = _require_user(request, auth_provider)
        ancestry: dict[str, Conversation | None] = {}
        await _require_access(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
            ancestry=ancestry,
        )

        # Parse JSON-RPC body. Return a parse-error response (not HTTP
        # 400) on failure — JSON-RPC errors travel in the body.
        try:
            body = await request.json()
        except Exception:
            return _mcp_error_response(None, -32700, "Parse error: invalid JSON")

        if not isinstance(body, dict):
            return _mcp_error_response(None, -32600, "Invalid Request: expected JSON object")

        rpc_id: int | str | None = body.get("id")
        method: str = body.get("method") or ""
        params: dict[str, Any] = body.get("params") or {}
        if pi_ask:
            if method != "tools/call":
                return _mcp_error_response(rpc_id, -32601, "Pi's ask mode doesn't ask here")
            if not isinstance(params, dict):
                return _mcp_error_response(rpc_id, -32602, "Expected object params")
            invalid = validate_tool_call(params, rpc_id)
            if invalid is not None:
                return invalid
            if params["name"] not in PI_NATIVE_ASK_ONLY_PATH_TOOLS:
                return _mcp_error_response(rpc_id, -32601, "Pi's ask mode doesn't ask here")

        _logger.debug(
            "MCP proxy: session=%r method=%r rpc_id=%r",
            session_id,
            method,
            rpc_id,
        )

        if method == "initialize":
            # Minimal capability negotiation response. We declare
            # ``tools`` capability so MCP clients know to call
            # ``tools/list`` and ``tools/call``.
            return _mcp_ok_response(
                rpc_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "omnigent-mcp-proxy", "version": "1.0.0"},
                },
            )

        if method == "tools/list":
            response = await _handle_mcp_tools_list(
                rpc_id,
                session_id,
                runner_router,
            )
            registry = getattr(request.app.state, "mcp_registry", None)
            if registry is not None and not params.get("_omnigent_skip_registry"):
                import json

                from omnigent.server.registry_gateway import registry_tools, team_session
                from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session

                data = json.loads(bytes(response.body))
                if "error" in data:
                    return response
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if conv is not None and not conv.archived:
                    spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, agent_store)
                    if (
                        spec is not None
                        and any(c.transport == "registry" for c in spec.mcp_servers)
                        and not await team_session(request, conv, ancestry)
                    ):
                        extra = await registry_tools(
                            registry,
                            request,
                            spec,
                            user_id,
                        )
                        tools = data.get("result", {}).get("tools", [])
                        return _mcp_ok_response(rpc_id, {**data["result"], "tools": tools + extra})
            return response

        if method == "tools/call":
            from omnigent.server.mcp_identity import mcp_policy_actor
            from omnigent.tools.builtins.journal import JOURNAL_TOOLS
            from omnigent.tools.builtins.spaces import SPACE_TOOL_NAMES

            tool_name = params.get("name")
            if (
                isinstance(tool_name, str)
                and tool_name in {tool.name() for tool in JOURNAL_TOOLS}
                and not getattr(request.app.state, "feature_flags", FeatureFlags()).enabled(
                    Feature.WORKFLOWS
                )
            ):
                return _mcp_error_response(rpc_id, -32601, "Workflows are disabled on this server")
            if isinstance(tool_name, str) and tool_name in SPACE_TOOL_NAMES:
                spaces_available = getattr(request.app.state, "spaces_available", None)
                if spaces_available is None or not spaces_available():
                    return _mcp_error_response(
                        rpc_id, -32601, "Spaces are disabled on this server"
                    )

            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            actor = mcp_policy_actor(request, conv, user_id) if conv else _build_actor(user_id)
            scope = (
                _OwnerToolScope(
                    tool_name, session_id, conv, ancestry, permission_store, conversation_store
                )
                if isinstance(tool_name, str)
                and (tool_name in OWNER_CREDENTIALED_TOOL_NAMES or tool_name == _ASYNC_CALL_TOOL)
                and mcp_proxy_owner_tools_owner_only()
                and permission_store is not None
                else None
            )
            if scope is not None and params.get("requestState") is None:
                # A first call is checked before any approval prompt. A retry is checked only
                # inside the handler, as the reviewed actor it resumes.
                requested_arguments = params.get("arguments")
                refusal_message = await scope.check(
                    requested_arguments if isinstance(requested_arguments, dict) else {}, actor
                )
                if refusal_message is not None:
                    return _mcp_error_response(rpc_id, -32000, refusal_message)
            response = await _handle_mcp_tools_call(
                rpc_id,
                session_id,
                params,
                conversation_store,
                agent_store,
                runner_router,
                actor=actor,
                credential_user=user_id,
                request=request,
                ancestry=ancestry,
                authorized_caller=user_id,
                required_policies=pi_ask_path_required_policies(params["name"]) if pi_ask else (),
                authorize_call=scope.check if scope is not None else None,
            )
            listing_reader = scope.listing_reader if scope is not None else None
            if tool_name == _SESSION_LIST_TOOL and listing_reader is not None:
                initiator, initiator_permissions = listing_reader
                return await _filtered_session_listing(
                    rpc_id, response, initiator, initiator_permissions, conversation_store
                )
            return response

        return _mcp_error_response(rpc_id, -32601, f"Method not found: {method!r}")

    @router.post(
        "/sessions/{session_id}/mcp",
        # Internal MCP proxy — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,  # Returns a raw Response with application/json
        # CSRF hardening: the MCP Streamable HTTP contract already mandates
        # an application/json request body; enforce it so a cross-site
        # text/plain request can't drive JSON-RPC against this proxy.
        dependencies=[Depends(require_json_content_type)],
    )
    async def mcp_proxy(
        session_id: str,
        request: Request,
    ) -> Response:
        """
        MCP Streamable HTTP proxy endpoint.

        Implements the MCP JSON-RPC 2.0 protocol over HTTP.  The AP
        server owns policy enforcement (TOOL_CALL / TOOL_RESULT); the
        runner owns execution via ``POST /v1/sessions/{id}/mcp/execute``
        (reached through the WS tunnel the runner opened at startup).
        This split ensures:

        - Policy runs on the Omnigent server where the ConversationStore and
          label state live.
        - Stdio MCP subprocesses spawn on the runner's machine with the
          correct ``cwd``, environment, and installed tooling.

        Supported methods:

        - ``initialize`` — capability negotiation.
        - ``tools/list`` — list all tools; delegated to runner execute.
        - ``tools/call`` — policy eval on AP, execution on runner.

        :param session_id: Session whose agent's MCP servers to proxy,
            e.g. ``"conv_abc123"``.
        :param request: The incoming FastAPI request. Body must be a
            JSON-RPC 2.0 object.
        :returns: A ``application/json`` JSON-RPC 2.0 response.
        :raises HTTPException: 503 when no ``runner_router`` is configured.
        """
        return await _proxy_mcp(session_id, request, pi_ask=False)

    # Pi's ask mode calls the bridged tools it asks before here; an older server 404s.
    @router.post(
        f"/sessions/{{session_id}}/mcp{PI_ASK_MCP_PATH_SUFFIX}",
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def mcp_pi_ask_proxy(session_id: str, request: Request) -> Response:
        """
        Run a Pi ``ask`` session's bridged tool, refusing it unless the guard was checked.

        :param session_id: The Pi session, e.g. ``"conv_abc123"``.
        :param request: The incoming FastAPI request, a JSON-RPC ``tools/call``.
        :returns: A ``application/json`` JSON-RPC 2.0 response.
        """
        return await _proxy_mcp(session_id, request, pi_ask=True)
