"""Share an automation with people and groups (``/v1/scheduled-tasks/{id}/permissions``).

Mirrors the session share routes. Only the automation's owner may list, grant or
revoke, and agents may not call these routes. Grants are Read only and never public.
A grant syncs a continue-session automation's session right away, best-effort; the
next run's sync is the backstop. A revoke removes the person from that session
before it deletes their automation grant, so a failed revoke is retried by repeating
the DELETE. Granting needs ``automations_v2``; listing and revoking only need a store
that keeps grants, since runs apply them under either scheduler.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from starlette.requests import HTTPConnection

from omnigent.db.account_authority import (
    account_generation,
    current_account_user,
    target_account_scope,
)
from omnigent.debug_logging import add_audit_attrs
from omnigent.entities import Project, ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.managed_tasks import manager_ownership_policy
from omnigent.factory.slack_trigger import manager_marker_policy
from omnigent.inner._subprocess_lifecycle import await_cleanup_task
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import (
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
    canonical_grantee_id,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.managed_hosts import is_repo_workspace
from omnigent.server.scheduled.run_sharing import (
    is_managed_run_session,
    revoke_from_task_session,
    sync_task_session,
)
from omnigent.server.schemas import GrantPermissionRequest
from omnigent.server.session_sharing import (
    SCHEDULED_TASK_GRANT_LEVELS,
    is_reserved_grantee,
    require_sharing_mode_allows_grant,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY
from omnigent.stores.permission_store import (
    MAX_GRANTS_PAGE_SIZE,
    PermissionStore,
    require_grantee_id_fits,
    scheduled_task_sharing_unsupported,
)
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

# Fields that decide where an automation's runs happen, and so what its grantees see.
_TARGET_FIELDS = ("session_id", "host_id", "workspace", "execution_target")
# Why an automation its store cannot keep grants for can't be shared; the web app says the same.
# Sharing and cloning both need automations_v2, so a server that refuses this can clone.
UNSHAREABLE_AUTOMATION_MESSAGE = "This is a legacy automation. Clone it, then share the copy."


class ScheduledTaskPermissionObject(BaseModel):
    """
    One grant on an automation.

    :param user_id: The grantee's canonical ID, e.g. ``"alice@example.com"``.
    :param scheduled_task_id: The automation.
    :param level: Numeric permission level; automations grant ``1`` (read) only.
    :param display_name: The grantee's name for display; the ID when the server
        has no other name.
    """

    user_id: str
    scheduled_task_id: str
    level: int
    display_name: str


class ScheduledTaskPermissionList(BaseModel):
    """One page of an automation's grants, ordered by ``user_id``."""

    permissions: list[ScheduledTaskPermissionObject]
    next_cursor: str | None


def request_from_agent(request: HTTPConnection) -> bool:
    """Whether a runner sent this request for an agent tool, not a person."""
    return any(
        header in request.headers
        for header in (ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER)
    )


def scheduled_task_owner_id(user_id: str | None) -> str | None:
    """Use the scheduled-task routes' NULL owner for the local single-user identity."""
    return None if user_id == RESERVED_USER_LOCAL else user_id


@dataclass(frozen=True)
class ConnectionOwner:
    """Who a connection and its watcher belong to: a user, or a verified team."""

    kind: Literal["user", "team"]
    #: A user id (``None`` or the reserved local user for the local owner), or ``owner_team``.
    id: str | None

    @classmethod
    def of(cls, task: ScheduledTask) -> ConnectionOwner:
        """The owner *task* is stored under."""
        if task.owner_team is not None:
            return cls("team", task.owner_team)
        return cls("user", task.user_id)


def owned_by_stored_owner(
    task: ScheduledTask, owner_id: ConnectionOwner | str | None, *, include_deleted: bool = False
) -> bool:
    """Whether the live *task* is stored as *owner_id*'s, without an account generation check.

    A team owner matches only its team's tasks, and a user id only that user's own tasks.
    Include deleted rows only when checking who may replace or retire them.
    """
    if not include_deleted and task.state == "deleted":
        return False
    if isinstance(owner_id, ConnectionOwner):
        if owner_id.kind == "team":
            return owner_id.id is not None and task.owner_team == owner_id.id
        owner_id = scheduled_task_owner_id(owner_id.id)
    return task.owner_team is None and task.user_id == owner_id


