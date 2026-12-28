"""Session permission checks for route handlers.

Provides :func:`check_session_access` which implements the
permission resolution algorithm from ``designs/SESSIONS_AUTH.md``.
All session access — reads, edits, management — routes through
this single function.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar
from itertools import batched
from typing import Any, Protocol, cast

from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.db.utils import shared_read_scope
from omnigent.entities import Conversation, ResolvedAccess
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    effective_admin,
    level_rank,
    level_satisfies,
)
from omnigent.server.session_sharing import (
    FactorySessionPolicy,
    factory_session_policy_enabled_for,
    factory_session_policy_scope,
    project_policy_read_scope,
)
from omnigent.server.sharing_settings import effective_public_level
from omnigent.stores.conversation_store import BoundedSessionOwner, ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import uuid_to_bytes


def session_owner_id(
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    conversation: Conversation,
) -> str | None:
    """Whose session this is, as projects record their owner: its root session's owner,
    or ``None`` on a server without permissions. Runs no query on such a server."""
    if permission_store is None:
        return None
    return conversation_store.get_session_owner(conversation.root_conversation_id, owner_only=True)


def session_memory_owner_id(
    conversation_store: ConversationStore, conversation: Conversation
) -> BoundedSessionOwner:
    """Resolve the root owner for memory without an unbounded grant scan."""
    return conversation_store.get_session_owner_bounded(conversation.root_conversation_id)


def session_access_roots(
    conversation_store: ConversationStore,
    sessions: Sequence[Conversation],
    loaded: dict[str, Conversation | None],
) -> dict[str, Conversation | None]:
    """Each session's governing root; missing roots are read in bounded batches into *loaded*."""
    from omnigent.stores.project_store.access import MAX_LEVELS_BATCH

    loaded.update((session.id, session) for session in sessions)
    roots = {
        session.id: (session.root_conversation_id or session.parent_conversation_id)
        if session.parent_conversation_id is not None
        else session.id
        for session in sessions
    }
    missing = list(dict.fromkeys(root_id for root_id in roots.values() if root_id not in loaded))
    for chunk in batched(missing, MAX_LEVELS_BATCH):
        found = conversation_store.get_conversations(list(chunk), label_keys=())
        loaded.update((root_id, found.get(root_id)) for root_id in chunk)
    return {session_id: loaded.get(root_id) for session_id, root_id in roots.items()}


class ProjectSessionAccess(Protocol):
    """Session access a server's projects confer, beyond the sessions' own grants."""

    def session_levels(
        self, user_id: str | None, sessions: Sequence[Conversation]
    ) -> dict[str, int]: ...

    def shares_input(self, user_id: str, session: Conversation) -> bool: ...


# The current request's app; unset elsewhere, so projects confer nothing.
_project_session_access: ContextVar[ProjectSessionAccess | None] = ContextVar(
    "project_session_access", default=None
)


class ProjectSessionAccessMiddleware:
    """Make the app's project session access visible to this request's checks."""

    def __init__(self, app: ASGIApp, access: ProjectSessionAccess) -> None:
        self._app = app
        self._access = access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Background work started at lifespan keeps sessions' own grants only.
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        with project_session_access_scope(self._access):
            await self._app(scope, receive, send)


@contextlib.contextmanager
def project_session_access_scope(access: ProjectSessionAccess) -> Iterator[None]:
    """Let the checks in this scope add the session access *access*'s projects confer.

    An *access* that carries the live Factory gate also turns on the Factory session policy.
    """
    token = _project_session_access.set(access)
    try:
        policy = access if isinstance(access, FactorySessionPolicy) else None
        with factory_session_policy_scope(policy):
            yield
    finally:
        _project_session_access.reset(token)


def project_session_levels(
    user_id: str | None, sessions: Sequence[Conversation]
) -> dict[str, int]:
    """Session levels *user_id* holds through the projects *sessions* are filed in.

    Not cached, so a grant, revoke or opt-out applies on the next check. Empty
    outside a request and while the project's gate is off.
    """
    access = _project_session_access.get()
    return access.session_levels(user_id, sessions) if access is not None else {}


def project_shares_input(user_id: str, session: Conversation) -> bool:
    """Whether *session*'s project lets anyone besides *user_id* add input to it."""
    access = _project_session_access.get()
    return access is not None and access.shares_input(user_id, session)


