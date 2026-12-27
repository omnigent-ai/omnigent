"""REST API routes for projects (``/v1/projects``).

Projects are first-class, owner-private containers that group sessions (see
``designs/PROJECTS_PRD.md``). These endpoints let the web UI create empty
projects, list them, rename them, and delete them. Session membership
(filing a session into a project) is managed on the sessions API via the
conversation store's ``project_id``.

Because projects are owner-private and carry no ACL of their own, every handler
scopes to the requesting user: a caller only ever sees and mutates their own
projects. In single-user mode (no auth provider) the owner is ``None`` and all
projects share that scope.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Query, Request

from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.project_settings import factory_enabled, project_config_view
from omnigent.factory.session_overlay import auto_compact_window_value
from omnigent.runner.identity import PROJECT_MOVE_TARGET_HEADER
from omnigent.server.agent_session_scope import agent_scope_enabled
from omnigent.server.auth import AuthProvider
from omnigent.server.project_cleanup_walks import (
    CleanupCollectionTooLarge,
    CleanupPending,
    cleanup_walk_scope,
    current_cleanup_budget,
)
from omnigent.server.project_session_cleanup import (
    CLEANUP_LABEL_KEYS,
    DescendantStopRequired,
    HostUpgradeRequired,
    RunnerExitEvidenceUnavailable,
    apply_project_family_cleanup,
    preflight_project_family_archive,
    project_cleanup_available,
    project_requires_session_cleanup,
    require_cleanup_family_size,
    require_family_in_project,
    verify_missing_project_members,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._session_create_validation import (
    factory_project_runtime_target,
    validate_factory_project_runtime_config,
)
from omnigent.server.routes.sessions import announce_projects_changed
from omnigent.server.schemas import (
    CreateProjectRequest,
    ProjectList,
    ProjectOrderRequest,
    ProjectOrderResponse,
    UpdateProjectRequest,
)
from omnigent.server.session_orchestration import require_named_source_private
from omnigent.stores.conversation_store import (
    MAX_SESSION_FAMILY_MEMBERS,
    PROJECT_MEMBER_COUNT_CAP,
    ConversationStore,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import (
    FACTORY_CONFIG_KEY,
    ProjectOrderPreference,
    ProjectStore,
    apply_project_order,
)
from omnigent.stores.project_store.factory_seal import open_factory_settings_batch

_logger = logging.getLogger(__name__)
_DEFAULT_PROJECT_PAGE = 50
_MAX_PROJECT_PAGE = 200
_PROJECT_DELETE_PAGE_SIZE = 128
_PROJECT_DELETE_PAGES_PER_REQUEST = 2


def _to_response(
    project: Project, config: dict[str, Any] | None = None, *, open_settings: bool = True
) -> dict[str, Any]:
    """Convert a :class:`Project` entity to a ``ProjectObject`` response dict.

    :param project: The entity to convert.
    :param config: The config to return, or ``None`` for the project's own.
    :param open_settings: Whether a sealed Factory part is opened, see ``project_config_view``.
    :returns: Dict matching the :class:`ProjectObject` shape.
    """
    return {
        "id": project.id,
        "object": "project",
        "name": project.name,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
        "config": (
            project_config_view(project.config, open_settings=open_settings)
            if config is None
            else config
        ),
    }


def _to_response_or_plain(project: Project, open_settings: bool) -> dict[str, Any]:
    """Convert a project; if its sealed Factory settings cannot be opened, keep only its plain
    Factory flags, so a key failure does not fail an ordinary project read or edit."""
    try:
        return _to_response(project, open_settings=open_settings)
    except (EnvelopeCipherUnavailableError, EnvelopeDecodeError) as exc:
        _logger.warning(
            "Returned project %s without its Factory settings: %s",
            project.id,
            type(exc).__name__,
        )
        return _to_response(project, open_settings=False)


def _to_responses(projects: list[Project], open_settings: bool) -> list[dict[str, Any]]:
    """Convert several projects; run in a thread, since opening a seal may call a key service.

    The sealed settings open in chunks of at most ``OPEN_BATCH_MAX_ENTRIES`` per key call, and
    each project renders from its own result. A project whose settings could not be opened, or
    whose own Factory is off, is listed with its plain Factory flags.
    """
    if not open_settings:
        return [_to_response(project, open_settings=False) for project in projects]
    opened = open_factory_settings_batch(
        [
            project.config.get(FACTORY_CONFIG_KEY) if factory_enabled(project.config) else None
            for project in projects
        ]
    )
    listed: list[dict[str, Any]] = []
    for index, project in enumerate(projects):
        result = opened.get(index)
        if result is None:
            listed.append(_to_response(project, open_settings=False))
        elif isinstance(result, Exception):
            _logger.warning(
                "Returned project %s without its Factory settings: %s",
                project.id,
                type(result).__name__,
            )
            listed.append(_to_response(project, open_settings=False))
        else:
            config = {**project.config, FACTORY_CONFIG_KEY: result}
            listed.append(_to_response(project, config=config))
    return listed


def _opens_settings(request: Request, user_id: str | None) -> bool:
    """Whether the owner's Factory is on, so their sealed settings may be opened."""
    enabled_for = getattr(request.app.state, "factory_enabled_for", None)
    return bool(callable(enabled_for) and enabled_for(user_id))


