"""Factory's HTTP routes, mounted on every server and refused with 404 while gated off.

Each route passes :func:`omnigent.factory.access.require_project` (or, for routes
without a project, :func:`omnigent.factory.access.available_factory`) as a dependency, so
the gate answers before the request body is read. The routes are kept out of the
public API reference while Factory is in beta.
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from omnigent.factory.access import (
    FactoryAccess,
    FactoryCaller,
    available_factory,
    factory_for,
    not_found,
    require_project,
)
from omnigent.factory.project_settings import FactorySettingsSnapshot, factory_turned_on
from omnigent.factory.stages import STAGES_MAX, Stage, project_stages
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.projects import shared_project_response
from omnigent.stores.project_store.access import MAX_LEVELS_BATCH

#: Default page of ``GET /v1/factory/shared-projects``.
SHARED_PROJECTS_PAGE = 100


class FactoryOptIn(BaseModel):
    """Turn Factory on or off for a project."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class FactorySettingsChange(BaseModel):
    """Settings to change; a key left out is kept and ``null`` removes it."""

    model_config = ConfigDict(extra="forbid")

    mandate: str | None = None
    board_readers: list[str] | None = Field(default=None, max_length=MAX_LEVELS_BATCH)


class StageEdit(BaseModel):
    """A project's new stages, and where the tickets of removed stages go."""

    model_config = ConfigDict(extra="forbid")

    stages: list[Stage] = Field(min_length=1, max_length=STAGES_MAX)
    moves: dict[str, str] = Field(default_factory=dict, max_length=STAGES_MAX)


def settings_view(snapshot: FactorySettingsSnapshot, caller: FactoryCaller) -> dict[str, Any]:
    """A project's Factory settings as *caller* sees them; only its owner sees the
    owner-only board readers."""
    settings = snapshot.settings
    mandate = settings.get("mandate")
    view: dict[str, Any] = {
        "project_id": snapshot.project_id,
        "enabled": factory_turned_on(snapshot),
        "mandate": mandate if isinstance(mandate, str) else "",
        "stages": project_stages(settings).document(),
        "permission_level": caller.level,
    }
    if caller.is_owner:
        view["board_readers"] = list(settings.get("board_readers") or [])
    return view


def gate(
    access: FactoryAccess,
    *,
    min_level: int = LEVEL_READ,
    human_only: bool = False,
    owner_only: bool = False,
    active: bool = True,
) -> Callable[[Request, str], Awaitable[FactoryCaller]]:
    """A route dependency that passes the Factory gate for the path's ``project_id``."""

    async def caller(request: Request, project_id: str) -> FactoryCaller:
        return await require_project(
            request,
            project_id,
            access,
            min_level=min_level,
            human_only=human_only,
            owner_only=owner_only,
            active=active,
        )

    return caller


def create_factory_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    reader = Annotated[FactoryCaller, Depends(gate(access))]
    person = Annotated[FactoryCaller, Depends(gate(access, human_only=True))]
    owner = Annotated[
        FactoryCaller, Depends(gate(access, owner_only=True, human_only=True, active=False))
    ]
    editor = Annotated[FactoryCaller, Depends(gate(access, min_level=LEVEL_EDIT))]

    @router.get("/projects/{project_id}/factory")
    async def get_factory_settings(request: Request, caller: reader) -> dict[str, Any]:
        """The project's Factory settings."""
        factory = factory_for(request, caller.project.user_id)
        return await asyncio.to_thread(
            settings_view, factory.settings.snapshot(caller.project), caller
        )

    @router.put("/projects/{project_id}/factory")
    async def set_factory(request: Request, body: FactoryOptIn, caller: owner) -> dict[str, Any]:
        """Turn Factory on or off for the project; the owner only, in person.

        Turning it on creates the project's Lead. Turning it off keeps the data.
        """
        factory = factory_for(request, caller.project.user_id)
        project = await asyncio.to_thread(
            factory.settings.update,
            caller.project.id,
            actor_user_id=caller.user_id,
            changes={"enabled": body.enabled},
        )
        if project is None:
            raise not_found()
        return await asyncio.to_thread(settings_view, factory.settings.snapshot(project), caller)

    @router.patch("/projects/{project_id}/factory/settings")
    async def update_factory_settings(
        request: Request, body: FactorySettingsChange, caller: person
    ) -> dict[str, Any]:
        """Change the mandate (Manager or owner) or board readers (owner), in person."""
        changes = body.model_dump(exclude_unset=True)
        factory = factory_for(request, caller.project.user_id)
        if not changes:
            return await asyncio.to_thread(
                settings_view, factory.settings.snapshot(caller.project), caller
            )
        project = await asyncio.to_thread(
            factory.settings.update,
            caller.project.id,
            actor_user_id=caller.user_id,
            actor_level=caller.level,
            changes=changes,
        )
        if project is None:
            raise not_found()
        return await asyncio.to_thread(settings_view, factory.settings.snapshot(project), caller)

    @router.put("/projects/{project_id}/factory/stages")
    async def edit_stages(request: Request, body: StageEdit, caller: editor) -> dict[str, Any]:
        """Replace the project's stages, moving removed stages' tickets (Editor or more)."""
        factory = factory_for(request, caller.project.user_id)
        await asyncio.to_thread(
            factory.require_coordination, caller.source_session_id, "Editing stages"
        )
        stages = await asyncio.to_thread(
            factory.settings.update_stages,
            caller.project.id,
            actor=caller.actor,
            actor_level=caller.level,
            document=body.model_dump(mode="json", exclude={"moves"}),
            moves=body.moves,
        )
        if stages is None:
            raise not_found()
        return stages.document()

    @router.get("/factory/shared-projects")
    async def list_shared_projects(
        request: Request,
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=SHARED_PROJECTS_PAGE, ge=1, le=MAX_LEVELS_BATCH),
    ) -> dict[str, Any]:
        """Factory projects others share with the caller, one page at a time."""
        user_id = require_user(request, access.auth_provider)
        factory = available_factory(request)
        shared, cursor = await asyncio.to_thread(
            factory.shared_projects_page, user_id, after=after, limit=limit
        )
        return {
            "object": "list",
            "data": [shared_project_response(project, level) for project, level in shared],
            "next_cursor": cursor,
        }

    return router


def register(app: FastAPI, access: FactoryAccess) -> None:
    """Mount Factory's routes on *app*; each refuses with 404 while Factory is gated off."""
    # Route modules build on this one's gate, so they're imported once it's defined.
    from omnigent.factory.identity_routes import create_identity_router
    from omnigent.factory.identity_sessions import create_identity_session_router

    app.include_router(create_factory_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_identity_router(access), prefix="/v1", tags=["factory"])
    app.include_router(create_identity_session_router(access), prefix="/v1", tags=["factory"])
