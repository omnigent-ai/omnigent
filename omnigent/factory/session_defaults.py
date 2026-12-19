"""Allowlisted project launch defaults, with human Manager model and effort edits."""

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from omnigent.entities import Agent, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for, not_found
from omnigent.factory.agent_rules import usable_by_identities
from omnigent.factory.module import gate
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_overlay import SANDBOX_HOST_CHOICE
from omnigent.harness_aliases import canonicalize_harness
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.routes._session_create_validation import (
    validate_acp_spec_models,
    validate_session_model_metadata,
)
from omnigent.stores.host_store import host_is_live

_logger = logging.getLogger(__name__)
_FIELDS = (
    "host_type",
    "host_id",
    "workspace",
    "use_worktree",
    "base_branch",
    "agent_id",
    "model",
    "effort",
)


class ExpectedDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None
    effort: str | None


class DefaultsChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = None
    effort: str | None = None
    expected: ExpectedDefaults


def _agent(factory: FactoryRuntime, project: Project) -> Agent | None:
    agent_id = project.config.get("agent_id")
    return factory.agent_store.get(agent_id) if agent_id and factory.agent_store else None


def _validate_model(
    factory: FactoryRuntime,
    agent: Agent | None,
    model: str | None,
    *,
    harness_override: str | None = None,
) -> str | None:
    """Validate *model* for the agent and return the agent's harness, or None."""
    if agent is None or factory.agent_cache is None:
        return None
    try:
        spec = factory.agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except (KeyError, ValueError, OSError) as exc:
        raise OmnigentError(
            "The owner's agent cannot be read. Ask the owner to change it.",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    harness = canonicalize_harness(
        harness_override or spec.executor.config.get("harness") or spec.executor.type
    )
    if harness == "acp":
        validate_acp_spec_models(spec, model, harness_override)
    return harness


def _view(request: Request, factory: FactoryRuntime, caller: FactoryCaller) -> dict[str, Any]:
    project = caller.project
    result = {key: project.config.get(key) for key in _FIELDS}
    unavailable: dict[str, str] = {}
    host_id = result["host_id"]
    host_name = None
    if host_id and host_id != SANDBOX_HOST_CHOICE:
        hosts = getattr(request.app.state, "host_store", None)
        host = hosts.get_host(host_id) if hosts else None
        if host is None or host.user_id != project.user_id:
            unavailable["host"] = "The owner's host is unavailable. Ask the owner to change it."
        else:
            host_name = host.name
            if not host_is_live(host):
                unavailable["host"] = "The owner's host is offline. Ask the owner to change it."
    agent = _agent(factory, project)
    agent_name = None
    # Names the agent's harness, so a Manager who can't list the owner's agent still
    # sees its model and effort choices.
    harness = None
    if result["agent_id"]:
        agent_name = "The owner's agent"
        if agent is None or not usable_by_identities(agent, project):
            unavailable["agent"] = "The owner's agent is unavailable. Ask the owner to change it."
        else:
            if agent.operator_authored or agent.created_by == caller.user_id:
                agent_name = agent.name
            try:
                harness = _validate_model(factory, agent, result["model"])
            except (OmnigentError, ValueError, OSError):
                unavailable["model"] = (
                    "The saved model cannot be verified for the owner's agent. "
                    "Ask the owner to change it."
                )
    return {
        **result,
        "host_name": host_name,
        "agent_name": agent_name,
        "harness": harness,
        "unavailable": unavailable,
        "can_edit": ["model", "effort"] if caller.source_session_id is None else [],
    }


def create_session_defaults_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    manager = Annotated[FactoryCaller, Depends(gate(access, min_level=LEVEL_MANAGE))]
    person = Annotated[
        FactoryCaller, Depends(gate(access, min_level=LEVEL_MANAGE, human_only=True))
    ]
    path = "/projects/{project_id}/factory/session-defaults"

    @router.get(path)
    async def get_defaults(request: Request, caller: manager) -> dict[str, Any]:
        factory = factory_for(request, caller.project.user_id)
        return await asyncio.to_thread(_view, request, factory, caller)

    @router.patch(path)
    async def patch_defaults(request: Request, body: DefaultsChange, caller: person) -> Any:
        factory = factory_for(request, caller.project.user_id)
        model, effort = validate_session_model_metadata(
            model_override=body.model, reasoning_effort=body.effort
        )
        changes = {
            key: value
            for key, value in (("model", model), ("effort", effort))
            if key in body.model_fields_set
        }

        def authorize(project: Project, session: Session) -> None:
            if (
                not factory.may_be_enabled()
                or not factory.enabled_for(project.user_id)
                or not factory.project_active(project)
            ):
                raise not_found()
            level = factory.project_level(project, caller.user_id, session=session)
            if level is None:
                raise not_found()
            if level < LEVEL_MANAGE:
                raise OmnigentError(
                    "This needs Manager access to the project", code=ErrorCode.FORBIDDEN
                )
            if "model" in changes:
                agent = _agent(factory, project)
                if agent is not None and usable_by_identities(agent, project):
                    _validate_model(factory, agent, model)

        project, saved = await asyncio.to_thread(
            factory.settings.update_session_defaults,
            caller.project.id,
            actor_user_id=caller.user_id,
            expected=body.expected.model_dump(),
            changes=changes,
            authorize=authorize,
        )
        current = {key: project.config.get(key) for key in ("model", "effort")}
        if not saved:
            return JSONResponse(status_code=409, content={"current": current})
        for key in changes:
            _logger.info(
                "Project session default changed actor=%s project=%s key=%s old=%r new=%r",
                caller.user_id,
                project.id,
                key,
                getattr(body.expected, key),
                current[key],
            )
        if access.announce_projects_changed is not None:
            access.announce_projects_changed(project.user_id)
        return current

    return router
