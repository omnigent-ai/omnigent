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
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Request

from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller, creator_controls, project_access
from omnigent.factory.agent_rules import PROJECT_OR_SERVER_AGENT, find_agent, usable_by_identities
from omnigent.factory.project_settings import factory_enabled, flags_only_view, project_config_view
from omnigent.factory.session_overlay import SANDBOX_HOST_CHOICE, auto_compact_window_value
from omnigent.runner.identity import PROJECT_MOVE_TARGET_HEADER
from omnigent.server.agent_session_scope import agent_scope_enabled
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ, AuthProvider
from omnigent.server.owner_system_prompt import (
    AGENT_SYSTEM_PROMPT_REFUSAL,
    PROJECT_SYSTEM_PROMPT_KEY,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._request_host_check import check_request_host
from omnigent.server.routes._session_create_validation import (
    factory_project_runtime_target,
    validate_factory_project_runtime_config,
)
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.routes.sessions import announce_projects_changed
from omnigent.server.schemas import (
    CreateProjectRequest,
    ProjectList,
    ProjectOrderRequest,
    ProjectOrderResponse,
    UpdateProjectRequest,
)
from omnigent.server.session_orchestration import require_named_source_private
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import (
    APPROVAL_MEMBERSHIP,
    FACTORY_CONFIG_KEY,
    ProjectOrderPreference,
    ProjectStore,
    apply_project_order,
)
from omnigent.stores.project_store.factory_seal import open_factory_settings_batch
from omnigent.stores.user_settings_store import SYSTEM_PROMPT_MAX_CHARS

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime

_logger = logging.getLogger(__name__)
_DEFAULT_PROJECT_PAGE = 50
_MAX_PROJECT_PAGE = 200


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


def _creator_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """*config* as a team project's Manager reads it: the owner's session defaults, and of
    the Factory part only its plain flags, whether or not this deployment seals the rest."""
    return {k: v for k, v in flags_only_view(config).items() if k != APPROVAL_MEMBERSHIP}


def shared_project_response(
    project: Project, level: int, *, creator: bool = False
) -> dict[str, Any]:
    """A project shared with the caller, without its owner's session defaults unless the
    caller has the creator's controls; the owner's Factory settings stay closed either way."""
    return {
        **_to_response(project, _creator_config(project.config) if creator else {}),
        "shared": True,
        "permission_level": level,
        "owner_id": project.user_id,
    }


def _shared_project(
    request: Request, user_id: str | None, project_id: str
) -> dict[str, Any] | None:
    """A Factory project shared with the caller, gated by its owner. Only a Manager in
    person reads whether it is a team's, whose Managers get its session defaults too."""
    from omnigent.factory.identities import sees_owner_settings

    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        return None
    for project, level in factory.shared_projects(user_id, [project_id]):
        manager = level >= LEVEL_MANAGE and not request_from_agent(request)
        # The shared read leaves the team out, so with a team hook a Manager reads the row.
        manager = manager and factory.factory_team is not None
        row = factory.project(project_id, refresh_gate=False) if manager else None
        creator = row is not None and sees_owner_settings(
            factory, FactoryCaller(user_id, row, level)
        )
        return shared_project_response(project, level, creator=creator)
    return None


async def _shared_page(
    request: Request, user_id: str | None
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """The first page of Factory projects shared with the caller, and the next page's cursor."""
    factory = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        return None, None
    shared, cursor = await asyncio.to_thread(factory.shared_projects_page, user_id)
    return [shared_project_response(project, level) for project, level in shared], cursor


def _check_system_prompt(config: Mapping[str, Any] | None) -> None:
    """Refuse a saved project system prompt that is not text within the limit; null is unset.

    :raises OmnigentError: ``INVALID_INPUT`` for a non-string or too-long value.
    """
    prompt = (config or {}).get(PROJECT_SYSTEM_PROMPT_KEY)
    if prompt is not None and (
        not isinstance(prompt, str) or len(prompt.strip()) > SYSTEM_PROMPT_MAX_CHARS
    ):
        raise OmnigentError(
            f"System prompt must be text of at most {SYSTEM_PROMPT_MAX_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )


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
        host_id = (body.config or {}).get("host_id")
        if isinstance(host_id, str) and host_id.strip() and host_id != SANDBOX_HOST_CHOICE:
            await check_request_host(request, user_id, host_id)
        _check_auto_compact_window(body.config)
        _check_system_prompt(body.config)
        if request_from_agent(request) and body.config.get(PROJECT_SYSTEM_PROMPT_KEY) is not None:
            raise OmnigentError(AGENT_SYSTEM_PROMPT_REFUSAL, code=ErrorCode.FORBIDDEN)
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
        shared = await asyncio.to_thread(_shared_project, request, user_id, project_id)
        if shared is not None:
            return shared
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)

    @router.patch("/projects/{project_id}")
    async def update_project(
        request: Request,
        project_id: str,
        body: UpdateProjectRequest,
    ) -> dict[str, Any]:
        """Update one of the caller's projects (e.g. rename), or a team's Factory project
        that its Manager edits in person, as the owner would. The Factory settings, where
        only the owner turns Factory on and links the Home space, never change here.

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to update.
        :param body: Fields to change; ``None`` fields are left unchanged.
        :returns: The updated project as a serialized dict.
        :raises OmnigentError: 401 if unauthenticated, 404 if not found / not
            owned or managed by a team's Manager, 409 if the new name collides with
            another of the owner's projects, 503 if the project's team can't be read.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        expected_runtime_config: dict[str, Any] | None = None
        _check_auto_compact_window(body.config)
        _check_system_prompt(body.config)
        factory_on = _opens_settings(request, user_id)
        current: Project | None = None
        manager: FactoryCaller | None = None
        if factory_on or (request_from_agent(request) and body.config is not None):
            current = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if factory_on and current is None:
            # Someone else's project: only a team project's Manager edits it, as its owner.
            manager = await asyncio.to_thread(_project_to_update, request, project_id, user_id)
            if manager is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            current = manager.project
        owner_id = current.user_id if current is not None else user_id
        if request_from_agent(request) and body.config is not None:
            # An agent may resave the prompt it can already see, e.g. when it changes the icon.
            saved_prompt = current.config.get(PROJECT_SYSTEM_PROMPT_KEY) if current else None
            if body.config.get(PROJECT_SYSTEM_PROMPT_KEY) != saved_prompt:
                raise OmnigentError(AGENT_SYSTEM_PROMPT_REFUSAL, code=ErrorCode.FORBIDDEN)
        runtime_changed = (
            body.config is None
            or current is None
            or not factory_on
            or factory_project_runtime_target(body.config)
            != factory_project_runtime_target(current.config)
        )
        host_id = (body.config or {}).get("host_id")
        if (
            isinstance(host_id, str)
            and host_id.strip()
            and host_id != SANDBOX_HOST_CHOICE
            and (manager is None or runtime_changed)
        ):
            await check_request_host(
                request, manager.principal_id if manager is not None else user_id, host_id
            )
        # The caller's flag; a Manager only gets here when the owner's Factory is on too.
        if body.config is not None and current is not None and factory_on:
            if manager is not None:
                await asyncio.to_thread(_require_project_agent, request, current, body.config)
            settings = current.config.get("factory")
            if runtime_changed and isinstance(settings, dict) and settings.get("enabled") is True:
                await _validate_factory_runtime(request, owner_id, body.config)
            expected_runtime_config = current.config
        update_kwargs: dict[str, Any] = {
            "user_id": owner_id,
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
        announce_projects_changed(owner_id)
        if manager is not None:
            announce_projects_changed(user_id)
            return shared_project_response(project, manager.level, creator=True)
        return await asyncio.to_thread(_to_response_or_plain, project, factory_on)

    def _project_to_delete(
        request: Request, factory: FactoryRuntime, project_id: str, user_id: str | None
    ) -> Project | None:
        """The caller's own project, or a Factory project a person deletes with Manage.

        :raises OmnigentError: As clearing the project's tickets refuses the caller.
        """
        owned = project_store.get(project_id, user_id=user_id)
        if owned is not None or not factory.supports_manager_project_deletion():
            return owned
        caller = _factory_project(
            factory, project_id, user_id, min_level=LEVEL_MANAGE, cleanup=True
        )
        if caller is not None and request_from_agent(request):
            raise OmnigentError(
                "Only a person can do this, not an agent", code=ErrorCode.FORBIDDEN
            )
        return caller.project if caller is not None else None

    def _factory_project(
        factory: FactoryRuntime,
        project_id: str,
        user_id: str | None,
        *,
        min_level: int,
        cleanup: bool = False,
    ) -> FactoryCaller | None:
        """The caller's access to another owner's Factory project that is on, or ``None``
        where Factory can't act on it.

        :raises OmnigentError: As :func:`project_access` refuses the caller.
        """
        if not (factory.may_be_enabled() and factory.tables_ready()):
            return None
        if not factory.enabled_for(user_id):
            return None
        project = factory.project(project_id, refresh_gate=False)
        if (
            project is None
            or not factory_enabled(project.config)
            or not factory.enabled_for(project.user_id)
        ):
            return None
        return project_access(
            factory, project_id, user_id, min_level=min_level, cleanup=cleanup, project=project
        )

    def _project_to_update(
        request: Request, project_id: str, user_id: str | None
    ) -> FactoryCaller | None:
        """A team's Factory project its Manager edits in person. Anyone else gets ``None``,
        the 404 a personal project's sharers get; only a Manager in person reads the team.

        :raises OmnigentError: 503 when the project's team can't be read.
        """
        factory = getattr(request.app.state, "factory", None)
        if factory is None or request_from_agent(request):
            return None
        caller = _factory_project(factory, project_id, user_id, min_level=LEVEL_READ)
        return caller if caller and creator_controls(factory, caller, needed=True) else None

    def _require_project_agent(
        request: Request, project: Project, config: Mapping[str, Any]
    ) -> None:
        """Refuse a project agent newly chosen by a team project's Manager unless it names a
        project or server agent; an unchanged one, even the owner's personal agent, is kept."""
        agent_id = config.get("agent_id")
        if agent_id is None or agent_id == project.config.get("agent_id"):
            return
        factory = request.app.state.factory
        agent = find_agent(factory, agent_id) if isinstance(agent_id, str) else None
        if agent is None or not usable_by_identities(agent, project, personal=False):
            raise OmnigentError(PROJECT_OR_SERVER_AGENT, code=ErrorCode.INVALID_INPUT)

    @router.delete("/projects/{project_id}")
    async def delete_project(request: Request, project_id: str) -> dict[str, Any]:
        """Delete one of the caller's projects, or a Factory project they manage.

        Member sessions are not deleted; they are left for the caller to
        unfile (clearing their ``project_id``). Factory tickets must first be
        explicitly removed through POST ``/projects/{project_id}/tickets:delete-all``
        until its ``remaining`` count is zero; this DELETE never removes tickets.
        A Manager of a Factory project that is on deletes it as its owner would,
        unless the access provider has custom transactional grant cleanup.

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to delete.
        :returns: ``{"id": ..., "object": "project.deleted", "deleted": True}``.
        :raises OmnigentError: 401 if unauthenticated, 404 if not found / not
            owned or managed by the caller; 403 for a member without Manage or an
            agent acting for a Manager; 409 if tickets remain or another bounded
            share-cleanup batch requires retrying DELETE.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        with project_store.project_deletion_scope():
            factory = getattr(request.app.state, "factory", None)
            project = None
            cleanup_users = None
            owner_id = user_id
            if factory is not None:
                project = await asyncio.to_thread(
                    _project_to_delete, request, factory, project_id, user_id
                )
                if project is not None:
                    owner_id = project.user_id
                if factory.tables_ready() and project is not None and "factory" in project.config:
                    remaining = await asyncio.to_thread(
                        factory.tickets.count_project_tickets, project.id, limit=1
                    )
                    if remaining:
                        raise OmnigentError(
                            "Delete this project's tickets first",
                            code=ErrorCode.CONFLICT,
                        )
                    cleanup_users = await asyncio.to_thread(factory.project_cleanup_users, project)
                    if not await asyncio.to_thread(factory.prepare_project_deletion, project):
                        raise OmnigentError(
                            "Project cleanup is incomplete; retry deletion",
                            code=ErrorCode.CONFLICT,
                        )
            if owner_id != user_id:
                deleted = await asyncio.to_thread(
                    project_store.delete, project_id, user_id=owner_id, actor_user_id=user_id
                )
            else:
                deleted = await asyncio.to_thread(
                    project_store.delete, project_id, user_id=owner_id
                )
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
            # Drop the folder from the owner's and a deleting Manager's other clients live.
            announce_projects_changed(owner_id)
            if owner_id != user_id:
                announce_projects_changed(user_id)
            return {"id": project_id, "object": "project.deleted", "deleted": True}

    return router