def owns_scheduled_task(
    task: ScheduledTask, owner_id: ConnectionOwner | str | None, *, include_deleted: bool = False
) -> bool:
    """Whether *owner_id* (``None`` for the local user) owns the live *task*.

    In accounts mode, a re-registered name does not own the old account's tasks. A team's
    tasks belong to no account, so no account generation is checked for them.
    """
    if not owned_by_stored_owner(task, owner_id, include_deleted=include_deleted):
        return False
    if isinstance(owner_id, ConnectionOwner):
        if owner_id.kind == "team":
            return True
        owner_id = scheduled_task_owner_id(owner_id.id)
    return current_account_user() is None or task.account_generation == account_generation(
        owner_id or RESERVED_USER_LOCAL
    )


ScheduledTaskViewerRole = Literal["owner", "viewer"]


def automation_workspace(task: ScheduledTask, conversation_store: ConversationStore) -> str | None:
    """Where the automation works: its continued session's directory, if any."""
    if task.continues_session:
        assert task.session_id is not None
        session = conversation_store.get_conversation(task.session_id, label_keys=())
        if session is not None:
            return session.workspace
    return task.workspace


def project_automation_read_allowed(request: Request, task: ScheduledTask) -> bool:
    """Keep private watchers and restricted workspaces out of inherited project reads."""
    from omnigent.factory.sharing_policy import factory_sharing_mode

    if manager_marker_policy(task.prompt, "private"):
        return False
    state = request.app.state
    conversations = state.factory.conversation_store
    if conversations is None:
        return False
    try:
        require_sharing_mode_allows_grant(
            SimpleNamespace(sharing_mode=lambda: factory_sharing_mode(state)),
            level=LEVEL_READ,
            load_workspace=lambda: automation_workspace(task, conversations),
            allow_unknown_workspace=is_managed_run_session(
                task, task.host_id, getattr(state, "host_registry", None)
            ),
        )
    except OmnigentError as error:
        if error.code != ErrorCode.FORBIDDEN:
            raise
        return False
    return True


def readable_automation_project(
    request: Request, project_id: str, caller_id: str | None
) -> Project | None:
    """Resolve live project read access for the automation's human viewer."""
    from omnigent.factory.access import project_access

    factory = getattr(request.app.state, "factory", None)
    if caller_id is None or request_from_agent(request) or factory is None:
        return None
    try:
        return project_access(factory, project_id, caller_id).project
    except OmnigentError as error:
        if error.code not in (ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN):
            raise
        return None


def scheduled_task_viewer_role(
    request: Request,
    task: ScheduledTask,
    caller_id: str | None,
    permission_store: PermissionStore | None,
    *,
    include_project: bool = False,
) -> ScheduledTaskViewerRole | None:
    """The caller's role on *task*: its owner, a recipient (``"viewer"``), or neither.

    A recipient holds a grant through any of their principals and may only read.
    Recipients need a person's request, not an agent tool's, on a server that shares
    automations; the local user is only ever an owner. Blocking: call off the loop.

    :param caller_id: The caller, or ``None`` for the local user.
    :returns: The role, or ``None`` when the caller may not see the task.
    """
    if owns_scheduled_task(task, caller_id):
        return "owner"
    if (
        caller_id is None
        or task.state == "deleted"
        or task.kind != "automation"
        or request_from_agent(request)
        or not scheduled_task_sharing_supported(request.app.state, permission_store)
    ):
        return None
    assert permission_store is not None
    principals = permission_store.caller_principals(caller_id)
    if permission_store.resolve_scheduled_task_access(principals, task.id) is not None:
        return "viewer"
    if include_project and task.project_id is not None:
        project = readable_automation_project(request, task.project_id, caller_id)
        if project is not None:
            with request.app.state.factory_owner_scope(project.user_id):
                if owns_scheduled_task(task, project.user_id) and project_automation_read_allowed(
                    request, task
                ):
                    return "viewer"
    return None


