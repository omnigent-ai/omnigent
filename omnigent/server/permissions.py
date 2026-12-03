"""Session permission checks for route handlers.

Provides :func:`check_session_access` which implements the
permission resolution algorithm from ``designs/SESSIONS_AUTH.md``.
All session access — reads, edits, management — routes through
this single function.
"""

from __future__ import annotations

from omnigent.entities import Conversation, ResolvedAccess
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_OWNER, effective_admin
from omnigent.server.sharing_settings import effective_public_level
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore


def check_session_access(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    conversation: Conversation | None = None,
    *,
    user_is_admin: bool | None = None,
) -> bool:
    """Check whether *user_id* may perform an action on a session.

    Resolution algorithm:

    1. Admin → allow (before conversation lookup)
    2. Conversation not found → deny
    3. Sub-agent → delegate to parent conversation
    4. Delegate grant check to ``permission_store.check_access``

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
    :param user_is_admin: *user_id*'s :func:`acts_as_admin` result,
        for a caller checking many sessions in one request; ``None`` looks it up.
    :returns: ``True`` if access is allowed, ``False`` otherwise.
    """
    if conversation is not None and conversation.id != conversation_id:
        return False

    if user_id is not None:
        if user_is_admin is None:
            user_is_admin = acts_as_admin(user_id, permission_store)
        if user_is_admin:
            return True

    conv = conversation or conversation_store.get_conversation(conversation_id)
    if conv is None:
        return False

    if conv.parent_conversation_id is not None:
        return check_session_access(
            user_id,
            conv.parent_conversation_id,
            required_level,
            permission_store,
            conversation_store,
            user_is_admin=user_is_admin,
        )

    return permission_store.check_access(user_id, conversation_id, required_level)


def acts_as_admin(user_id: str, permission_store: PermissionStore) -> bool:
    """Whether *user_id* acts as an admin in this request (role and browser view)."""
    return effective_admin(permission_store.is_admin(user_id))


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