def project_level(
    user_id: str | None, conversation: Conversation, own_level: int | None
) -> int | None:
    """The session level *conversation*'s project gives *user_id*, when it could add to
    *own_level*; a project confers at most MANAGE, so MANAGE or more asks nothing."""
    # A Comment grant's raw level (5) is above Manage's (3), so rank the levels.
    if level_satisfies(own_level, LEVEL_MANAGE):
        return None
    return project_session_levels(user_id, [conversation]).get(conversation.id)


# Called with (user, session, level) when this request's own authorization lets a caller
# act on a session at comment level or above. Set around a session write whose provenance
# turns on that decision (see ForeignSessionWriteMiddleware), so the decision whether to
# record it is the one the route made, from the same read.
AuthorizedWriteHook = Callable[[str | None, str, int], None]
_authorized_write_hook: ContextVar[AuthorizedWriteHook | None] = ContextVar(
    "authorized_write_hook", default=None
)


@contextlib.contextmanager
def authorized_write_hook(hook: AuthorizedWriteHook) -> Iterator[None]:
    """Call *hook* for each comment-level-or-above authorization the checks here grant."""
    token = _authorized_write_hook.set(hook)
    try:
        yield
    finally:
        _authorized_write_hook.reset(token)


def report_authorized(user_id: str | None, conversation_id: str, required_level: int) -> None:
    """Tell this request's :func:`authorized_write_hook`, if any, of a granted check."""
    hook = _authorized_write_hook.get()
    # Rank, not compare: a comment write (LEVEL_COMMENT) is a write too.
    if hook is not None and level_satisfies(required_level, LEVEL_COMMENT):
        hook(user_id, conversation_id, required_level)


def check_session_access(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    conversation: Conversation | None = None,
    *,
    label_keys: tuple[str, ...] | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
    max_ancestors: int | None = None,
    root_levels: dict[str, tuple[int | None, int | None]] | None = None,
) -> bool:
    """Check whether *user_id* may perform an action on a session.

    Resolution algorithm:

    1. Admin → allow (before conversation lookup)
    2. Conversation not found → deny
    3. Sub-agent → delegate to parent conversation
    4. Delegate grant check to ``permission_store.check_access``, then to the
       session's project (:func:`project_session_levels`)

    :param user_id: The authenticated user, e.g.
        ``"alice@example.com"``. ``None`` if unauthenticated.
    :param conversation_id: The session to check, e.g.
        ``"conv_abc123"``.
    :param required_level: Minimum numeric level needed
        (1=read, 2=edit, 3=manage, 5=comment).
    :param permission_store: Store for permission lookups.
    :param conversation_store: Store for conversation lookups
        (needed for sub-agent parent delegation).
    :param conversation: Optional authoritative row already loaded for
        ``conversation_id``. A mismatched row is rejected rather than used for
        authorization.
    :param ancestry: Request-scoped rows to reuse and populate during parent
        delegation. Grants and admin status are still checked live.
    :param max_ancestors: Optional maximum sessions in a parent walk; cycles and
        incomplete walks deny access. None keeps unrestricted parent delegation.
    :param root_levels: Gets the root's grant and project levels, by id, from the deciding reads.
    :returns: ``True`` if access is allowed, ``False`` otherwise.
    """
    # Unless the caller's own Factory flag is on, each store call checks out its own
    # connection, as before.
    shared = (
        shared_read_scope()
        if factory_session_policy_enabled_for(user_id)
        else contextlib.nullcontext()
    )
    with shared, project_policy_read_scope():
        allowed = _check_session_access(
            user_id,
            conversation_id,
            required_level,
            permission_store,
            conversation_store,
            conversation,
            label_keys=label_keys,
            ancestry=ancestry,
            max_ancestors=max_ancestors,
            root_levels=root_levels,
        )
    if allowed:
        report_authorized(user_id, conversation_id, required_level)
    return allowed