def stores_scheduled_task_grants(permission_store: PermissionStore | None) -> bool:
    """Whether the server keeps automation grants, which runs apply under either scheduler."""
    return permission_store is not None and permission_store.supports_scheduled_task_grants


def scheduled_task_sharing_supported(state: Any, permission_store: PermissionStore | None) -> bool:
    """Whether automations can be shared: ``automations_v2`` and a store that keeps grants."""
    return stores_scheduled_task_grants(permission_store) and state.feature_flags.enabled(
        Feature.AUTOMATIONS_V2
    )


def scheduled_task_shareable(permission_store: PermissionStore | None, task_id: str) -> bool:
    """Whether the automation itself can be shared, apart from server-wide support.

    ``/v1/info`` reports server-wide support (:func:`scheduled_task_sharing_supported`),
    so this is only the store's answer, and ``True`` without a store. It does no I/O,
    so a list asks for every row.
    """
    return permission_store is None or permission_store.scheduled_task_shareable(task_id)


def has_scheduled_task_grants(permission_store: PermissionStore | None, task_id: str) -> bool:
    """Whether anyone holds a grant on the automation, in one bounded read."""
    if permission_store is None or not permission_store.supports_scheduled_task_grants:
        return False
    grants, _ = permission_store.list_for_scheduled_task(task_id, limit=1)
    return bool(grants)


def scheduled_tasks_with_grants(
    permission_store: PermissionStore | None, task_ids: Collection[str]
) -> frozenset[str]:
    """The ids among *task_ids* that anyone holds a grant on, when the store supports sharing."""
    if permission_store is None or not permission_store.supports_scheduled_task_grants:
        return frozenset()
    return permission_store.scheduled_task_ids_with_grants(task_ids)


def without_legacy_sandbox_workspace(task: ScheduledTask) -> ScheduledTask:
    """*task* as its runs see it, with a managed sandbox's legacy directory pin removed.

    Those pins already run with the provider default, so they read as no workspace.
    """
    if (
        task.execution_target == "managed_sandbox"
        and task.workspace is not None
        and not is_repo_workspace(task.workspace)
    ):
        return replace(task, workspace=None)
    return task


def _retargets(fields: Mapping[str, object], task: ScheduledTask) -> bool:
    """Whether saving *fields* changes where *task*'s runs happen."""

    def changed(name: str) -> bool:
        value = fields.get(name, getattr(task, name))
        # The update keeps the stored target for a null one.
        if name == "execution_target" and value is None:
            return False
        return value != getattr(task, name)

    return any(changed(name) for name in _TARGET_FIELDS)


def _refuse_shared_retarget(
    fields: Mapping[str, object], task: ScheduledTask, permission_store: PermissionStore | None
) -> None:
    if _retargets(fields, task) and has_scheduled_task_grants(permission_store, task.id):
        raise OmnigentError(
            "Agents cannot change the session, host, workspace or execution target of "
            "a shared automation",
            code=ErrorCode.FORBIDDEN,
        )


async def require_agent_keeps_shared_target(
    request: Request,
    fields: Mapping[str, object],
    task: ScheduledTask,
    permission_store: PermissionStore | None,
) -> None:
    """Refuse an agent's update that moves a shared automation's runs somewhere else.

    Its grantees would see the new session, host or workspace, and agents act on
    untrusted input. A person can still make the change. A fast rejection before the
    update; :func:`agent_shared_target_guard` repeats it under the task's lock.

    :param fields: The fields the update writes, after the route derives them, so a
        session cleared by a mode, agent or service change counts.
    :param task: The automation before the update.
    :raises OmnigentError: ``FORBIDDEN`` for such an update.
    """
    if request_from_agent(request):
        await asyncio.to_thread(_refuse_shared_retarget, fields, task, permission_store)


