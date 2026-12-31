"""Share a space with people and groups (``/v1/spaces/{id}/permissions``).

Modeled on the workflow share routes. Whoever manages the space (its owner, or
someone granted Can manage) may list, grant or revoke, and agents may not call
these routes. Grants are Can view (read), Can edit (records and versions) or Can
manage, and never public. While the ``space_sharing`` feature is off, grants are
refused but listing and revoking still work, so existing shares can be seen and ended.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, StrictBool, StrictInt, StrictStr

from omnigent.db.account_authority import target_account_scope
from omnigent.debug_logging import add_audit_attrs
from omnigent.entities import SpacePermission
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes.scheduled_task_permissions import (
    display_names_or_ids,
    request_from_agent,
)
from omnigent.server.session_sharing import (
    SPACE_EXTRA_READ_ONLY_LEVELS,
    SPACE_GRANT_LEVELS,
    SPACE_GRANT_LEVELS_BY_MODE,
    is_reserved_grantee,
    require_sharing_mode_allows_grant,
)
from omnigent.spaces.access import SpaceAccess
from omnigent.spaces.service import space_share_mode
from omnigent.stores.permission_store import (
    MAX_GRANTS_PAGE_SIZE,
    PermissionStore,
    require_grantee_id_fits,
    space_sharing_unsupported,
)
from omnigent.stores.space_store import NotFound, Space, SpaceStore, is_space_id

_logger = logging.getLogger(__name__)


def _log_revoke_failure(task: asyncio.Future[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        _logger.warning("a space grant revoke failed", exc_info=task.exception())


class SpacePermissionObject(BaseModel):
    """
    One grant on a space.

    :param user_id: The grantee's canonical ID, e.g. ``"alice@example.com"``.
    :param space_id: The space.
    :param level: ``0`` (Can use as template), ``1`` (Can view), ``2`` (Can edit) or
        ``3`` (Can manage).
    :param display_name: The grantee's name for display; the ID when the server
        has no other name.
    """

    user_id: str
    space_id: str
    level: int
    display_name: str


class SpaceGrantRequest(BaseModel):
    """
    Body of ``PUT /v1/spaces/{id}/permissions``.

    :param user_id: The user or group to share with, e.g. ``"alice@example.com"``;
        surrounding whitespace is ignored.
    :param level: ``0`` (Can use as template), ``1`` (Can view), ``2`` (Can edit) or
        ``3`` (Can manage), as an
        integer.
    :param ensure_minimum: Keep a higher existing grant instead of lowering it.
    """

    user_id: StrictStr
    level: StrictInt
    ensure_minimum: StrictBool = False


class SpacePermissionList(BaseModel):
    """One page of a space's grants, ordered by ``user_id``."""

    permissions: list[SpacePermissionObject]
    next_cursor: str | None


def stores_space_grants(permission_store: PermissionStore | None) -> bool:
    """Whether the server keeps space grants, so spaces can be shared."""
    return permission_store is not None and permission_store.supports_space_grants


def _grantee_to_remove(store: PermissionStore, space_id: str, user_id: str) -> str:
    """The spelling under which the space holds *user_id*'s grant, as for workflows.

    As given when that holds a grant, as a listed ID does, so a store that renames or
    refuses the principal since can't block the removal. Otherwise the store's
    canonical form, or as given when the lookup fails. IDs are matched exactly, as
    authorization matches them, so ``UserA`` and ``usera`` stay separate principals.
    """
    if store.resolve_space_access([user_id], space_id) is not None:
        return user_id
    try:
        [(grantee, _)] = store.validate_grants([(user_id, LEVEL_READ)])
    except Exception:
        _logger.warning(
            "could not resolve %r to remove it; using it as given", user_id, exc_info=True
        )
        return user_id
    return grantee


def _permission_object(grant: SpacePermission, names: dict[str, str]) -> SpacePermissionObject:
    return SpacePermissionObject(
        user_id=grant.user_id,
        space_id=grant.space_id,
        level=grant.level,
        display_name=names.get(grant.user_id, grant.user_id),
    )


