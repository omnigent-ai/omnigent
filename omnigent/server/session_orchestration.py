"""Owner-authorized orchestration with same-project Factory peer messaging."""

import json
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from fastapi import Request

from omnigent.db.db_models import normalize_uuid
from omnigent.entities import Conversation
from omnigent.entities.permission import SessionPermission
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_OWNER,
    RESERVED_USER_LOCAL,
    level_satisfies,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.permissions import project_shares_input
from omnigent.server.schemas import SessionStartupInput
from omnigent.stores.conversation_store import (
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.session_message import (
    INVALID_SESSION_MESSAGE_TARGET,
    SESSION_MESSAGE_MAX_CHARS,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

if TYPE_CHECKING:
    from omnigent.factory.session_messaging import ForwardingDestination


def _shared_with_editors(
    session_id: str, user_id: str, permissions: PermissionStore, *, page_limit: int | None = None
) -> bool:
    """Whether anyone besides the owner holds a stored grant that can add input.

    With *page_limit*, reads one page of at most that many grants and counts a session
    with more as shared, so the read stays bounded and fails closed.
    """
    cursor: str | None = None
    while True:
        if page_limit is None:
            grants, cursor = permissions.list_for_session(session_id, after_user_id=cursor)
        else:
            grants, cursor = permissions.list_for_session(session_id, limit=page_limit)
        # A commenter adds input too: the agent reads their comments.
        if any(g.user_id != user_id and level_satisfies(g.level, LEVEL_COMMENT) for g in grants):
            return True
        if cursor is None:
            return False
        if page_limit is not None:
            return True


def _unusable_session_error(
    identifier: str, session: Conversation, unusable: Conversation
) -> OmnigentError:
    """Tell the owner that the session, or one it belongs to, is closed or archived."""
    closed = is_session_closed(unusable.labels, unusable.title, conversation_id=unusable.id)
    if unusable.id == session.id:
        subject = f"Session {identifier} is {'closed' if closed else 'archived'}"
        remedy = "use another session" if closed else "unarchive it or use another session"
    else:
        subject = (
            f"Session {identifier} belongs to {'a closed' if closed else 'an archived'} session"
        )
        remedy = "use another session" if closed else "unarchive that session or use another one"
    return OmnigentError(f"{subject}; {remedy}", code=ErrorCode.FORBIDDEN)


def require_owned_session(
    identifier: str,
    user_id: str,
    conversations: ConversationStore,
    permissions: PermissionStore,
    *,
    private: bool = False,
    allow_inactive: bool = False,
    label_keys: tuple[str, ...] | None = None,
    min_level: int = LEVEL_OWNER,
    conversation_cache: dict[str, Conversation | None] | None = None,
    return_root: bool = False,
    project_message_check: Callable[[Conversation, Sequence[Conversation]], bool] | None = None,
    owner_private: bool = False,
    grant_page_limit: int | None = None,
    grant_cache: dict[str, SessionPermission | None] | None = None,
    checked_project_id: str | None = None,
    editor_cache: dict[str, bool] | None = None,
    project_input_check: Callable[[str, Conversation], bool] = project_shares_input,
) -> Conversation:
    """Resolve a direct grant on a session and its root, without administrator bypass.

    The caller needs at least ``min_level`` on the root the session belongs
    to; children inherit the root's grant. Other users' grants, public grants
    and project access do not count. Ownership stays the default: only a
    destination check passes a lower level. A destination may return its root for
    project comparison. Only peer messaging passes *project_message_check*, which
    records a same-project message's author and grants no access.
    A conversation cache may be shared within one request when every ownership
    check uses the same label projection. With *owner_private*, *grant_page_limit*
    bounds the read of each session's grants, counting a session with more as shared.
    A *grant_cache* holds *user_id*'s owner-check grants by session within one request.
    *checked_project_id* names a project verified in this request not to share input with
    others. It applies only to the requested session; parents and side-chat sources are checked
    separately.
    *editor_cache* reuses direct-editor decisions within one request for the same user
    and grant-page bound; overflow remains a refused decision.
    *project_input_check* may retain the loaded project within this authorization attempt.
    """
    if label_keys is not None:
        label_keys = tuple(
            dict.fromkeys(
                (*label_keys, CLOSED_LABEL_KEY, SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY)
            )
        )

    def get(session_id: str) -> Conversation | None:
        if conversation_cache is not None and session_id in conversation_cache:
            return conversation_cache[session_id]
        result = (
            conversations.get_conversation(session_id)
            if label_keys is None
            else conversations.get_conversation(session_id, label_keys=label_keys)
        )
        if conversation_cache is not None:
            conversation_cache[session_id] = result
        return result

    session_id = normalize_uuid(identifier)
    session = get(session_id) if session_id else None
    current, seen = session, set()
    chain: list[Conversation] = []
    # Named only where the chain would otherwise be accepted, so every other refusal
    # wins and callers who don't own the chain learn nothing new.
    unusable: Conversation | None = None
    while current is not None:
        if current.id in seen or len(seen) >= 32:
            break
        if unusable is None and (
            current.archived
            or is_session_closed(current.labels, current.title, conversation_id=current.id)
        ):
            unusable = current
        seen.add(current.id)
        chain.append(current)
        if current.parent_conversation_id is not None:
            current = get(current.parent_conversation_id)
            continue
        if min_level != LEVEL_OWNER:
            grant = permissions.get_direct(user_id, current.id)
        elif grant_cache is not None and current.id in grant_cache:
            grant = grant_cache[current.id]
        else:
            grant = permissions.get(user_id, current.id)
            if grant_cache is not None:
                grant_cache[current.id] = grant
        if grant is None or not level_satisfies(grant.level, min_level):
            break
        if private:
            # Owner-private data stays closed to editors and commenters of a shared session.
            # Only the requested session can reuse the caller's project check.
            project_input_checked = (
                checked_project_id is not None
                and current.id == session_id
                and current.project_id == checked_project_id
            )
            if owner_private:
                if editor_cache is not None and current.id in editor_cache:
                    has_editors = editor_cache[current.id]
                else:
                    has_editors = _shared_with_editors(
                        current.id, user_id, permissions, page_limit=grant_page_limit
                    )
                    if editor_cache is not None:
                        editor_cache[current.id] = has_editors
                if has_editors or (
                    not project_input_checked and project_input_check(user_id, current)
                ):
                    raise OmnigentError(
                        "Sessions shared with edit access or comment access cannot use the "
                        "owner's private tools or data",
                        code=ErrorCode.FORBIDDEN,
                    )
            # Same-project messages record their author here. Grants still gate access.
            if project_message_check is not None and project_shares_input(user_id, current):
                project_message_check(current, chain)
            if current.labels.get(SIDE_CHAT_LABEL_KEY) == "1":
                # Side chats keep their own grants but inherit source restrictions.
                source_id = current.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
                current = get(source_id) if source_id else None
                continue
        assert session is not None
        if unusable is not None and not allow_inactive:
            raise _unusable_session_error(identifier, session, unusable)
        return current if return_root else session
    raise OmnigentError("Session is not owned or available", code=ErrorCode.FORBIDDEN)


def require_private_bound_source(
    request: Request,
    user_id: str,
    conversations: ConversationStore,
    permissions: PermissionStore,
    *,
    project_message_check: Callable[[Conversation, Sequence[Conversation]], bool] | None = None,
    conversation_cache: dict[str, Conversation | None] | None = None,
    owner_private: bool = False,
    grant_cache: dict[str, SessionPermission | None] | None = None,
    grant_page_limit: int | None = None,
    editor_cache: dict[str, bool] | None = None,
    project_input_check: Callable[[str, Conversation], bool] = project_shares_input,
) -> Conversation:
    """Resolve the header's source as a private owned session on the caller's runner."""
    source = require_owned_session(
        request.headers.get(ORCHESTRATION_SOURCE_HEADER, ""),
        user_id,
        conversations,
        permissions,
        private=True,
        project_message_check=project_message_check,
        conversation_cache=conversation_cache,
        owner_private=owner_private,
        grant_cache=grant_cache,
        grant_page_limit=grant_page_limit,
        editor_cache=editor_cache,
        project_input_check=project_input_check,
    )
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if not token or not source.runner_id or token_bound_runner_id(token) != source.runner_id:
        raise OmnigentError(
            "Session orchestration requires the sender's bound runner", code=ErrorCode.FORBIDDEN
        )
    return source


# How many sessions the archive guard walks up from the caller before refusing.
_MAX_ARCHIVE_LINEAGE_DEPTH = 32


def require_archive_outside_source_lineage(
    request: Request, session_id: str, conversations: ConversationStore
) -> None:
    """
    Refuse an agent-tool archive of any session the calling session runs under.

    Archiving stops the target's running sub-agents, so archiving an ancestor
    would stop the caller mid-turn. The caller may archive itself: the route
    defers that teardown until its turn ends. Cyclic or over-depth lineages are
    refused. Requests without the orchestration-source header bypass this
    agent-only guard.
    """
    raw_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
    if not raw_source:
        return
    target = normalize_uuid(session_id)
    source_id = normalize_uuid(raw_source)
    current = conversations.get_conversation(source_id) if source_id else None
    seen: set[str] = set()
    while current is not None:
        if current.id == target and current.id != source_id:
            raise OmnigentError(
                "An agent cannot archive a session it runs under",
                code=ErrorCode.FORBIDDEN,
            )
        if current.id in seen or len(seen) >= _MAX_ARCHIVE_LINEAGE_DEPTH:
            raise OmnigentError(
                "An agent cannot archive another session while its own session's "
                "lineage cannot be checked",
                code=ErrorCode.FORBIDDEN,
            )
        seen.add(current.id)
        next_id = current.parent_conversation_id
        if next_id is None and current.labels.get(SIDE_CHAT_LABEL_KEY) == "1":
            next_id = current.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        current = conversations.get_conversation(next_id) if next_id else None


def require_named_source_private(
    request: Request,
    user_id: str | None,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    *,
    owner_private: bool = False,
) -> None:
    """
    Verify the named calling session as a private owned session for an agent-tool write.

    With ``owner_private``, a session shared with editors or commenters is refused,
    because the write reaches the owner's private data.

    Requests without the orchestration-source header, and servers without
    per-user sharing (no auth or the local user), are left alone.
    """
    if ORCHESTRATION_SOURCE_HEADER not in request.headers:
        return
    if user_id is None or user_id == RESERVED_USER_LOCAL or permissions is None:
        return
    require_private_bound_source(
        request, user_id, conversations, permissions, owner_private=owner_private
    )


def require_orchestration_source(
    request: Request,
    user_id: str | None,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    *,
    target_id: str | None = None,
    manager_alias: bool = False,
) -> Conversation:
    """Check the bound runner, private sender and optional destination.

    The destination accepts the caller's own session or one they can edit.
    An edit or comment share of the sender doesn't refuse it. A message from
    a sender whose project shares input, to a session in the same Factory
    project with no side chat in the sender's chain, records the sender's
    turn author. While that project isn't active, a missing author is
    refused, and the send route requires the author to be able to edit the
    destination.
    """
    if not request.app.state.feature_flags.enabled(Feature.SESSION_ORCHESTRATION):
        raise OmnigentError("Session orchestration is disabled", code=ErrorCode.FORBIDDEN)
    if target_id is not None and not request.app.state.peer_session_messaging():
        raise OmnigentError("Messaging other sessions is disabled", code=ErrorCode.FORBIDDEN)
    if not user_id or permissions is None:
        raise OmnigentError("Session orchestration requires ownership", code=ErrorCode.FORBIDDEN)
    request.state.factory_message_project_active = False
    target_root: Conversation | None = None
    project_message = False
    ownership_cache: dict[str, Conversation | None] = {}
    source_grants: dict[str, SessionPermission | None] = {}

    def destination_root() -> Conversation:
        nonlocal target_root
        if target_root is None:
            assert target_id is not None
            target_root = require_owned_session(
                target_id,
                user_id,
                conversations,
                permissions,
                min_level=LEVEL_EDIT,
                return_root=True,
                conversation_cache=ownership_cache,
            )
        return target_root

    def project_message_allowed(root: Conversation, chain: Sequence[Conversation]) -> bool:
        nonlocal project_message
        if not root.project_id or any(
            session.side_chat_parent_id or session.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
            for session in chain
        ):
            return False
        try:
            project_message = destination_root().project_id == root.project_id
            return project_message
        except OmnigentError:
            return False

    source = require_private_bound_source(
        request,
        user_id,
        conversations,
        permissions,
        project_message_check=project_message_allowed if target_id is not None else None,
        conversation_cache=ownership_cache,
        grant_cache=source_grants,
    )
    # The root this check read, for a caller that would otherwise read it again.
    request.state.orchestration_source_root = ownership_cache.get(source.root_conversation_id)
    # Every row (all labels) and owner grant it read, for a later check of the same source.
    request.state.orchestration_source_reads = (ownership_cache, source_grants)
    if project_message:
        from omnigent.server.routes._auth_helpers import attribution_user
        from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL

        actor = attribution_user(source.labels.get(_TURN_ACTOR_LABEL))
        request.state.factory_message_actor = actor
        from omnigent.factory.access import agent_caller

        factory = request.app.state.factory
        project = factory.project(source.project_id) if factory.may_be_enabled() else None
        if project is not None and factory.project_active(project):
            agent_caller(
                factory,
                project,
                source.id,
                actor,
                conversation=source,
                credential_owner=user_id,
            )
            request.state.factory_message_project_active = True
        elif not actor or not actor.strip():
            raise OmnigentError(
                "The initiating author is required for a project message",
                code=ErrorCode.FORBIDDEN,
            )
    if target_id is not None:
        from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL

        if source.labels.get(MANAGER_TARGET_LABEL) and not manager_alias:
            raise OmnigentError(
                "Associated Slack managers must message lead or orchestrator",
                code=ErrorCode.FORBIDDEN,
            )
        # Resolve the manager's live router before checking a stale destination,
        # so a stopped router produces the dedicated, retryable refusal.
        peer_message_context(request.app.state, source, target_id)
        target = destination_root()
        if source.id == normalize_uuid(target_id):
            raise OmnigentError("Choose another session", code=ErrorCode.INVALID_INPUT)
        source_root = ownership_cache.get(source.root_conversation_id)
        request.state.factory_same_project_message = bool(
            source_root is not None
            and source_root.project_id
            and source_root.project_id == target.project_id
        )
    return source


def orchestration_message(
    source_id: str,
    message: object,
    *,
    context: str | None = None,
    options: dict[str, Any] | None = None,
    target_id: str | None = None,
) -> SessionStartupInput:
    """Build a text-only task with a display label, not proof of message origin."""
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message) > SESSION_MESSAGE_MAX_CHARS
    ):
        raise OmnigentError(
            f"Provide a message of 1–{SESSION_MESSAGE_MAX_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.entities.conversation import PeerMessageMetadata, peer_message_id
    from omnigent.tools.builtins.session_message import PeerMessageOptions

    try:
        envelope = PeerMessageOptions.model_validate(options or {})
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    metadata = PeerMessageMetadata(
        source_session_id=source_id,
        correlation_id=envelope.correlation_id,
        reply_to=envelope.reply_to,
        hop_count=envelope.hop_count,
    ).model_dump(exclude_none=True)
    tags = "".join(
        f" {name}={json.dumps(value)}"
        for name, value in (
            ("correlation_id", envelope.correlation_id),
            ("reply_to", envelope.reply_to),
        )
        if value is not None
    )
    stable = (
        {"stable_id": peer_message_id(target_id, source_id, envelope.idempotency_key)}
        if target_id is not None and envelope.idempotency_key is not None
        else {}
    )
    if context is not None:
        from omnigent.factory.session_messaging import forwarded_message

        message = forwarded_message(context, message)
    return SessionStartupInput(
        type="message",
        data={
            "role": "user",
            **stable,
            "peer_message": metadata,
            "content": [
                {
                    "type": "input_text",
                    "text": f"[Message from session {source_id}{tags}]\n{message}",
                }
            ],
        },
    )


def peer_message_context(
    state: Any,
    source: Conversation,
    target_id: str,
    *,
    input_available: bool = True,
    message: object = None,
) -> "ForwardingDestination | None":
    """Apply the associated manager's restriction after ordinary source verification."""
    from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL, forwarding_context

    if source.labels.get(MANAGER_TARGET_LABEL) and (
        not state.feature_flags.enabled(Feature.SESSION_ORCHESTRATION)
        or not state.peer_session_messaging()
    ):
        raise OmnigentError("Messaging other sessions is disabled", code=ErrorCode.FORBIDDEN)

    return forwarding_context(
        getattr(state, "factory", None),
        getattr(state, "scheduled_task_store", None),
        source,
        target_id,
        input_available=input_available,
        message=message,
    )


def resolve_manager_router_alias(
    request: Request,
    user_id: str | None,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
) -> str:
    """Resolve the messaging alias only for a verified, associated private manager."""
    from omnigent.factory.session_messaging import forwarding_destination

    if not request.app.state.peer_session_messaging():
        raise OmnigentError("Messaging other sessions is disabled", code=ErrorCode.FORBIDDEN)
    source = require_orchestration_source(request, user_id, conversations, permissions)
    state = request.app.state
    destination = forwarding_destination(
        getattr(state, "factory", None), getattr(state, "scheduled_task_store", None), source
    )
    if destination is None:
        raise OmnigentError(INVALID_SESSION_MESSAGE_TARGET, code=ErrorCode.INVALID_INPUT)
    return destination.session_id