def _check_session_access(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    conversation: Conversation | None,
    *,
    label_keys: tuple[str, ...] | None,
    ancestry: dict[str, Conversation | None] | None,
    max_ancestors: int | None,
    root_levels: dict[str, tuple[int | None, int | None]] | None = None,
) -> bool:
    if conversation is not None and not _same_session_id(conversation.id, conversation_id):
        return False

    if user_id is not None and effective_admin(permission_store.is_admin(user_id)):
        return True

    visited: set[str] = set()
    while True:
        if max_ancestors is not None:
            if conversation_id in visited or len(visited) >= max_ancestors:
                return False
            visited.add(conversation_id)
        if conversation is not None:
            conv = conversation
        elif ancestry is not None and conversation_id in ancestry:
            conv = ancestry[conversation_id]
        else:
            conv = (
                conversation_store.get_conversation(conversation_id)
                if label_keys is None
                else conversation_store.get_conversation(conversation_id, label_keys=label_keys)
            )
        if ancestry is not None:
            ancestry[conversation_id] = conv
        if conv is None:
            return False
        if conv.parent_conversation_id is None:
            break
        conversation_id = conv.parent_conversation_id
        conversation = None

    if root_levels is not None:
        # The caller shows the root's level too, so it keeps the reads that decided.
        if factory_session_policy_enabled_for(user_id):
            access = permission_store.resolve_access(user_id, conv.id)
            if conv.project_id:
                access = permission_store.filter_session_access(
                    user_id, conv.id, access, project_id=conv.project_id
                )
            allowed = resolved_allows(access, required_level)
        else:
            # Without the caller's own flag, main's uncached check decides.
            decided: list[ResolvedAccess] = []
            allowed = permission_store.check_access(
                user_id, conv.id, required_level, project_id=conv.project_id, resolved=decided
            )
            access = decided[0] if decided else ResolvedAccess(False, None, None)
        # Only a live project's root level is shown, so others ask nothing more than main.
        shown = not allowed or (
            conv.project_id and permission_store.factory_projects([conv.project_id])
        )
        via_project = project_level(user_id, conv, resolved_level(access)) if shown else None
        root_levels[conv.id] = (resolved_level(access), via_project)
        return allowed or level_satisfies(via_project, required_level)
    # A filed root's grants pass the store's Factory filter; stores without it get the old call.
    if permission_store.check_access(
        user_id,
        conv.id,
        required_level,
        **cast(dict[str, Any], {"project_id": conv.project_id} if conv.project_id else {}),
    ):
        return True
    via_project = project_level(user_id, conv, None)
    return level_satisfies(via_project, required_level)


def _same_session_id(stored_id: str, requested_id: str) -> bool:
    """Compare session IDs using the same UUID representation as the store."""
    if stored_id == requested_id:
        return True
    try:
        return uuid_to_bytes(stored_id) == uuid_to_bytes(requested_id)
    except ValueError:
        return False


def resolved_allows(access: ResolvedAccess, required_level: int) -> bool:
    """Whether *access* grants *required_level*, ignoring sub-agent delegation.

    The in-memory equivalent of the admin bypass plus
    :meth:`PermissionStore.check_access` (direct grant OR ``"__public__"``
    grant), for a :class:`ResolvedAccess` snapshot already fetched from the
    store. Sub-agent parent delegation is the caller's responsibility — this
    only considers the grants on the conversation the snapshot was resolved
    for.

    :param access: The resolved-access snapshot for one ``(user, conv)``.
    :param required_level: Minimum numeric level needed (1=read, 2=edit,
        3=manage, 4=owner, 5=comment), compared by :func:`level_satisfies`.
    :returns: ``True`` if access is allowed, ``False`` otherwise.
    """
    if effective_admin(access.is_admin):
        return True
    if level_satisfies(access.user_grant_level, required_level):
        return True
    if level_satisfies(effective_public_level(access.public_grant_level), required_level):
        return True
    return False


def resolved_level(access: ResolvedAccess) -> int | None:
    """The effective level for UI display from a resolved-access snapshot.

    The in-memory equivalent of :meth:`PermissionStore.get_permission_level`:
    admin → ``LEVEL_OWNER``; otherwise the maximum of the direct grant and
    the capped public grant, or ``None`` if neither grants access.

    :param access: The resolved-access snapshot for one ``(user, conv)``.
    :returns: Numeric level (1/2/3/4/5), or ``None`` when the user has no
        access.
    """
    if effective_admin(access.is_admin):
        return LEVEL_OWNER
    levels = [
        level
        for level in (access.user_grant_level, effective_public_level(access.public_grant_level))
        if level is not None
    ]
    return max(levels, key=level_rank) if levels else None


def check_is_manager(
    user_id: str | None,
    conversation_id: str,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
) -> bool:
    """Shorthand for checking manage-level access.

    :param user_id: The authenticated user, or ``None``.
    :param conversation_id: The session to check, e.g.
        ``"conv_abc123"``.
    :param permission_store: Store for permission lookups.
    :param conversation_store: Store for conversation lookups.
    :returns: ``True`` if the user has manage access.
    """
    return check_session_access(
        user_id,
        conversation_id,
        LEVEL_MANAGE,
        permission_store,
        conversation_store,
    )