def register_space_permissions_routes(
    router: APIRouter,
    *,
    space_store: SpaceStore,
    space_access: SpaceAccess,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    on_access_revoked: Callable[[Request, str], None] | None = None,
) -> None:
    """Register the space share routes on the spaces *router*.

    :param on_access_revoked: Called with the request and the space ID after a revoke is
        committed, so the sockets of the viewers who lost read access are closed at once.
        A grant never removes read access, so grants call nothing.
    """

    def require_sharing(request: Request) -> PermissionStore:
        """Refuse an agent, then a server that cannot keep space grants."""
        if request_from_agent(request):
            raise OmnigentError(
                "Agents cannot view or change who a space is shared with",
                code=ErrorCode.FORBIDDEN,
            )
        if not stores_space_grants(permission_store):
            raise space_sharing_unsupported()
        assert permission_store is not None
        return permission_store

    def require_granting(request: Request) -> PermissionStore:
        """:func:`require_sharing`, and refuse new or changed grants while space sharing is off."""
        store = require_sharing(request)
        if not request.app.state.space_sharing_available():
            raise space_sharing_unsupported()
        return store

    def load_manageable(request: Request, space_id: str) -> Space:
        """The space, once the caller may manage it. Blocking.

        :raises NotFound: When the caller cannot read it.
        :raises OmnigentError: ``FORBIDDEN`` when they can read but not manage it.
        """
        viewer = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        space = space_store.get(space_id) if is_space_id(space_id) else None
        permissions = space_access.permissions(viewer, space) if space else None
        if space is None or permissions is None or not permissions.read:
            raise NotFound("Space not found")
        if not permissions.manage:
            raise OmnigentError(
                "Only someone who manages this space can share it", code=ErrorCode.FORBIDDEN
            )
        return space

    @router.get("/spaces/{space_id}/permissions", response_model=SpacePermissionList)
    async def list_space_permissions(
        request: Request,
        space_id: str,
        limit: int = Query(default=100, ge=1, le=MAX_GRANTS_PAGE_SIZE),
        after: str | None = Query(default=None, description="Cursor: user_id to start after"),
    ) -> SpacePermissionList:
        """List the grants on a space the caller manages. The owner holds no grant.

        :raises OmnigentError: 403 for an agent, a server that cannot keep space
            grants or a caller who cannot manage it; the space 404 otherwise.
        """
        store = require_sharing(request)
        space = await asyncio.to_thread(load_manageable, request, space_id)
        grants, next_cursor = await asyncio.to_thread(
            store.list_for_space, space.id, limit=limit, after_user_id=after
        )
        names = await asyncio.to_thread(display_names_or_ids, store, [g.user_id for g in grants])
        return SpacePermissionList(
            permissions=[_permission_object(grant, names) for grant in grants],
            next_cursor=next_cursor,
        )

    @router.put(
        "/spaces/{space_id}/permissions",
        response_model=SpacePermissionObject,
        dependencies=[Depends(require_trusted_origin)],
    )
    async def grant_space_permission(
        request: Request, space_id: str, body: SpaceGrantRequest
    ) -> SpacePermissionObject:
        """Share a space with a user or group at Can view, Can edit or Can manage.

        Replaces an existing grant, or keeps a higher one with ``ensure_minimum``.
        Auto-creates the grantee user if they don't exist yet.

        :raises OmnigentError: 403 for an agent, the sharing policy, a server that
            cannot share spaces (including while the ``space_sharing`` feature is off)
            or a caller who cannot manage it; 400 for an empty or over-long ID, the
            owner, ``__public__`` or the local user.
        """
        # A deployment's feature gate may read it over the network, so check it off the loop.
        store: PermissionStore = await asyncio.to_thread(require_granting, request)
        space = await asyncio.to_thread(load_manageable, request, space_id)
        # IDs come from people typing them; whitespace around one is never part of it.
        user_id = body.user_id.strip()
        if not user_id:
            raise OmnigentError(
                "Name a user or group to share the space with", code=ErrorCode.INVALID_INPUT
            )
        # Before any write: ensure_user would otherwise fail or leave a user row.
        require_grantee_id_fits(user_id)
        if body.level not in SPACE_GRANT_LEVELS:
            raise OmnigentError(
                "Spaces are shared at Can use as template (0), Can view (1), Can edit (2) "
                "or Can manage (3)",
                code=ErrorCode.INVALID_INPUT,
            )
        # A space has no working directory, so a restricted mode only limits the level.
        await asyncio.to_thread(
            require_sharing_mode_allows_grant,
            request.app.state,
            level=body.level,
            load_workspace=lambda: None,
            # Template use gives less than Can view, so read-only sharing allows it too.
            also_read_only=SPACE_EXTRA_READ_ONLY_LEVELS,
        )
        [(grantee, level)] = await asyncio.to_thread(
            store.validate_grants, [(user_id, body.level)]
        )
        grantee = grantee.strip()
        # On the canonical ID, which is how the store names the owner and the public.
        if grantee == space.owner_id:
            raise OmnigentError(
                "A space's owner cannot be granted access to it", code=ErrorCode.INVALID_INPUT
            )
        # Variants too, before ensure_user could add a user row for one.
        if is_reserved_grantee(grantee) or grantee in store.public_grantees():
            raise OmnigentError(
                "Spaces cannot be shared publicly or with the local user; name a user or group",
                code=ErrorCode.INVALID_INPUT,
            )
        target = await asyncio.to_thread(store.get_user, grantee)

        def grant_in_mode() -> SpacePermission:
            # Under the space's lifecycle lock, which a change of share mode also takes, so a
            # grant never lands in the other mode: a Can view grant on a space that just
            # became a template would reach its data.
            with space_store.space_files(space.id).exclusive("lifecycle") as held:
                if not held:
                    raise OmnigentError("The space is busy; try again", code=ErrorCode.CONFLICT)
                mode = space_share_mode(space_store, space)
                if level not in SPACE_GRANT_LEVELS_BY_MODE[mode]:
                    raise OmnigentError(
                        "This space is shared as a template, so every grant is Can use as "
                        "template (0)"
                        if mode == "template"
                        else "This space is shared as a space: Can view (1), Can edit (2) or "
                        "Can manage (3). Share it as a template to grant Can use as template.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                store.ensure_user(grantee)
                return store.grant_for_space(
                    grantee, space.id, level, ensure_minimum=body.ensure_minimum
                )

        with target_account_scope(grantee, target.account_generation if target else None):
            grant = await asyncio.to_thread(grant_in_mode)
        # A deletion that ran meanwhile already forgot the space's grants; drop this one
        # too, so no grant outlives its space.
        if await asyncio.to_thread(space_store.get, space.id) is None:
            await asyncio.to_thread(store.delete_for_space, space.id)
            raise NotFound("Space not found")
        add_audit_attrs(target_user_id=grantee, level=grant.level)
        # The grant is committed, so a failed name lookup must not fail the request.
        names = await asyncio.to_thread(display_names_or_ids, store, [grant.user_id])
        return _permission_object(grant, names)

    @router.delete(
        # The rest of the path, since grantee IDs may contain slashes.
        "/spaces/{space_id}/permissions/{target_user_id:path}",
        status_code=204,
        response_model=None,
        dependencies=[Depends(require_trusted_origin)],
    )
    async def revoke_space_permission(
        request: Request, space_id: str, target_user_id: str
    ) -> Response:
        """Stop sharing a space with a user or group. Idempotent: 204 when they hold none.

        :raises OmnigentError: 403 for an agent, a server that cannot keep space
            grants or a caller who cannot manage it; the space 404 otherwise.
        """
        store = require_sharing(request)
        space = await asyncio.to_thread(load_manageable, request, space_id)
        add_audit_attrs(target_user_id=target_user_id)
        grantee = await asyncio.to_thread(_grantee_to_remove, store, space.id, target_user_id)
        add_audit_attrs(target_user_id=grantee)

        async def revoke_and_invalidate() -> None:
            # Once the revoke commits, schedule its socket re-check even if the request is
            # cancelled.
            await asyncio.to_thread(store.revoke_for_space, grantee, space.id)
            if on_access_revoked is not None:
                on_access_revoked(request, space.id)

        revoking = asyncio.ensure_future(revoke_and_invalidate())
        # A cancelled request leaves the task running; its failure is still logged.
        revoking.add_done_callback(_log_revoke_failure)
        await asyncio.shield(revoking)
        return Response(status_code=204)
