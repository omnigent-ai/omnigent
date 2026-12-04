"""Session permission checks for route handlers.

Provides :func:`check_session_access` which implements the
permission resolution algorithm from ``designs/SESSIONS_AUTH.md``.
All session access — reads, edits, management — routes through
this single function.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from contextvars import ContextVar
from typing import Protocol

from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.entities import Conversation, ResolvedAccess
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_OWNER, RESERVED_USER_PUBLIC, effective_admin
from omnigent.server.sharing_settings import effective_public_level
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore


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


MAX_CAPPED_SESSION_GRANTS = 100


def capped_session_owner_id(
    permission_store: PermissionStore, conversation: Conversation
) -> str | None:
    """Resolve a capped session's root owner from one bounded grant page.

    An incomplete page or missing active owner cannot establish ownership. Account
    state is checked only for the owner candidates in the page, in one batch.
    """
    grants, cursor = permission_store.list_direct_for_session(
        conversation.root_conversation_id, limit=MAX_CAPPED_SESSION_GRANTS, cap_owner=True
    )
    if cursor is not None:
        return None
    candidates = sorted(
        (
            grant
            for grant in grants
            if grant.level >= LEVEL_OWNER and grant.user_id != RESERVED_USER_PUBLIC
        ),
        key=lambda grant: grant.level,
        reverse=True,
    )
    deleted = permission_store.deleted_accounts([grant.user_id for grant in candidates])
    return next((grant.user_id for grant in candidates if grant.user_id not in deleted), None)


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
    """Let the checks in this scope add the session access *access*'s projects confer."""
    token = _project_session_access.set(access)
    try:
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
    if own_level is not None and own_level >= LEVEL_MANAGE:
        return None
    return project_session_levels(user_id, [conversation]).get(conversation.id)


def check_session_access(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    conversation: Conversation | None = None,
    *,
    label_keys: tuple[str, ...] | None = None,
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
        (1=read, 2=edit, 3=manage).
    :param permission_store: Store for permission lookups.
    :param conversation_store: Store for conversation lookups
        (needed for sub-agent parent delegation).
    :param conversation: Optional authoritative row already loaded for
        ``conversation_id``. A mismatched row is rejected rather than used for
        authorization. Parent delegation still loads the parent normally.
    :returns: ``True`` if access is allowed, ``False`` otherwise.
    """
    if conversation is not None and conversation.id != conversation_id:
        return False

    if user_id is not None and effective_admin(permission_store.is_admin(user_id)):
        return True

    conv = conversation or (
        conversation_store.get_conversation(conversation_id)
        if label_keys is None
        else conversation_store.get_conversation(conversation_id, label_keys=label_keys)
    )
    if conv is None:
        return False

    if conv.parent_conversation_id is not None:
        return check_session_access(
            user_id,
            conv.parent_conversation_id,
            required_level,
            permission_store,
            conversation_store,
            label_keys=label_keys,
        )

    if permission_store.check_access(user_id, conversation_id, required_level):
        return True
    via_project = project_level(user_id, conv, None)
    return via_project is not None and via_project >= required_level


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
        3=manage, 4=owner).
    :returns: ``True`` if access is allowed, ``False`` otherwise.
    """
    if effective_admin(access.is_admin):
        return True
    if access.user_grant_level is not None and access.user_grant_level >= required_level:
        return True
    public_level = effective_public_level(access.public_grant_level)
    if public_level is not None and public_level >= required_level:
        return True
    return False


def resolved_level(access: ResolvedAccess) -> int | None:
    """The effective level for UI display from a resolved-access snapshot.

    The in-memory equivalent of :meth:`PermissionStore.get_permission_level`:
    admin → ``LEVEL_OWNER``; otherwise the maximum of the direct grant and
    the capped public grant, or ``None`` if neither grants access.

    :param access: The resolved-access snapshot for one ``(user, conv)``.
    :returns: Numeric level (1/2/3/4), or ``None`` when the user has no
        access.
    """
    if effective_admin(access.is_admin):
        return LEVEL_OWNER
    levels = [
        level
        for level in (access.user_grant_level, effective_public_level(access.public_grant_level))
        if level is not None
    ]
    return max(levels) if levels else None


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