def agent_shared_target_guard(
    request: Request, fields: Mapping[str, object], permission_store: PermissionStore | None
) -> Callable[[ScheduledTask], None] | None:
    """The same refusal as a ``ScheduledTaskStore.update`` guard, for an agent's update.

    It checks the task as locked for the update. Granting locks that row too, so a
    grant either commits before the check and is seen, or waits until the new target
    is saved. For a permission store outside this database, the guard narrows the race
    but cannot serialize grants.

    :returns: The guard, or ``None`` when a person sent the update.
    """
    if not request_from_agent(request):
        return None
    # Compared as the route compares it, so a legacy pin the update clears isn't a move.
    return lambda locked: _refuse_shared_retarget(
        fields, without_legacy_sandbox_workspace(locked), permission_store
    )


async def automation_managing_session(
    session_id: str,
    viewer_id: str | None,
    *,
    conversation_store: ConversationStore,
    scheduled_task_store: ScheduledTaskStore | None,
    permission_store: PermissionStore | None,
) -> ScheduledTask | None:
    """The viewer's continue-session automation that manages this session's sharing.

    An automation manages its session only while it has a grant. Found through the
    server-owned origin label, which a session gets when an automation's run creates
    it; a session picked for an automation carries none, so this returns ``None``.
    Every read is by primary key.

    :param viewer_id: The caller, or ``None`` for the local user.
    :returns: The automation, or ``None``.
    """
    if (
        scheduled_task_store is None
        or permission_store is None
        or not permission_store.supports_scheduled_task_grants
    ):
        return None
    session = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    task_id = session.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) if session is not None else None
    if session is None or not task_id:
        return None
    task = await asyncio.to_thread(scheduled_task_store.get, task_id)
    owner_id = None if viewer_id in (None, RESERVED_USER_LOCAL) else viewer_id
    if (
        task is None
        or not owns_scheduled_task(task, owner_id)
        or not task.continues_session
        or task.session_id != session.id
    ):
        return None
    # A run syncs only a session its automation's owner owns.
    owned = await asyncio.to_thread(
        permission_store.check_access,
        task.user_id or RESERVED_USER_LOCAL,
        session.id,
        LEVEL_OWNER,
    )
    if not owned or not await asyncio.to_thread(
        has_scheduled_task_grants, permission_store, task.id
    ):
        return None
    return task


def _continued_session_id(task: ScheduledTask) -> str | None:
    """The session *task*'s next run continues, or ``None`` when it starts one."""
    return task.session_id if task.continues_session else None


def _restore_task_grant(
    store: PermissionStore, user_id: str, task_id: str, generation: str | None
) -> None:
    """Put back a removed automation grant at Read, so repeating the DELETE retries.

    Pinned to *generation*, the grantee's account before the delete, so an account
    registered again since is refused. A failure is logged.
    """
    try:
        with target_account_scope(user_id, generation):
            store.grant_for_scheduled_task(user_id, task_id, LEVEL_READ)
    except Exception:
        _logger.exception("automation %s: could not restore %r's grant", task_id, user_id)


def _grantee_to_remove(store: PermissionStore, task_id: str, user_id: str) -> str:
    """The spelling under which the automation holds *user_id*'s grant.

    As given when that holds a grant, as a listed ID does, so a store that renames or
    refuses the principal since can't block the removal. Otherwise the store's
    canonical form, or as given when the lookup fails.
    """
    if store.resolve_scheduled_task_access([user_id], task_id) is not None:
        return user_id
    try:
        [(grantee, _)] = store.validate_grants([(user_id, LEVEL_READ)])
    except Exception:
        _logger.warning(
            "could not resolve %r to remove it; using it as given", user_id, exc_info=True
        )
        return user_id
    return grantee


def display_names_or_ids(store: PermissionStore, user_ids: Sequence[str]) -> dict[str, str]:
    """The store's display names, or the IDs themselves when the lookup fails."""
    try:
        return store.display_names(user_ids)
    except Exception:
        _logger.exception("could not look up display names for %d users", len(user_ids))
        return {user_id: user_id for user_id in user_ids}