def shared_project_response(project: Project, level: int) -> dict[str, Any]:
    """A project shared with the caller, without its owner's session defaults."""
    return {
        **_to_response(project, config={}),
        "shared": True,
        "permission_level": level,
        "owner_id": project.user_id,
    }


async def _shared_projects(
    request: Request, user_id: str | None, project_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    """Factory projects shared with the caller, gated by each project owner."""
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        return []
    shared = await asyncio.to_thread(factory.shared_projects, user_id, project_ids)
    return [shared_project_response(project, level) for project, level in shared]


async def _shared_page(
    request: Request, user_id: str | None
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """The first page of Factory projects shared with the caller, and the next page's cursor."""
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        return None, None
    shared, cursor = await asyncio.to_thread(factory.shared_projects_page, user_id)
    return [shared_project_response(project, level) for project, level in shared], cursor


def _check_auto_compact_window(config: Mapping[str, Any] | None) -> None:
    """Refuse a saved project ``auto_compact_window`` the identity override would refuse.

    :raises OmnigentError: ``INVALID_INPUT`` for a value outside the allowed range.
    """
    if config is not None and "auto_compact_window" in config:
        auto_compact_window_value(config["auto_compact_window"])


def create_projects_router(
    project_store: ProjectStore,
    auth_provider: AuthProvider | None = None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the projects router (``/v1/projects``).

    :param project_store: The store backing project persistence.
    :param auth_provider: Auth provider used to identify the requesting user.
        ``None`` in single-user mode (owner scope is ``None``).
    :param conversation_store: Resolves the calling session an agent tool names.
    :param permission_store: Checks that the caller owns that session.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    async def _require_private_source(request: Request, user_id: str | None) -> None:
        """Refuse an agent-tool write whose calling session is not the caller's own, bound one."""
        if conversation_store is not None:
            await asyncio.to_thread(
                require_named_source_private,
                request,
                user_id,
                conversation_store,
                permission_store,
            )

    async def _validate_factory_runtime(
        request: Request,
        user_id: str | None,
        config: dict[str, Any],
    ) -> None:
        await validate_factory_project_runtime_config(
            config,
            user_id=user_id,
            host_store=getattr(request.app.state, "host_store", None),
        )

    @router.post("/projects")
    async def create_project(
        request: Request,
        body: CreateProjectRequest,
    ) -> dict[str, Any]:
        """Create a new, empty project owned by the caller.

        :param request: The incoming request, used to identify the user.
        :param body: Project payload (name).
        :returns: The created project as a serialized dict.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 409
            if the caller already has a project with this name.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        move_session_id = request.headers.get(PROJECT_MOVE_TARGET_HEADER)
        if move_session_id is not None and agent_scope_enabled(request):
            await asyncio.to_thread(
                request.app.state.agent_session_scope._require_patch_scope,
                request,
                move_session_id,
                {"project_id": ""},
            )
        _check_auto_compact_window(body.config)
        if body.factory_enabled:
            await _validate_factory_runtime(request, user_id, body.config)
        project = await asyncio.to_thread(
            project_store.create,
            uuid.uuid4().hex,
            body.name,
            user_id,
            body.config,
        )
        # Push the change to the owner's other connected clients so their
        # sidebars pick up the new folder without a reload.
        announce_projects_changed(user_id)
        open_settings = _opens_settings(request, user_id)
        return await asyncio.to_thread(_to_response, project, open_settings=open_settings)

    @router.get("/projects", response_model=None, responses={200: {"model": ProjectList}})
    async def list_projects(
        request: Request,
        limit: int | None = Query(default=None, ge=1, le=_MAX_PROJECT_PAGE),
        after: str | None = None,
    ) -> dict[str, Any]:
        """List the caller's projects.

        Without ``limit`` or ``after`` this returns every project in the
        caller's display order, as the sidebar needs. When Factory is available,
        ``shared_projects`` holds the first shared page by name. When more are shared,
        ``shared_next_cursor`` continues them through
        ``GET /v1/factory/shared-projects``. With ``limit`` or ``after``, it
        returns one creation-ordered page of their own.

        :param request: The incoming request, used to identify the user.
        :param limit: Page size, e.g. ``50``.
        :param after: The previous page's ``last_id``.
        :returns: ``{"object": "list", "data": [...]}``, plus ``first_id``,
            ``last_id`` and ``has_more`` for a page.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 400
            for an unknown ``after``.
        """
        user_id = require_user(request, auth_provider)
        if limit is not None or after is not None:
            try:
                page, has_more = await asyncio.to_thread(
                    project_store.list_page,
                    user_id=user_id,
                    limit=limit or _DEFAULT_PROJECT_PAGE,
                    after_id=after,
                )
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            return {
                "object": "list",
                "data": await asyncio.to_thread(
                    _to_responses, page, _opens_settings(request, user_id)
                ),
                "first_id": page[0].id if page else None,
                "last_id": page[-1].id if page else None,
                "has_more": has_more,
            }

        def read_projects() -> list[Project]:
            return apply_project_order(
                project_store.list(user_id=user_id),
                project_store.get_order(user_id=user_id),
                project_id=lambda p: p.id,
                project_name=lambda p: p.name,
            )

        projects = await asyncio.to_thread(read_projects)
        shared, shared_cursor = await _shared_page(request, user_id)
        listing: dict[str, Any] = {
            "object": "list",
            "data": await asyncio.to_thread(
                _to_responses, projects, _opens_settings(request, user_id)
            ),
        }
        if shared is not None:
            listing["shared_projects"] = sorted(
                shared, key=lambda entry: (entry["name"].casefold(), entry["id"])
            )
        if shared_cursor is not None:
            listing["shared_next_cursor"] = shared_cursor
        return listing

    @router.get(
        "/projects/order", response_model=None, responses={200: {"model": ProjectOrderResponse}}
    )
    async def get_project_order(request: Request) -> ProjectOrderPreference:
        """Read the caller's custom order."""
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(project_store.get_order_preference, user_id=user_id)

    @router.put(
        "/projects/order", response_model=None, responses={200: {"model": ProjectOrderResponse}}
    )
    async def save_project_order(
        request: Request, body: ProjectOrderRequest
    ) -> ProjectOrderPreference:
        """Save the caller's order and notify their connected clients."""
        user_id = require_user(request, auth_provider)
        preference = await asyncio.to_thread(
            project_store.save_order, body.ordered_project_ids, user_id=user_id
        )
        announce_projects_changed(user_id)
        return preference

    @router.get("/projects/{project_id}")
    async def get_project(request: Request, project_id: str) -> dict[str, Any]:
        """Return one of the caller's projects, or a Factory project shared with them.

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to fetch.
        :returns: The project as a serialized dict.
        :raises OmnigentError: 401 if unauthenticated, 404 if not found / not
            owned by or shared with the caller.
        """
        user_id = require_user(request, auth_provider)
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is not None:
            open_settings = _opens_settings(request, user_id)
            return await asyncio.to_thread(
                _to_response_or_plain, project, open_settings=open_settings
            )
        shared = await _shared_projects(request, user_id, [project_id])
        if shared:
            return shared[0]
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)

    @router.patch("/projects/{project_id}")
    async def update_project(
        request: Request,
        project_id: str,
        body: UpdateProjectRequest,
    ) -> dict[str, Any]:
        """Update one of the caller's projects (e.g. rename).

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to update.
        :param body: Fields to change; ``None`` fields are left unchanged.
        :returns: The updated project as a serialized dict.
        :raises OmnigentError: 401 if unauthenticated, 404 if not found / not
            owned, 409 if the new name collides with another of the caller's
            projects.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        expected_runtime_config: dict[str, Any] | None = None
        _check_auto_compact_window(body.config)
        if body.config is not None:
            factory_enabled_for = getattr(request.app.state, "factory_enabled_for", None)
            if callable(factory_enabled_for) and factory_enabled_for(user_id):
                current = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
                if current is None:
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
                settings = current.config.get("factory")
                runtime_changed = factory_project_runtime_target(
                    body.config
                ) != factory_project_runtime_target(current.config)
                if (
                    runtime_changed
                    and isinstance(settings, dict)
                    and settings.get("enabled") is True
                ):
                    await _validate_factory_runtime(request, user_id, body.config)
                expected_runtime_config = current.config
        update_kwargs: dict[str, Any] = {
            "user_id": user_id,
            "name": body.name,
            "config": body.config,
        }
        if expected_runtime_config is not None:
            update_kwargs["expected_runtime_config"] = expected_runtime_config
        project = await asyncio.to_thread(project_store.update, project_id, **update_kwargs)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        # A rename/config change is only ever seen by other connected clients
        # (another tab, the mobile app) if it is pushed; nothing else refreshes
        # their projects cache until a full reload.
        announce_projects_changed(user_id)
        open_settings = _opens_settings(request, user_id)
        return await asyncio.to_thread(_to_response_or_plain, project, open_settings)

    async def cleanup_factory_project_members(
        request: Request,
        user_id: str | None,
        project: Project,
    ) -> dict[str, bool | int]:
        if not project_cleanup_available(project, getattr(request.app.state, "factory", None)):
            raise OmnigentError(
                "Factory is off; archive and unfile sessions individually "
                "before deleting the project.",
                code=ErrorCode.CONFLICT,
                fields={"cleanup_code": "factory_off"},
            )
        if conversation_store is None:
            raise OmnigentError("Session cleanup unavailable", code=ErrorCode.CONFLICT)
        after = None
        # Certificate preflight must leave room for one full teardown across all nests.
        remaining_members = min(
            MAX_SESSION_FAMILY_MEMBERS,
            _PROJECT_DELETE_PAGE_SIZE * _PROJECT_DELETE_PAGES_PER_REQUEST,
        )
        batches: list[tuple[str, list[Conversation]]] = []
        selected: set[str] = set()
        missing_members: dict[str, list[str]] = {}
        # Each family's preflighted membership, missing history included; unfiling requires it.
        family_member_ids: dict[str, frozenset[str]] = {}
        for _ in range(_PROJECT_DELETE_PAGES_PER_REQUEST):
            member_ids = await asyncio.to_thread(
                conversation_store.list_project_conversation_ids_page,
                project.id,
                after=after,
                limit=_PROJECT_DELETE_PAGE_SIZE,
            )
            if not member_ids:
                break
            for session_id in member_ids:
                if session_id in selected:
                    continue
                try:
                    members = await asyncio.to_thread(
                        conversation_store.get_project_cleanup_family,
                        session_id,
                        label_keys=CLEANUP_LABEL_KEYS,
                    )
                    placements = await asyncio.to_thread(
                        conversation_store.get_session_family_placements, session_id
                    )
                except OmnigentError as error:
                    if error.message == "Session family is too large":
                        require_cleanup_family_size(MAX_SESSION_FAMILY_MEMBERS + 1)
                    raise
                require_cleanup_family_size(len(placements))
                if not placements:
                    continue
                require_family_in_project(members, project.id, placements)
                member_count = len(placements)
                if member_count > remaining_members:
                    break
                batches.append((session_id, members))
                surviving_ids = {member.id for member in members}
                missing_members[session_id] = [
                    key for key in placements if key not in surviving_ids
                ]
                family_member_ids[session_id] = frozenset(placements)
                selected.update(placements)
                remaining_members -= member_count
            else:
                after = member_ids[-1]
                continue
            break
        # Only whole families that finished preflight may enter the apply loop.
        preflighted: list[
            tuple[str, list[Conversation], dict[str, tuple[str | None, str | None]]]
        ] = []
        local: dict[str, list[Conversation]] = {}
        remote: dict[str, list[tuple[Conversation, WrongReplicaError]]] = {}
        deferred_receipts: dict[str, dict[str, str]] = {}
        try:
            for session_id, members in batches:
                bindings = await verify_missing_project_members(
                    request, missing_members[session_id], conversation_store
                )
                local[session_id], remote[session_id] = await preflight_project_family_archive(
                    request,
                    members,
                    conversation_store,
                    reconcile_archived=True,
                    deferred_receipts=deferred_receipts,
                )
                preflighted.append((session_id, members, bindings))
        except CleanupPending:
            # An empty prefix cannot advance on a fresh request either.
            if not preflighted:
                raise CleanupCollectionTooLarge from None
        can_detach = any(
            not local[session_id] and not remote[session_id]
            for session_id, _, _bindings in preflighted
        )
        first_remote = next((error for errors in remote.values() for _, error in errors), None)
        if first_remote is not None and not any(local.values()) and not can_detach:
            if first_remote.host_id is None:
                raise first_remote
            raise WrongReplicaError(
                first_remote.message, host_id=first_remote.host_id, replay_safe=True
            )

        async def read_remaining_members() -> int | None:
            if not project_cleanup_available(project, getattr(request.app.state, "factory", None)):
                return None
            current = await asyncio.to_thread(project_store.get, project.id, user_id=user_id)
            if current is None or not project_cleanup_available(
                current, getattr(request.app.state, "factory", None)
            ):
                return None
            return await asyncio.to_thread(conversation_store.count_project_members, project.id)

        progressed = False
        failure: Exception | None = None
        try:
            # Routing must finish before any write can invalidate a replay certificate.
            for receipt_id, labels in deferred_receipts.items():
                await asyncio.to_thread(conversation_store.set_labels, receipt_id, labels)
            for session_id, _members, bindings in preflighted:
                await apply_project_family_cleanup(
                    request,
                    user_id,
                    project,
                    session_id,
                    local[session_id],
                    remote[session_id],
                    conversation_store,
                    wait_for_stop=True,
                    defer_unfile=bool(remote[session_id]),
                    expected_members=_members,
                    expected_member_ids=family_member_ids[session_id],
                    missing_runner_bindings=bindings,
                )
                progressed = progressed or bool(local[session_id]) or not remote[session_id]
        except CleanupPending:
            budget = current_cleanup_budget()
            progressed = progressed or (budget is not None and budget.progressed)
        except Exception as error:
            _logger.exception("Project session cleanup was interrupted")
            failure = error
        remaining = await read_remaining_members()
        if isinstance(
            failure,
            (
                HostUpgradeRequired,
                CleanupCollectionTooLarge,
                RunnerExitEvidenceUnavailable,
                DescendantStopRequired,
            ),
        ):
            raise failure
        if failure is not None or remaining is None:
            fields: dict[str, Any] = {"cleanup_code": "partly_completed", "retryable": True}
            if remaining is not None:
                fields["remaining_members"] = remaining
                fields["remaining_members_truncated"] = remaining > PROJECT_MEMBER_COUNT_CAP
            raise OmnigentError(
                "Session cleanup may have partly run; retry cleanup to continue.",
                code=ErrorCode.CONFLICT,
                fields=fields,
            ) from failure
        return {
            "remaining": bool(remaining),
            "remaining_members": remaining,
            "remaining_members_truncated": remaining > PROJECT_MEMBER_COUNT_CAP,
            "progressed": progressed,
        }

    @router.post("/projects/{project_id}/sessions:cleanup")
    async def cleanup_project_sessions(request: Request, project_id: str) -> dict[str, bool | int]:
        """Archive and unfile at most 100 Factory members, keeping families together.

        ``remaining_members`` includes missing history and is capped at 2561.
        ``remaining_members_truncated`` means more than 2560 members remain.
        The client pauses after three responses without a new low in the remaining
        counts, including truncated counts, regardless of ``progressed``.
        Ordinary projects use owner-checked session PATCHes instead.
        """
        user_id = require_user(request, auth_provider)
        if agent_scope_enabled(request):
            raise OmnigentError("This agent cannot change that session", code=ErrorCode.FORBIDDEN)
        await _require_private_source(request, user_id)
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        with cleanup_walk_scope():
            return await cleanup_factory_project_members(request, user_id, project)

    @router.delete("/projects/{project_id}")
    async def delete_project(
        request: Request,
        project_id: str,
        require_session_cleanup: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Delete one of the caller's projects.

        Member sessions are not deleted; they are left for the caller to
        unfile (clearing their ``project_id``). Factory tickets must first be
        explicitly removed through POST ``/projects/{project_id}/tickets:delete-all``
        until its ``remaining`` count is zero; this DELETE never removes tickets.

        When Factory is on for a Factory project that still has members, first repeat
        ``POST /projects/{project_id}/sessions:cleanup`` until none remain.
        Older clients must upgrade to perform that cleanup.

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to delete.
        :param require_session_cleanup: Require available session cleanup and empty membership.
        :returns: ``{"id": ..., "object": "project.deleted", "deleted": True}``.
        :raises OmnigentError: 401 if unauthenticated, 404 if not found / not
            owned by the caller; 409 if tickets remain or another bounded
            share-cleanup batch requires retrying DELETE.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        with project_store.project_deletion_scope():
            factory = getattr(request.app.state, "factory", None)
            project = None
            cleanup_users = None
            factory_data_available = False
            live_cleanup = False
            cleanup_fields: dict[str, Any] = {}
            if factory is not None or require_session_cleanup:
                project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
                factory_data_available = (
                    factory is not None
                    and factory.tables_ready()
                    and project is not None
                    and "factory" in project.config
                )
                live_cleanup = project is not None and project_requires_session_cleanup(
                    project, getattr(request.app.state, "factory", None)
                )
                if require_session_cleanup:
                    if project is None:
                        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
                    live_cleanup = project_cleanup_available(project, factory)
                    if not live_cleanup:
                        raise OmnigentError(
                            "Session cleanup is unavailable because Factory is off; archive "
                            "and unfile sessions individually before deleting the project.",
                            code=ErrorCode.CONFLICT,
                            fields={"cleanup_code": "factory_off"},
                        )
                if live_cleanup:
                    if conversation_store is None:
                        raise OmnigentError("Session cleanup unavailable", code=ErrorCode.CONFLICT)
                    assert project is not None
                    cleanup_fields = {
                        "remaining_members": await asyncio.to_thread(
                            conversation_store.count_project_members, project.id
                        ),
                        "cleanup_batch_size": min(
                            MAX_SESSION_FAMILY_MEMBERS,
                            _PROJECT_DELETE_PAGE_SIZE * _PROJECT_DELETE_PAGES_PER_REQUEST,
                        ),
                        "tickets_remaining": False,
                    }
                    cleanup_fields["remaining_members_truncated"] = (
                        cleanup_fields["remaining_members"] > PROJECT_MEMBER_COUNT_CAP
                    )
                if factory_data_available:
                    assert project is not None
                    assert factory is not None
                    remaining = await asyncio.to_thread(
                        factory.tickets.count_project_tickets, project.id, limit=1
                    )
                    if remaining:
                        raise OmnigentError(
                            "Delete this project's tickets first",
                            code=ErrorCode.CONFLICT,
                            fields={
                                **cleanup_fields,
                                "cleanup_code": "tickets_remaining",
                                "tickets_remaining": True,
                            }
                            if live_cleanup
                            else {},
                        )
                if live_cleanup:
                    if cleanup_fields["remaining_members"]:
                        raise OmnigentError(
                            "Factory project sessions remain. Upgrade your client and run "
                            "session cleanup before deleting the project.",
                            code=ErrorCode.CONFLICT,
                            fields={**cleanup_fields, "cleanup_code": "members_remaining"},
                        )
            try:
                if factory is not None and factory_data_available:
                    assert project is not None
                    cleanup_users = await asyncio.to_thread(factory.project_cleanup_users, project)
                    if not await asyncio.to_thread(
                        factory.prepare_project_deletion,
                        project,
                        **(
                            {"require_empty": True}
                            if live_cleanup or require_session_cleanup
                            else {}
                        ),
                    ):
                        raise OmnigentError(
                            "Project cleanup is incomplete; retry deletion",
                            code=ErrorCode.CONFLICT,
                        )
                deleted = await asyncio.to_thread(
                    project_store.delete,
                    project_id,
                    user_id=user_id,
                    **({"require_empty": True} if live_cleanup or require_session_cleanup else {}),
                )
            except OmnigentError as exc:
                if live_cleanup and exc.fields.get("cleanup_code") == "members_remaining":
                    # Locked counts win; the earlier measurement only fills missing fields.
                    exc.fields = {**cleanup_fields, **exc.fields}
                raise
            if not deleted:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            if factory is not None and project is not None:
                # The project is committed: its agents return to their owner
                # here, bounded and best-effort, never inside the deletion's
                # transaction — a deletion that failed above left them
                # project-scoped, exactly where they were.
                await asyncio.to_thread(factory.detach_deleted_project_agents, project)
                # The project is committed; collect cleanup failures without leaking their content.
                (cleanup,) = await asyncio.gather(
                    asyncio.to_thread(
                        factory.delete_project_data, project, user_ids=cleanup_users
                    ),
                    return_exceptions=True,
                )
                if isinstance(cleanup, Exception):
                    _logger.warning(
                        "Post-delete Factory cleanup failed for project %s (%s)",
                        project_id,
                        type(cleanup).__name__,
                    )
            # Drop the folder from the owner's other connected clients live.
            announce_projects_changed(user_id)
            return {"id": project_id, "object": "project.deleted", "deleted": True}

    return router
