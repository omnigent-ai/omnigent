"""Shared auth helpers for route handlers.

Provides user identity extraction and permission-check helpers
used by session route handlers. These are thin wrappers over
:mod:`omnigent.server.auth` and
:mod:`omnigent.server.permissions` that handle the ``None``
(disabled) case and raise the appropriate HTTP errors.

``require_access`` and ``get_permission_level`` are ``async def``
because they ultimately hit a synchronous SQLAlchemy permission
store (``is_admin`` + ``get``). Running those queries directly
from the asyncio event-loop thread monopolized the loop for the
full BEGIN / SELECT / COMMIT round trip — load testing showed this
contributing to 300+ ms loop-lag spikes on every session stream
open. Internally these helpers route the sync work through
``asyncio.to_thread`` so the event loop stays responsive.
"""

from __future__ import annotations

import asyncio
import dataclasses

from fastapi import Request

from omnigent.db.utils import shared_read_scope
from omnigent.entities import Conversation
from omnigent.entities.agent import Agent
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import (
    LEVEL_OWNER,
    RESERVED_USER_LOCAL,
    AuthProvider,
    effective_admin,
    level_rank,
    level_satisfies,
    local_single_user_enabled,
)
from omnigent.server.permissions import (
    check_session_access,
    project_level,
    report_authorized,
    resolved_allows,
    resolved_level,
)
from omnigent.server.session_sharing import (
    factory_session_policy_enabled,
    factory_session_policy_enabled_for,
    project_policy_read_scope,
)
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore

_LEVEL_NAMES = {1: "read", 2: "edit", 3: "manage", 4: "owner", 5: "comment"}


def _require_persisted_session_id(conversation_id: str) -> None:
    """Keep client-only new-chat route IDs out of backing stores."""
    if conversation_id.startswith("temp:"):
        raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)


def get_user_id(
    request: Request,
    auth_provider: AuthProvider | None,
) -> str | None:
    """Extract user identity from the request.

    :param request: The incoming FastAPI request.
    :param auth_provider: The auth provider, or ``None`` to skip auth.
    :returns: User ID string, or ``None`` if no auth provider.
    """
    if auth_provider is None:
        return None
    return auth_provider.get_user_id(request)


def attribution_user(user_id: str | None) -> str | None:
    """Map an authenticated identity to its per-message attribution actor.

    Drops the reserved single-user ``"local"`` sentinel — it is not a
    distinct human actor, so recording it as ``created_by`` would label
    every bubble ``"local"``; every other identity passes through.

    :param user_id: Authenticated id from :func:`get_user_id`, e.g.
        ``"alice@example.com"``, ``"local"``, or ``None``.
    :returns: ``None`` for ``"local"`` / ``None`` input; else ``user_id``.
    """
    if user_id == RESERVED_USER_LOCAL:
        return None
    return user_id


