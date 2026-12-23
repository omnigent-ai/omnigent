"""Verify which session and runner an agent's request comes from.

A runner marks the requests it sends for an agent's tools with its headers: the
session the agent runs in (``X-Omnigent-Orchestration-Source``) and the runner's
tunnel token. The headers alone prove nothing, so :func:`resolve_agent_origin`
checks them and reports only what verifies. Limits on what an agent may do build on
it; :func:`require_agent_origin` is the one that refuses unverified agent requests.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from fastapi import Request
from starlette.requests import HTTPConnection

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, bind_host_is_loopback
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.server.routes.runner_tunnel import _expected_runner_id_from_headers
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.conversation_store import Conversation
from omnigent.util.uuid import normalize_uuid

# A request that carries only a runner token is checked against at most this many of the
# runner's sessions.
MAX_RUNNER_SESSIONS = 50
# Rows read to find them: every sub-agent a session starts is bound to the same runner.
MAX_RUNNER_ROWS = 500


@dataclass(frozen=True)
class AgentOrigin:
    """What a request's runner headers verify.

    An agent's request that verifies nothing has no ``session_ids``. A limit on
    agents must then let it reach none of its person's sessions, never all of them.
    """

    #: Whether runner headers mark the request as an agent's.
    is_agent: bool
    #: The caller's sessions the request verifiably comes from.
    session_ids: frozenset[str] = frozenset()
    #: The runner those sessions are bound to; ``None`` until a session verifies.
    runner_id: str | None = None
    #: What a named source session lacked, e.g. ``"an owned source session"``.
    missing: str | None = None
    #: Whether the runner exceeded the lookup limit or a bound session's parent
    #: chain could not be resolved. No partial set of sessions is verified.
    overflow: bool = False
    #: The verified named source, including its level cap, reused by mutation guards.
    source: Conversation | None = field(default=None, compare=False, repr=False)


def is_agent_connection(connection: HTTPConnection) -> bool:
    """Whether a runner's headers mark the request as an agent's; reads no store."""
    return (
        ORCHESTRATION_SOURCE_HEADER in connection.headers
        or RUNNER_TUNNEL_TOKEN_HEADER in connection.headers
    )


def _parent_chain_is_unresolved(
    session: Conversation,
    conversation_store: ConversationStore,
    conversation_cache: dict[str, Conversation | None],
) -> bool:
    """Check whether ownership failed before reaching a root session.

    A chain that cannot be followed cannot prove whose session it is, even on a
    shared runner. Token-only calls must then verify nothing rather than guess.
    """
    seen: set[str] = set()
    # Use the same chain limit as require_owned_session.
    for _ in range(32):
        if session.id in seen:
            return True
        seen.add(session.id)
        if session.parent_conversation_id is None:
            return False
        parent_id = session.parent_conversation_id
        if parent_id not in conversation_cache:
            conversation_cache[parent_id] = conversation_store.get_conversation(
                parent_id, label_keys=()
            )
        parent = conversation_cache[parent_id]
        if parent is None:
            return True
        session = parent
    return True


def _checked_through_parent(session: Conversation, hosted: Mapping[str, Conversation]) -> bool:
    """Whether an unfiled sub-agent is bound beside an ancestor that stands for it.

    Such a sub-agent takes its owner and its project from its parent. A parent cycle
    reaches no such ancestor, so its sessions are still checked one by one.
    """
    seen: set[str] = set()
    current = session
    # Use the same chain limit as require_owned_session.
    for _ in range(32):
        parent = hosted.get(current.parent_conversation_id or "")
        if current.project_id is not None or parent is None:
            return current is not session
        if current.id in seen:
            return False
        seen.add(current.id)
        current = parent
    return False


def _sessions_to_check(bound: list[Conversation]) -> list[Conversation]:
    """The runner's sessions, with the unfiled sub-agents of one parent counted once.

    Their parent stands for them when it is bound to this runner too; otherwise the
    first of them does.
    """
    hosted = {session.id: session for session in bound}
    represented: set[str] = set()
    sessions: list[Conversation] = []
    for session in bound:
        if _checked_through_parent(session, hosted):
            continue
        parent_id = session.parent_conversation_id
        if parent_id is not None and parent_id not in hosted and session.project_id is None:
            if parent_id in represented:
                continue
            represented.add(parent_id)
        sessions.append(session)
    return sessions


def resolve_agent_origin(
    connection: HTTPConnection,
    *,
    owner: str | None,
    auth_provider: AuthProvider | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    extra_label_keys: tuple[str, ...] = (),
) -> AgentOrigin:
    """Verify the session and runner an agent's request claims to come from.

    - A named source session counts when the caller owns it (anyone does with auth
      off), the runner token is authorized, and the session is bound to that token's
      runner. A loopback caller may omit the token, or send one off the allow-list,
      unless the session is bound to a token's runner.
    - Without a named session, a runner token speaks for the caller's sessions bound
      to its runner. The unfiled sub-agents of one parent are checked once, through the
      parent when it is bound there too. A runner with more than
      :data:`MAX_RUNNER_SESSIONS` sessions to check, or more than :data:`MAX_RUNNER_ROWS`
      bound in all, reports an overflow instead, as does a runner with an unresolved
      bound session.
    - Anything else verifies no session.

    The token-only answer may name several sessions. A limit that restricts agents
    may use it: it restricts the call if any of those sessions would be restricted,
    or if the answer overflows. A limit that grants an agent more must require a
    single verified source session (the header path) and never accept the
    token-only answer.

    :param connection: The incoming request or websocket.
    :param owner: The calling user, e.g. ``"alice@example.com"``.
    :param auth_provider: The server's auth provider; ``None`` when auth is off.
    :param conversation_store: Store the sessions are loaded from.
    :param permission_store: Store used to confirm the caller owns them.
    :returns: The verified origin. Without runner headers, it isn't an agent's and
        nothing is read.
    """
    if not is_agent_connection(connection):
        return AgentOrigin(is_agent=False)
    auth_off = auth_provider is None or owner == RESERVED_USER_LOCAL

    # Share reads, but keep cycle detection and the depth limit local to each walk.
    conversation_cache: dict[str, Conversation | None] = {}

    def owned(session_id: str, *, allow_inactive: bool = False) -> Conversation | None:
        if owner is None or permission_store is None:
            return None
        try:
            return require_owned_session(
                session_id,
                owner,
                conversation_store,
                permission_store,
                allow_inactive=allow_inactive,
                label_keys=(_TURN_LEVEL_CAP_LABEL, *extra_label_keys),
                conversation_cache=conversation_cache if allow_inactive else None,
            )
        except OmnigentError:
            return None

    if ORCHESTRATION_SOURCE_HEADER not in connection.headers:
        try:
            runner_id = _token_runner(connection)
        except ValueError:
            return AgentOrigin(is_agent=True)
        if runner_id is None:
            # An allow-listed token authorizes any runner, so it names none of them.
            return AgentOrigin(is_agent=True)
        bound = conversation_store.list_conversations_by_runner_id(
            runner_id, limit=MAX_RUNNER_ROWS + 1, label_keys=()
        )
        if len(bound) > MAX_RUNNER_ROWS:
            return AgentOrigin(is_agent=True, overflow=True)
        sessions = _sessions_to_check(bound)
        if len(sessions) > MAX_RUNNER_SESSIONS:
            return AgentOrigin(is_agent=True, overflow=True)
        verified: set[str] = set()
        for session in sessions:
            if auth_off or owned(session.id, allow_inactive=True) is not None:
                verified.add(session.id)
            elif _parent_chain_is_unresolved(session, conversation_store, conversation_cache):
                return AgentOrigin(is_agent=True, overflow=True)
        session_ids = frozenset(verified)
        return AgentOrigin(
            is_agent=True, session_ids=session_ids, runner_id=runner_id if session_ids else None
        )

    source_id = (connection.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
    if not source_id or (not auth_off and permission_store is None):
        return AgentOrigin(is_agent=True, missing="a source session")
    # One local user owns every session with auth off; the runner binding is still checked,
    # and the source loads the same cap labels as on the authenticated path.
    source = (
        conversation_store.get_conversation(
            normalize_uuid(source_id) or source_id,
            label_keys=(_TURN_LEVEL_CAP_LABEL, *extra_label_keys),
        )
        if auth_off
        else owned(source_id)
    )
    if source is None:
        missing = "a source session" if auth_off else "an owned source session"
        return AgentOrigin(is_agent=True, missing=missing)
    try:
        expected_runner_id = _token_runner(connection)
    except ValueError:
        return AgentOrigin(is_agent=True, missing="an authorized runner token")
    if (
        not source.runner_id
        or (expected_runner_id is not None and expected_runner_id != source.runner_id)
        or (
            RUNNER_TUNNEL_TOKEN_HEADER not in connection.headers
            and source.runner_id.startswith("runner_token_")
        )
    ):
        return AgentOrigin(is_agent=True, missing="the source session's bound runner")
    return AgentOrigin(
        is_agent=True,
        session_ids=frozenset({source.id}),
        runner_id=source.runner_id,
        source=source,
    )


def _token_runner(connection: HTTPConnection) -> str | None:
    """The runner the tunnel token binds to; ``None`` when it authorizes any runner.

    :raises ValueError: When the token is missing, empty or not authorized, except
        that a loopback caller may omit it or send one off the allow-list.
    """
    authenticated_runner = connection.scope.get("agent_scope_runner_id")
    if isinstance(authenticated_runner, str):
        return authenticated_runner
    is_loopback = connection.client is not None and bind_host_is_loopback(connection.client.host)
    allowed_tokens = connection.app.state.runner_tunnel_tokens
    try:
        expected_runner_id = _expected_runner_id_from_headers(
            connection.headers, allowed_tunnel_tokens=allowed_tokens
        )
    except ValueError:
        if not is_loopback:
            raise
        expected_runner_id = _expected_runner_id_from_headers(connection.headers)
    if expected_runner_id is None and allowed_tokens is None and not is_loopback:
        raise ValueError("runner tunnel token is required")
    return expected_runner_id


def runner_hosts_session(
    connection: HTTPConnection,
    target: Conversation,
    *,
    owner: str | None,
    auth_provider: AuthProvider | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    conversation_cache: dict[str, Conversation | None] | None = None,
    owner_private: bool = False,
    grant_page_limit: int | None = None,
    label_keys: tuple[str, ...] = (),
) -> bool:
    """Verify a token-only runner's ownership and binding of one target.

    This removes a scope restriction on ordinary runner work; it grants no access
    beyond the route's normal permissions. Named agent calls never qualify.

    :param conversation_cache: Rows this request already read, keyed by id, with at
        least the closed and side-chat labels the ownership check reads.
    :param owner_private: Also require that no one but the owner can add input, in the
        same ownership walk (see :func:`require_owned_session`).
    :param grant_page_limit: With *owner_private*, bound each session's grant read.
    :param label_keys: Extra labels the walk reads into *conversation_cache*.
    """
    if ORCHESTRATION_SOURCE_HEADER in connection.headers:
        return False
    if RUNNER_TUNNEL_TOKEN_HEADER not in connection.headers:
        return False
    try:
        runner_id = _token_runner(connection)
    except ValueError:
        return False
    if runner_id is None:
        token = connection.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
        if not token:
            return False
        runner_id = token_bound_runner_id(token)
    if target.runner_id != runner_id:
        return False
    if auth_provider is None or owner == RESERVED_USER_LOCAL:
        return True
    if owner is None or permission_store is None:
        return False
    try:
        require_owned_session(
            target.id,
            owner,
            conversation_store,
            permission_store,
            allow_inactive=True,
            label_keys=label_keys,
            conversation_cache=conversation_cache,
            private=owner_private,
            owner_private=owner_private,
            grant_page_limit=grant_page_limit,
        )
    except OmnigentError:
        return False
    return True


def require_agent_origin(
    request: Request,
    *,
    action: str,
    owner: str,
    auth_provider: AuthProvider | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    required: bool = False,
    extra_label_keys: tuple[str, ...] = (),
) -> str | None:
    """Bind a runner-marked request to the owner's source session and runner.

    :param request: The incoming request.
    :param action: Subject of the error messages, e.g. ``"Inbox posts"``.
    :param owner: The calling user.
    :param auth_provider: The server's auth provider; ``None`` when auth is off.
    :param conversation_store: Store used to load the source session.
    :param permission_store: Store used to confirm the caller owns it.
    :param required: Reject requests without a verified source session,
        including on servers without auth. Otherwise UI/API callers and older
        runners, which never send the header, skip verification.
    :returns: The source session's canonical id, or ``None`` when verification
        was skipped.
    :raises OmnigentError: 403 when verification fails.
    """
    source_id = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
    if required and not source_id:
        raise OmnigentError(f"{action} require a source session", code=ErrorCode.FORBIDDEN)
    auth_off = auth_provider is None or owner == RESERVED_USER_LOCAL
    if not required and (auth_off or ORCHESTRATION_SOURCE_HEADER not in request.headers):
        return None
    origin = resolve_agent_origin(
        request,
        owner=owner,
        auth_provider=auth_provider,
        conversation_store=conversation_store,
        permission_store=permission_store,
        extra_label_keys=extra_label_keys,
    )
    request.state.verified_agent_origin = origin
    if origin.missing is not None:
        raise OmnigentError(f"{action} require {origin.missing}", code=ErrorCode.FORBIDDEN)
    (verified_id,) = origin.session_ids
    return verified_id