def register_scheduled_task_permissions_routes(
    router: APIRouter,
    *,
    load_owned_task: Callable[[Request, str], ScheduledTask],
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    auth_provider: AuthProvider | None = None,
) -> None:
    """Register the automation share routes on the scheduled-tasks *router*.

    :param load_owned_task: Returns the caller's live automation, or raises the
        not-found error the other automation routes give.
    :param auth_provider: Decides how a typed grantee ID is canonicalized.
    """

    def require_sharing(request: Request, *, granting: bool) -> PermissionStore:
        """Refuse an agent, then a server that cannot keep automation grants.

        Only granting needs ``automations_v2``: runs apply stored grants without it, so
        their owner can still list and remove them.
        """
        if request_from_agent(request):
            raise OmnigentError(
                "Agents cannot view or change who an automation is shared with",
                code=ErrorCode.FORBIDDEN,
            )
        supported = (
            scheduled_task_sharing_supported(request.app.state, permission_store)
            if granting
            else stores_scheduled_task_grants(permission_store)
        )
        if not supported:
            raise scheduled_task_sharing_unsupported()
        assert permission_store is not None
        return permission_store

    async def owned_task(request: Request, scheduled_task_id: str) -> ScheduledTask:
        return await asyncio.to_thread(load_owned_task, request, scheduled_task_id)

    async def sync_session(request: Request, task: ScheduledTask) -> None:
        """Bring a continue-session automation's session in line with its grants now."""
        await sync_task_session(
            task,
            conversation_store=conversation_store,
            permission_store=permission_store,
            app_state=request.app.state,
            host_registry=getattr(request.app.state, "host_registry", None),
        )

    @router.get(
        "/scheduled-tasks/{scheduled_task_id}/permissions",
        response_model=ScheduledTaskPermissionList,
    )
    async def list_scheduled_task_permissions(
        request: Request,
        scheduled_task_id: str,
        limit: int = Query(default=100, ge=1, le=MAX_GRANTS_PAGE_SIZE),
        after: str | None = Query(default=None, description="Cursor: user_id to start after"),
    ) -> ScheduledTaskPermissionList:
        """List the grants on one of the caller's automations with cursor pagination.

        The owner holds no grant and is not listed.

        :param scheduled_task_id: The automation.
        :param limit: Max grants to return (1–1000, default 100).
        :param after: Cursor — user_id to start after (exclusive).
        :returns: ``{"permissions": [...], "next_cursor": str|null}``.
        :raises OmnigentError: 404 when the caller does not own the automation, 403
            for an agent or a server that cannot keep automation grants.
        """
        store = require_sharing(request, granting=False)
        task = await owned_task(request, scheduled_task_id)
        grants, next_cursor = await asyncio.to_thread(
            store.list_for_scheduled_task, task.id, limit=limit, after_user_id=after
        )
        names = await asyncio.to_thread(display_names_or_ids, store, [g.user_id for g in grants])
        return ScheduledTaskPermissionList(
            permissions=[
                ScheduledTaskPermissionObject(
                    user_id=g.user_id,
                    scheduled_task_id=g.scheduled_task_id,
                    level=g.level,
                    display_name=names.get(g.user_id, g.user_id),
                )
                for g in grants
            ],
            next_cursor=next_cursor,
        )

    @router.put(
        "/scheduled-tasks/{scheduled_task_id}/permissions",
        response_model=ScheduledTaskPermissionObject,
    )
    async def grant_scheduled_task_permission(
        request: Request,
        scheduled_task_id: str,
        body: GrantPermissionRequest,
    ) -> ScheduledTaskPermissionObject:
        """Share one of the caller's automations with a user or group.

        Read is the only level, and an automation is never public. A
        continue-session automation's session is shared with them too. Auto-creates
        the grantee user if they don't exist yet.

        :param scheduled_task_id: The automation.
        :param body: The grant request with ``user_id`` and ``level``.
        :returns: The resulting grant.
        :raises OmnigentError: 404 when the caller does not own the automation, 403
            for an agent, a server that cannot share automations, the sharing policy
            or an automation its store cannot keep grants for, 400 for an empty or
            over-long ID, the owner, ``__public__`` or a level other than read.
        """
        store = require_sharing(request, granting=True)
        task = await owned_task(request, scheduled_task_id)
        await asyncio.to_thread(manager_ownership_policy, request, task, "share")
        if not body.user_id.strip():
            raise OmnigentError(
                "Name a user or group to share the automation with",
                code=ErrorCode.INVALID_INPUT,
            )
        # Before any write: ensure_user would otherwise fail or leave a user row.
        require_grantee_id_fits(body.user_id)
        if body.level not in SCHEDULED_TASK_GRANT_LEVELS:
            raise OmnigentError(
                "Automations can only be shared with read access",
                code=ErrorCode.INVALID_INPUT,
            )
        # Off the event loop: the mode callable can read a file, and the restricted
        # mode loads the continued session's workspace.
        await asyncio.to_thread(
            require_sharing_mode_allows_grant,
            request.app.state,
            level=body.level,
            load_workspace=lambda: automation_workspace(task, conversation_store),
            # A sandbox's directory is the server's choice, in a disposable container.
            allow_unknown_workspace=is_managed_run_session(
                task, task.host_id, getattr(request.app.state, "host_registry", None)
            ),
        )
        # After the sharing policy, so sharing off is the reason given, as in the web app.
        if not store.scheduled_task_shareable(task.id):
            raise OmnigentError(UNSHAREABLE_AUTOMATION_MESSAGE, code=ErrorCode.FORBIDDEN)
        grantee = body.user_id
        validate_grants = store.validate_grants
        # An overriding store resolves both people and groups in its own namespace.
        if getattr(validate_grants, "__func__", None) is PermissionStore.validate_grants:
            grantee = canonical_grantee_id(auth_provider, grantee)
        [(grantee, level)] = await asyncio.to_thread(validate_grants, [(grantee, body.level)])
        require_grantee_id_fits(grantee)
        # On the canonical ID, which is how the store names the owner and the public.
        if grantee == (task.user_id or RESERVED_USER_LOCAL):
            raise OmnigentError(
                "An automation's owner cannot be granted access to it",
                code=ErrorCode.INVALID_INPUT,
            )
        # Variants too, before ensure_user could add a user row for one, and the store's
        # public groups, which a sync never revokes.
        if is_reserved_grantee(grantee) or grantee in store.public_grantees():
            raise OmnigentError(
                "Automations cannot be shared publicly or with the local user; name a user "
                "or group",
                code=ErrorCode.INVALID_INPUT,
            )
        target = await asyncio.to_thread(store.get_user, grantee)
        with target_account_scope(grantee, target.account_generation if target else None):
            await asyncio.to_thread(store.ensure_user, grantee)
            perm = await asyncio.to_thread(store.grant_for_scheduled_task, grantee, task.id, level)
        # Reloaded: the grant locks the task, so a retarget since the load is seen and the
        # session its runs now continue is the one shared. Best-effort, like the sync.
        try:
            current = await owned_task(request, scheduled_task_id)
        except Exception:
            _logger.warning(
                "automation %s: could not reload it to share its session", task.id, exc_info=True
            )
        else:
            await sync_session(request, current)
        add_audit_attrs(target_user_id=grantee, level=level)
        # The grant is committed, so a failed name lookup must not fail the request.
        names = await asyncio.to_thread(display_names_or_ids, store, [perm.user_id])
        return ScheduledTaskPermissionObject(
            user_id=perm.user_id,
            scheduled_task_id=perm.scheduled_task_id,
            level=perm.level,
            display_name=names.get(perm.user_id, perm.user_id),
        )

    @router.delete(
        # The rest of the path, since grantee IDs may contain slashes.
        "/scheduled-tasks/{scheduled_task_id}/permissions/{target_user_id:path}",
        status_code=204,
        response_model=None,
    )
    async def revoke_scheduled_task_permission(
        request: Request,
        scheduled_task_id: str,
        target_user_id: str,
    ) -> Response:
        """Stop sharing one of the caller's automations with a user or group.

        They lose a continue-session automation's session first, then the automation
        grant. If the session revoke fails, the request fails and the grant stays, so
        repeating the DELETE retries it. Once the grant is gone they lose that session
        again, and any session the automation started continuing meanwhile; the grant
        is put back if anything after its delete fails or the request is cancelled.
        Sessions of earlier runs of a new-session automation keep their grants.
        Idempotent: 204 without touching anything when they hold no automation grant.
        Works without ``automations_v2``, since runs still apply existing grants.

        :param scheduled_task_id: The automation.
        :param target_user_id: The grantee ID returned by the grant or list response,
            e.g. ``"alice@example.com"``. Stores can resolve other spellings via
            :meth:`PermissionStore.validate_grants`.
        :returns: 204 No Content.
        :raises OmnigentError: 404 when the caller does not own the automation, 403
            for an agent or a server that cannot keep automation grants, 500 when the
            removal cannot finish.
        """
        store = require_sharing(request, granting=False)
        task = await owned_task(request, scheduled_task_id)
        # Audit the requested ID first, in case resolving it fails.
        add_audit_attrs(target_user_id=target_user_id)
        # The stored spelling, so every call below finds the grant the list showed.
        grantee = await asyncio.to_thread(_grantee_to_remove, store, task.id, target_user_id)
        add_audit_attrs(target_user_id=grantee)
        # Before their grant is read, so a restore stays pinned to the account that held it
        # and refuses one registered again since.
        account = await asyncio.to_thread(store.get_user, grantee)
        generation = account.account_generation if account is not None else None
        # Access they never had from the automation, such as a hand-made session
        # share, stays.
        if (
            await asyncio.to_thread(store.resolve_scheduled_task_access, [grantee], task.id)
            is None
        ):
            return Response(status_code=204)
        # Fresh, so a session a first run recorded since the load is the one revoked.
        task = await owned_task(request, scheduled_task_id)
        await revoke_from_task_session(task, grantee, permission_store=store)
        deleting: asyncio.Task[bool] | None = None
        try:
            deleting = asyncio.ensure_future(
                asyncio.to_thread(store.revoke_for_scheduled_task, grantee, task.id)
            )
            # Shielded: a cancel waits for the delete below, so it can't land after a restore.
            if not await asyncio.shield(deleting):
                return Response(status_code=204)
            current = await owned_task(request, scheduled_task_id)
            # Both sessions: a run may have re-shared the first since its revoke. A first run
            # records its session before sharing it, and shares only while the grant exists,
            # so a session recorded after this read never reaches them.
            await revoke_from_task_session(task, grantee, permission_store=store)
            if current.continues_session and current.session_id != _continued_session_id(task):
                await revoke_from_task_session(current, grantee, permission_store=store)
        except (Exception, asyncio.CancelledError) as exc:
            if deleting is not None:
                # Its own failure is handled by restoring below.
                with contextlib.suppress(Exception):
                    await await_cleanup_task(deleting)
            # Whatever failed, even the delete or a disconnect, the grant goes back so a
            # retry finds it, unless the delete found none. Restoring a kept grant is an upsert.
            if deleting is None or deleting.exception() is not None or deleting.result():
                restoring = asyncio.ensure_future(
                    asyncio.to_thread(_restore_task_grant, store, grantee, task.id, generation)
                )
                await await_cleanup_task(restoring)
            if isinstance(exc, (OmnigentError, asyncio.CancelledError)):
                raise
            _logger.exception("automation %s: could not finish revoking %r", task.id, grantee)
            raise OmnigentError(
                "Could not finish removing them from the automation, so it is still shared "
                "with them. Try again.",
                code=ErrorCode.INTERNAL_ERROR,
            ) from exc
        # A full sync only after a change, so an automation nobody shares never
        # overwrites its session's other shares.
        await sync_session(request, current)
        return Response(status_code=204)