def is_session_owner(
    user_id: str | None,
    conversation: Conversation,
    *,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> bool:
    """Whether *user_id* holds the owner grant on *conversation*'s root session.

    Unlike :func:`check_session_access` there is no admin bypass; a sub-agent
    belongs to its root's owner, as it does there. With auth or permissions
    off, every caller is the owner.

    :param user_id: The caller, e.g. ``"alice@example.com"``, or ``None``.
    :param conversation: The session to check, e.g. a side chat's parent.
    :param auth_provider: The server's auth provider, ``None`` when auth is off.
    :param permission_store: Store for grant lookups, or ``None``.
    :returns: ``True`` for the owner of the session's root.
    """
    return is_root_owner(
        user_id,
        conversation.root_conversation_id,
        auth_provider=auth_provider,
        permission_store=permission_store,
    )


def is_root_owner(
    user_id: str | None,
    root_conversation_id: str,
    *,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> bool:
    """Whether *user_id* holds the owner grant on the top-level session *root_conversation_id*.

    :func:`is_session_owner` for a caller that has only the root's id.
    """
    if auth_provider is None or permission_store is None:
        return True
    if user_id is None:
        return False
    grant = permission_store.get(user_id, root_conversation_id)
    return grant is not None and level_satisfies(grant.level, LEVEL_OWNER)


def require_user(
    request: Request,
    auth_provider: AuthProvider | None,
) -> str | None:
    """Extract user identity, raising 401 if missing in multi-user mode.

    :param request: The incoming FastAPI request.
    :param auth_provider: The auth provider, or ``None`` to skip auth.
    :returns: User ID string, or ``None`` if no auth provider.
    :raises OmnigentError: 401 if the provider returns ``None``.
    """
    if auth_provider is None:
        return None
    user_id = auth_provider.get_user_id(request)
    if user_id is None:
        raise OmnigentError(
            "Authentication required",
            code=ErrorCode.UNAUTHORIZED,
        )
    return user_id


@project_policy_read_scope()
def _require_access_sync(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    *,
    read_conversation: bool = False,
    ancestry: dict[str, Conversation | None] | None = None,
) -> Conversation | None:
    """Synchronous core of :func:`require_access`.

    Lives in its own function so the async wrapper below can
    dispatch it to a worker thread via :func:`asyncio.to_thread`.
    Direct callers are limited to non-async contexts (background
    workflows, tests); production async routes use the async
    wrapper.

    :param user_id: The authenticated user, or ``None`` to skip.
    :param conversation_id: The session to check.
    :param required_level: Minimum numeric level needed.
    :param permission_store: Permission store, or ``None`` to skip.
    :param conversation_store: Conversation store for sub-agent lookups.
    :param read_conversation: Read the session's row here, just before the
        check that would otherwise read it, and return it for the caller to
        reuse. The caller's grants are read live either way.
    :param ancestry: Request-scoped conversation rows to collect and reuse.
    :returns: The session's row when *read_conversation* is set and the
        server has permissions, else ``None``.
    :raises OmnigentError: 403 if insufficient level, 404 if no
        access at all.
    """
    _require_persisted_session_id(conversation_id)
    if permission_store is None:
        return None
    if user_id is None:
        raise OmnigentError(
            "Authentication required",
            code=ErrorCode.UNAUTHORIZED,
        )
    conversation = (
        conversation_store.get_conversation(conversation_id) if read_conversation else None
    )
    # A row found under a different spelling of the id is still the caller's,
    # but the check reads its own by the spelling it was given.
    checked = conversation if conversation is None or conversation.id == conversation_id else None
    if check_session_access(
        user_id,
        conversation_id,
        required_level,
        permission_store,
        conversation_store,
        checked,
        ancestry=ancestry,
    ):
        return conversation
    # Distinguish "has some access but not enough" from "no access at all".
    has_any = check_session_access(
        user_id,
        conversation_id,
        1,
        permission_store,
        conversation_store,
        checked,
        ancestry=ancestry,
    )
    if has_any:
        level_name = _LEVEL_NAMES.get(required_level, str(required_level))
        raise OmnigentError(
            f"{user_id!r} needs {level_name} permission on session {conversation_id!r}",
            code=ErrorCode.FORBIDDEN,
        )
    raise OmnigentError(
        "Conversation not found",
        code=ErrorCode.NOT_FOUND,
    )


async def require_access(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    *,
    read_conversation: bool = False,
    ancestry: dict[str, Conversation | None] | None = None,
) -> Conversation | None:
    """Check permission, raising 403 or 404 on failure.

    Async wrapper over :func:`_require_access_sync` that routes
    the synchronous permission-store reads through
    :func:`asyncio.to_thread`, keeping the event-loop thread
    unblocked while the DB call runs.

    If the user has *some* access to the session but not enough,
    returns 403 with an actionable message. If the user has no
    access at all, returns 404 to avoid leaking session existence.

    :param user_id: The authenticated user, or ``None`` to skip.
    :param conversation_id: The session to check.
    :param required_level: Minimum numeric level needed.
    :param permission_store: Permission store, or ``None`` to skip.
    :param conversation_store: Conversation store for sub-agent lookups.
    :param read_conversation: Also return the session's row the check
        authorized on, for the caller to reuse.
    :param ancestry: Request-scoped conversation rows to collect and reuse.
    :returns: The session's row when *read_conversation* is set and the
        server has permissions, else ``None``.
    :raises OmnigentError: 403 if insufficient level, 404 if no
        access at all.
    """
    return await asyncio.to_thread(
        _require_access_sync,
        user_id,
        conversation_id,
        required_level,
        permission_store,
        conversation_store,
        read_conversation=read_conversation,
        ancestry=ancestry,
    )


def _get_permission_level_sync(
    user_id: str | None,
    conversation_id: str,
    permission_store: PermissionStore | None,
) -> int | None:
    """Synchronous core of ``get_permission_level``.

    Delegates to ``PermissionStore.get_permission_level()``.

    :param user_id: The authenticated user, or ``None``.
    :param conversation_id: The session to check.
    :param permission_store: Permission store, or ``None`` to skip.
    :returns: Numeric level (1/2/3), or ``None``.
    """
    if permission_store is None or user_id is None:
        return None
    return permission_store.get_permission_level(user_id, conversation_id)


async def get_permission_level(
    user_id: str | None,
    conversation_id: str,
    permission_store: PermissionStore | None,
) -> int | None:
    """Return the user's numeric permission level, or ``None``.

    Async wrapper over :func:`_get_permission_level_sync` that
    routes the synchronous permission-store reads through
    :func:`asyncio.to_thread`.

    Returns ``None`` when permissions are disabled or the user is
    unauthenticated. Returns ``3`` (manage) for admin users.
    Used to populate the ``permission_level`` field on session
    responses so the UI knows what to enable/disable.

    :param user_id: The authenticated user, or ``None``.
    :param conversation_id: The session to check.
    :param permission_store: Permission store, or ``None`` to skip.
    :returns: Numeric level (1/2/3), or ``None``.
    """
    return await asyncio.to_thread(
        _get_permission_level_sync,
        user_id,
        conversation_id,
        permission_store,
    )


@dataclasses.dataclass(frozen=True)
class SessionAccess:
    """Result of authorizing a caller against a session in one pass.

    Returned by :func:`require_access_and_level` so a snapshot route can
    reuse both the displayed permission level and the already-fetched
    conversation row instead of re-reading them.

    :param level: The caller's numeric permission level for UI display
        (mirrors :func:`get_permission_level`), or ``None`` when
        permissions are disabled.
    :param conversation: The conversation fetched while authorizing, ready
        to thread into the snapshot builder so it isn't re-read. ``None``
        when permissions are disabled (no lookup happened) or for admins
        (who bypass the conversation lookup) — callers fall back to their
        own fetch in those cases.
    :param user_grant_level: The caller's own grant on the session, as authorizing
        read it, or ``None`` with no grant or no permissions.
    """

    level: int | None
    conversation: Conversation | None
    user_grant_level: int | None = None


def _with_live_root_level(
    user_id: str | None,
    conv: Conversation,
    level: int | None,
    walked: dict[str, Conversation | None],
    root_levels: dict[str, tuple[int | None, int | None]],
    permission_store: PermissionStore,
) -> int | None:
    """*level* on sub-agent *conv*, raised to its root's when a live Factory project governs it."""
    root = conv
    while root is not None and root.parent_conversation_id is not None:
        root = walked.get(root.parent_conversation_id)
    if (
        root is None
        or root.project_id is None
        or not permission_store.factory_projects([root.project_id])
    ):
        return level
    if root.id not in root_levels:
        # Main's uncached check decided access; the root's level is read only to show it.
        access = permission_store.resolve_access(user_id, root.id)
        access = permission_store.filter_session_access(
            user_id, root.id, access, project_id=root.project_id, factory_project=True
        )
        own = resolved_level(access)
        root_levels[root.id] = (own, project_level(user_id, root, own))
    levels = [found for found in (level, *root_levels[root.id]) if found is not None]
    return max(levels, key=level_rank, default=None)


@project_policy_read_scope()
def require_access_and_level_sync(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    *,
    label_keys: tuple[str, ...] | None = None,
    loaded: Conversation | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> SessionAccess:
    """Synchronous core of :func:`require_access_and_level`.

    Callable directly from a worker thread so a route can run it inside its
    own :func:`shared_read_scope` alongside the other reads of the request
    (the nested scope here then reuses the caller's checkout).

    Folds :func:`_require_access_sync` and :func:`_get_permission_level_sync`
    into a single resolution: one :meth:`PermissionStore.resolve_access`
    round-trip yields the admin flag and both grants, from which the access
    decision and the displayed level are derived without re-querying. The
    conversation is read at most once (and only for non-admin callers), then
    reused for both the sub-agent parent check and the snapshot.

    Behaviour is identical to calling ``require_access`` followed by
    ``get_permission_level``: the displayed level combines direct and capped
    public grants (no parent walk), while the access decision walks sub-agent
    parents and yields 403 vs 404 the same way.

    :param user_id: The authenticated user, or ``None`` to skip.
    :param conversation_id: The session to check, e.g. ``"conv_abc123"``.
    :param required_level: Minimum numeric level needed (1=read, 2=edit,
        3=manage, 4=owner).
    :param permission_store: Permission store, or ``None`` to skip auth.
    :param conversation_store: Conversation store for sub-agent lookups.
    :param loaded: Target from this request, with the requested labels. Grants are read live.
    :param ancestry: Request-scoped rows to collect: the session and, for a
        sub-agent, the parents its access walked, read with *label_keys*.
    :returns: A :class:`SessionAccess` with the level and (for non-admin
        callers) the fetched conversation.
    :raises OmnigentError: 401 unauthenticated, 403 insufficient level,
        404 no access at all / conversation not found.
    """
    _require_persisted_session_id(conversation_id)
    if loaded is not None and loaded.id != conversation_id:
        raise ValueError("Conversation id mismatch")
    if permission_store is None:
        return SessionAccess(level=None, conversation=None)
    if user_id is None:
        raise OmnigentError(
            "Authentication required",
            code=ErrorCode.UNAUTHORIZED,
        )

    # One read-only burst: the permission resolve, the conversation lookup,
    # and any parent-chain walk all share a single pool checkout instead of
    # one per store call. On the per-streamed-event path this is re-run for a
    # session whose data is stable for the turn, so the checkout — plus
    # ``pool_pre_ping`` — is the cost that matters.
    with shared_read_scope():
        # Single round-trip: admin flag + the user's and public grants on the
        # conversation the caller asked about, without a parent walk for display.
        access = permission_store.resolve_access(user_id, conversation_id)
        level = resolved_level(access)

        # Admins bypass the conversation lookup entirely (mirrors
        # check_session_access's admin short-circuit, which never reads the
        # conversation). A missing conversation is left for the snapshot builder
        # to 404 on, exactly as today.
        if effective_admin(access.is_admin):
            report_authorized(user_id, conversation_id, required_level)
            return SessionAccess(
                level=level, conversation=None, user_grant_level=access.user_grant_level
            )

        conv = loaded or (
            conversation_store.get_conversation(conversation_id)
            if label_keys is None
            else conversation_store.get_conversation(conversation_id, label_keys=label_keys)
        )
        if conv is None:
            raise OmnigentError(
                "Conversation not found",
                code=ErrorCode.NOT_FOUND,
            )
        if ancestry is not None:
            ancestry[conv.id] = conv

        # A filed top-level session's own grants pass the store's Factory filter.
        if conv.parent_conversation_id is None and conv.project_id is not None:
            access = permission_store.filter_session_access(
                user_id, conv.id, access, project_id=conv.project_id
            )
            level = resolved_level(access)
        via_project: int | None = None
        if conv.parent_conversation_id is None:
            # Top-level session: the access-governing grant lives on this same
            # conversation, so reuse the rows already fetched, then add its project's.
            via_project = project_level(user_id, conv, level)
            # A Comment grant's raw level (5) is above every project level, so rank levels.
            if via_project is not None:
                level = via_project if level is None else max(level, via_project, key=level_rank)
            allowed = resolved_allows(access, required_level) or level_satisfies(
                via_project, required_level
            )
        else:
            # Sub-agent: access delegates to the parent chain. Defer to the
            # canonical recursive checker (its own reads); sub-agents are rare
            # and the parent's grants are a different conversation's rows.
            gated = factory_session_policy_enabled() and not level_satisfies(level, LEVEL_OWNER)
            walked = {} if ancestry is None and gated else ancestry
            # Only the caller's own flag lets the walk decide from the root's cached level reads.
            own_flag = user_id is not None and factory_session_policy_enabled_for(user_id)
            root_levels: dict[str, tuple[int | None, int | None]] = {}
            allowed = check_session_access(
                user_id,
                conv.parent_conversation_id,
                required_level,
                permission_store,
                conversation_store,
                label_keys=label_keys,
                ancestry=walked,
                root_levels=root_levels if gated and own_flag else None,
            )
            if allowed and gated and walked is not None:
                level = _with_live_root_level(
                    user_id, conv, level, walked, root_levels, permission_store
                )
        if allowed:
            report_authorized(user_id, conversation_id, required_level)
            return SessionAccess(
                level=level, conversation=conv, user_grant_level=access.user_grant_level
            )

        # Denied — distinguish "has some access but not enough" (403) from
        # "no access at all" (404, to avoid leaking session existence).
        if conv.parent_conversation_id is None:
            has_any = resolved_allows(access, 1) or via_project is not None
        else:
            has_any = check_session_access(
                user_id,
                conv.parent_conversation_id,
                1,
                permission_store,
                conversation_store,
                label_keys=label_keys,
                ancestry=ancestry,
            )
    if has_any:
        level_name = _LEVEL_NAMES.get(required_level, str(required_level))
        raise OmnigentError(
            f"{user_id!r} needs {level_name} permission on session {conversation_id!r}",
            code=ErrorCode.FORBIDDEN,
        )
    raise OmnigentError(
        "Conversation not found",
        code=ErrorCode.NOT_FOUND,
    )


async def require_access_and_level(
    user_id: str | None,
    conversation_id: str,
    required_level: int,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    *,
    label_keys: tuple[str, ...] | None = None,
    loaded: Conversation | None = None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> SessionAccess:
    """Authorize a caller and resolve their display level in one threaded pass.

    Combines :func:`require_access` and :func:`get_permission_level` so a
    GET-snapshot route makes a single set of permission reads (one
    :meth:`PermissionStore.resolve_access` + at most one conversation read)
    instead of the ~5-6 separate store round-trips the two helpers issued
    independently. On a remote DB those round-trips dominate the snapshot's
    fixed cost. Async wrapper over :func:`require_access_and_level_sync`,
    routed through :func:`asyncio.to_thread` to keep the event loop unblocked.

    :param user_id: The authenticated user, or ``None`` to skip.
    :param conversation_id: The session to check, e.g. ``"conv_abc123"``.
    :param required_level: Minimum numeric level needed (1=read, 2=edit,
        3=manage, 4=owner).
    :param permission_store: Permission store, or ``None`` to skip auth.
    :param conversation_store: Conversation store for sub-agent lookups.
    :param loaded: Target from this request, with the requested labels. Grants are read live.
    :param ancestry: Request-scoped rows to collect, as on the sync core.
    :returns: A :class:`SessionAccess` (level + fetched conversation).
    :raises OmnigentError: 401 / 403 / 404 as documented on the sync core.
    """
    return await asyncio.to_thread(
        require_access_and_level_sync,
        user_id,
        conversation_id,
        required_level,
        permission_store,
        conversation_store,
        label_keys=label_keys,
        loaded=loaded,
        ancestry=ancestry,
    )


def get_session_owner_id(
    conversation_id: str,
    permission_store: PermissionStore | None,
) -> str | None:
    """Return the user_id of the session owner, or ``None``.

    :param conversation_id: The session to look up.
    :param permission_store: Permission store, or ``None`` to skip.
    :returns: Owner's user_id, or ``None``.
    """
    if permission_store is None:
        return None
    grants, _ = permission_store.list_for_session(conversation_id, limit=1000)
    for g in grants:
        if g.level == LEVEL_OWNER:
            return g.user_id
    return None


def _can_mutate_agent(
    user_id: str | None,
    agent: Agent,
    permission_store: PermissionStore | None,
) -> bool:
    """Whether the caller satisfies the agent-ownership mutation gate."""
    if permission_store is None or local_single_user_enabled():
        return True
    if user_id is not None and effective_admin(permission_store.is_admin(user_id)):
        return True
    return agent.created_by is not None and user_id == agent.created_by


def can_mutate_session_agent(
    user_id: str | None,
    conversation_id: str,
    agent: Agent,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    *,
    conversation: Conversation | None = None,
) -> bool:
    """Return whether the caller may mutate this session's agent bundle.

    The capability requires both effective session ownership (including a
    child session's parent chain) and ownership of the bound agent. It mirrors
    the two authorization gates used by bundle and MCP mutations, while
    preserving auth-disabled, local-single-user, and administrator behavior.

    :param user_id: The authenticated caller, or ``None`` when auth is off.
    :param conversation_id: Session whose agent would be mutated.
    :param agent: Agent bound to the session.
    :param permission_store: Permission store, or ``None`` when auth is off.
    :param conversation_store: Store used for parent-chain resolution.
    :param conversation: Optional already-loaded authoritative session row.
    :returns: ``True`` when both mutation gates allow the caller.
    """
    if agent.session_id is None:
        return False
    if permission_store is None:
        return True
    if not check_session_access(
        user_id,
        conversation_id,
        LEVEL_OWNER,
        permission_store,
        conversation_store,
        conversation=conversation,
    ):
        return False
    return _can_mutate_agent(user_id, agent, permission_store)


def require_agent_owner(
    user_id: str | None,
    agent: Agent,
    permission_store: PermissionStore | None,
) -> None:
    """Authorize mutation of a session-scoped agent: owner or admin only.

    A session-scoped agent's bundle carries code that later runs with the
    runner's authority, so only the user who created it (or a workspace
    admin) may replace or edit it. A ``LEVEL_EDIT`` grant on the *request's*
    session is deliberately insufficient: session sharing hands out EDIT to
    collaborators, and agent reuse lets several sessions with different owners
    reference one agent row.

    A legacy row (``created_by`` NULL — created before ownership tracking, or
    minted by a switch) records no trustworthy owner, and the reverse lookup to
    an owning session is not dependable (reuse spreads the agent across roots,
    and sessions can be deleted). Such rows are therefore admin-only: the owner
    regains a mutable agent by re-uploading the bundle, which creates a fresh
    row stamped with their identity.

    Assumes the caller already rejected template agents (``session_id is
    None``) as read-only, so this only sees session-scoped agents.

    :param user_id: The authenticated caller, or ``None`` when auth is off.
    :param agent: The session-scoped agent being mutated. Its ``created_by``
        is the authoritative owner when set; a ``None`` value is admin-only.
    :param permission_store: Permission store, or ``None`` when auth is off.
    :raises OmnigentError: 403 when the caller is neither the owner nor an
        admin.
    """
    # Auth disabled, local single-user, and workspace admins bypass.
    if _can_mutate_agent(user_id, agent, permission_store):
        return
    # Legacy / unowned row: admins only (handled above); everyone else denied.
    if agent.created_by is None:
        raise OmnigentError(
            f"agent {agent.id!r} predates ownership tracking; it can only be "
            "updated by an admin, or re-uploaded by its owner",
            code=ErrorCode.FORBIDDEN,
        )
    # Explicit owner.
    if user_id is not None and user_id == agent.created_by:
        return
    raise OmnigentError(
        f"{user_id!r} is not the owner of agent {agent.id!r}",
        code=ErrorCode.FORBIDDEN,
    )
