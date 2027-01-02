"""Owner-authorized placement and agent choices for human project Managers."""

import asyncio
import logging
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.orm import Session

from omnigent.entities import Agent, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import (
    FactoryAccess,
    FactoryCaller,
    creator_controls,
    factory_for,
    not_found,
)
from omnigent.factory.agent_rules import (
    PROJECT_OR_SERVER_AGENT,
    find_agent,
    require_agent_keeps_approval,
    usable_by_identities,
)
from omnigent.factory.identities import _RoleAgents, agent_is_role_copy
from omnigent.factory.identity_sessions import default_project_agent
from omnigent.factory.identity_store import (
    IDENTITY_MAX_COUNT,
    LEAD_IDENTITY_ID,
    ProjectIdentity,
    retired_identities,
)
from omnigent.factory.module import gate
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.role_agents import effective_native_copy, split_agent_reference
from omnigent.factory.role_launch import role_create_permission_args
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_defaults import _validate_model
from omnigent.factory.session_overlay import (
    SANDBOX_HOST_CHOICE,
    uses_sandbox_placement,
    with_project_defaults,
)
from omnigent.factory.ticket_store import parse_id
from omnigent.harness_aliases import canonicalize_harness
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.launch_resolver import resolve_launch_harness
from omnigent.server.routes._session_create_validation import (
    validate_factory_project_runtime_config,
)
from omnigent.stores.host_store import Host, host_is_live

_logger = logging.getLogger(__name__)
PLACEMENT_KEYS = ("host_id", "workspace", "use_worktree", "base_branch")


class ExpectedPlacement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    host_id: str | None
    workspace: str | None
    use_worktree: bool | None
    base_branch: str | None
    agent_id: str | None


class PlacementChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    placement: dict[str, Any] | None = None
    agent: dict[str, Any] | None = None
    expected: ExpectedPlacement


def _unlisted() -> HTTPException:
    return HTTPException(status_code=422, detail="Pick one of the listed choices")


def _own(identity: ProjectIdentity) -> dict[str, Any]:
    return {
        **{key: identity.session_overrides.get(key) for key in PLACEMENT_KEYS},
        "agent_id": identity.agent_id,
    }


def _public_id(identity: ProjectIdentity) -> str:
    return LEAD_IDENTITY_ID if identity.is_lead else identity.id


class PlacementChoices:
    def __init__(
        self,
        request: Request,
        factory: FactoryRuntime,
        project: Project,
        caller: FactoryCaller,
        identity: ProjectIdentity,
        identities: Sequence[ProjectIdentity],
        *,
        agent_after: str | None = None,
        identity_next_after: str | None = None,
        list_server_agents: bool = True,
    ) -> None:
        self.request = request
        self.factory = factory
        self.project = project
        self.caller = caller
        self.identity = identity
        self.host_store = getattr(request.app.state, "host_store", None)
        self.hosts: dict[str, Host | None] = {}
        self.agents: dict[str, Agent | None] = {}
        host_id = self.effective(identity.session_overrides).get("host_id")
        host = self.get_host(host_id) if host_id and host_id != SANDBOX_HOST_CHOICE else None
        if project.config.get("agent_id"):
            self.project_agent = self._agent(project.config["agent_id"])
        else:
            self.project_agent, _ = default_project_agent(
                request,
                factory,
                SANDBOX_HOST_CHOICE
                if uses_sandbox_placement(identity.session_overrides, project.config)
                or identity.session_overrides.get("host_id") == SANDBOX_HOST_CHOICE
                else host_id,
                project=project,
                configured_harnesses=(
                    host.configured_harnesses if host is not None and self._owned(host) else None
                ),
            )
        if self.project_agent is not None:
            self.agents[self.project_agent.id] = self.project_agent
        self.agent_next_after: str | None = None
        self.identity_next_after = identity_next_after
        self.placements: list[dict[str, Any]] = [
            {"choice": {"from": "project"}, "label": "Use the project's settings"}
        ]
        self.agent_choices: list[dict[str, Any]] = []
        self.sources: dict[str, ProjectIdentity] = {}
        retired = retired_identities(factory_settings(project.config))
        self._add_agent(
            {"from": "project"},
            "The project's agent",
            self.project_agent.id if self.project_agent else None,
        )
        for source in identities:
            if source.id == identity.id or source.id in retired:
                continue
            source_id = _public_id(source)
            self.sources[source_id] = source
            host_id = source.session_overrides.get("host_id")
            host = self.get_host(host_id) if host_id else None
            if self._owned(host):
                self.placements.append(
                    {
                        "choice": {"from": "identity", "identity_id": source_id},
                        "label": f"Same as {source.name}",
                        **self._placement(source.session_overrides),
                    }
                )
            source_explicit, _ = split_agent_reference(project, source.id, source.agent_id)
            if source_explicit:
                self._add_agent(
                    {"from": "identity", "identity_id": source_id},
                    f"The {source.name}'s agent",
                    source_explicit,
                )
        if list_server_agents and factory.agent_store is not None:
            page = factory.agent_store.list(limit=100, after=agent_after)
            self.agent_next_after = page.last_id if page.has_more else None
            for agent in page.data:
                if agent.operator_authored and usable_by_identities(agent, project):
                    self.agents[agent.id] = agent
                    self._add_agent({"from": "server", "agent_id": agent.id}, agent.name, agent.id)
        self.placements[0].update(self._placement(project.config))
        try:
            self.validate_runtime(self.effective({}))
        except HTTPException as exc:
            self.placements[0]["unavailable"] = str(exc.detail)

    def get_host(self, host_id: str) -> Host | None:
        if host_id not in self.hosts:
            self.hosts[host_id] = self.host_store.get_host(host_id) if self.host_store else None
        return self.hosts[host_id]

    def _owned(self, host: Host | None) -> bool:
        return (
            host is not None
            and host.user_id == self.project.user_id
            and host.sandbox_provider is None
        )

    def _effective_agent(
        self, identity_id: str, stored: str | None
    ) -> tuple[str | None, Agent | None, bool]:
        """A role's agent id, agent, and whether it is the role's own, as Start runs it.

        An automatic native copy is judged by the same rule Start uses, against the host's
        default this view resolved. Nothing is minted here.
        """
        explicit, automatic = split_agent_reference(self.project, identity_id, stored)
        if automatic is not None and not self.project.config.get("agent_id"):
            agent = effective_native_copy(
                self.project, identity_id, automatic, self.project_agent, self._agent(automatic)
            )
            if agent is not None and agent.id == automatic:
                return automatic, agent, True
            return None, agent, False
        agent_id = explicit or self.project.config.get("agent_id")
        agent = self._agent(agent_id) if agent_id else self.project_agent
        return agent_id, agent, explicit is not None

    def _shown_agent(
        self,
        identity_id: str,
        stored: str | None,
        agent_id: str | None,
        agent: Agent | None,
        is_role_agent: bool,
    ) -> tuple[str | None, Agent | None, bool]:
        """The agent the view names. An automatic copy is named as the unset role it inherits,
        the host's native default, as before a role had a copy; it is still judged by *agent*.
        """
        _, automatic = split_agent_reference(self.project, identity_id, stored)
        if (
            automatic is not None
            and not self.project.config.get("agent_id")
            and self.project_agent
        ):
            return None, self.project_agent, False
        return agent_id, agent, is_role_agent

    def _agent(self, agent_id: str | None) -> Agent | None:
        if not agent_id:
            return None
        if agent_id not in self.agents:
            self.agents[agent_id] = find_agent(self.factory, agent_id)
        return self.agents[agent_id]

    def _add_agent(self, choice: dict[str, str], label: str, agent_id: str | None) -> None:
        agent = self._agent(agent_id)
        if agent is not None and usable_by_identities(agent, self.project):
            self.agent_choices.append(
                {
                    "choice": choice,
                    "label": agent.name
                    if agent.operator_authored or agent.created_by == self.caller.user_id
                    else label,
                }
            )

    def _placement(self, config: dict[str, Any]) -> dict[str, Any]:
        host_id = config.get("host_id")
        host = self.get_host(host_id) if host_id and host_id != SANDBOX_HOST_CHOICE else None
        return {
            **{key: config.get(key) for key in PLACEMENT_KEYS},
            "host_name": (
                host.name
                if self._owned(host) and host is not None
                else "Sandbox"
                if config.get("host_type") == "managed" or host_id == SANDBOX_HOST_CHOICE
                else None
            ),
            "online": host_is_live(host) if self._owned(host) and host is not None else None,
        }

    def view(self) -> dict[str, Any]:
        effective = self.effective(self.identity.session_overrides)
        placement = self._placement(effective)
        unavailable: dict[str, str] = {}
        host_id = effective.get("host_id")
        if host_id:
            if not self._owned(self.get_host(host_id)):
                unavailable["host"] = (
                    "The owner's host is unavailable. Ask the owner to change it."
                )
            elif not placement["online"]:
                unavailable["host"] = (
                    "The owner's host is offline. Connect a host before starting."
                )
        agent_id, agent, is_role_agent = self._effective_agent(
            self.identity.id, self.identity.agent_id
        )
        # Named as an unset role is, which is how it read before a role had its own copy.
        shown_id, shown, shown_is_role = self._shown_agent(
            self.identity.id, self.identity.agent_id, agent_id, agent, is_role_agent
        )
        label = "The role's agent" if shown_is_role else "The project's agent"
        if agent is None or not usable_by_identities(agent, self.project):
            unavailable["agent"] = "The owner's agent is unavailable. Ask the owner to change it."
        elif shown is not None and (
            shown.operator_authored or shown.created_by == self.caller.user_id
        ):
            label = shown.name
        if not shown_id and shown is not None:
            label = f"{label} (server default)"
        if agent is not None and usable_by_identities(agent, self.project):
            try:
                spec = _RoleAgents(self.factory, self.project, self.request).spec(
                    agent, quiet=True
                )
                effective = self.effective(
                    self.identity.session_overrides,
                    agent_harness=resolve_launch_harness(agent, None, spec),
                )
                _validate_model(
                    self.factory,
                    agent,
                    effective.get("model"),
                    harness_override=effective.get("harness"),
                )
            except (OmnigentError, ValueError, OSError):
                unavailable["model"] = (
                    "The saved model cannot be verified for the owner's agent. "
                    "Ask the owner to change it."
                )
        try:
            self.validate_runtime(effective)
        except HTTPException as exc:
            unavailable.setdefault("placement", str(exc.detail))
        return {
            **placement,
            "agent_name": label if agent is not None else None,
            "agent_next_after": self.agent_next_after,
            "identity_next_after": self.identity_next_after,
            "expected": _own(self.identity),
            "unavailable": unavailable,
            "choices": {"placement": self.placements, "agent": self.agent_choices},
            "can_edit": [] if self.caller.source_session_id else ["placement", "agent"],
        }

    def effective(
        self,
        overrides: dict[str, Any],
        *,
        agent_harness: str | None = None,
        has_own_agent: bool | None = None,
    ) -> dict[str, Any]:
        managed = uses_sandbox_placement(overrides, self.project.config)
        project_agent = (
            getattr(self, "project_agent", None) if self.project.config.get("agent_id") else None
        )
        project_spec = (
            self.factory.agent_cache.peek_spec(project_agent.id, project_agent.bundle_location)
            if project_agent is not None and self.factory.agent_cache is not None
            else None
        )
        config = with_project_defaults(
            overrides,
            self.project.config,
            managed=managed,
            has_own_agent=(
                self.identity.agent_id is not None
                and not agent_is_role_copy(self.project, self.identity)
                if has_own_agent is None
                else has_own_agent
            ),
            agent_harness=agent_harness,
            project_agent_harness=(
                resolve_launch_harness(project_agent, None, project_spec)
                if project_agent is not None
                else None
            ),
        )
        if overrides.get("host_id"):
            config.pop("host_type", None)
        elif managed:
            config["host_type"] = "managed"
        return config

    def validate_runtime(self, effective: dict[str, Any]) -> None:
        config = dict(effective)
        host_id = config.get("host_id")
        if host_id and host_id != SANDBOX_HOST_CHOICE and not self._owned(self.get_host(host_id)):
            raise HTTPException(
                status_code=422,
                detail=(
                    "The owner's host is unavailable. "
                    "Ask the owner to fix the project's host and folder."
                ),
            )
        try:
            asyncio.run(
                validate_factory_project_runtime_config(
                    config, user_id=self.project.user_id, host_store=self
                )
            )
        except OmnigentError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"{exc.message}. Ask the owner to fix the project's host and folder.",
            ) from exc

    def resolve(self, body: PlacementChange, *, personal: bool = True) -> dict[str, Any]:
        """The changes *body* makes; *personal* is whether a newly chosen agent may be one
        of the owner's personal agents (see :func:`usable_by_identities`)."""
        changes: dict[str, Any] = {}
        if body.placement is not None:
            if not any(item["choice"] == body.placement for item in self.placements):
                raise _unlisted()
            source = (
                self.sources[body.placement["identity_id"]].session_overrides
                if body.placement["from"] == "identity"
                else {}
            )
            changes.update({key: source.get(key) for key in PLACEMENT_KEYS})
        if body.agent is not None:
            choice = body.agent
            if choice.get("from") == "server":
                if set(choice) != {"from", "agent_id"} or not isinstance(choice["agent_id"], str):
                    raise _unlisted()
                selected = self._agent(choice["agent_id"])
                if (
                    selected is None
                    or not selected.operator_authored
                    or not usable_by_identities(selected, self.project)
                ):
                    raise _unlisted()
            elif not any(item["choice"] == choice for item in self.agent_choices):
                raise _unlisted()
            selected_agent_id = (
                self.sources[choice["identity_id"]].agent_id
                if choice["from"] == "identity"
                else choice.get("agent_id")
            )
            changes["agent_id"] = parse_id(selected_agent_id) if selected_agent_id else None
        overrides = dict(self.identity.session_overrides)
        agent_changed = changes.get("agent_id", self.identity.agent_id) != self.identity.agent_id
        if agent_changed:
            overrides.pop("harness", None)
            changes["harness"] = None
        for key in PLACEMENT_KEYS:
            if key in changes:
                if changes[key] is None:
                    overrides.pop(key, None)
                else:
                    overrides[key] = changes[key]
        effective = self.effective(overrides)
        self.validate_runtime(effective)
        agent_id, agent, chosen = self._effective_agent(
            self.identity.id, changes.get("agent_id", self.identity.agent_id)
        )
        if agent_id and (agent is None or not usable_by_identities(agent, self.project)):
            raise _unlisted()
        if (
            agent_changed
            and chosen
            and agent is not None
            and not usable_by_identities(agent, self.project, personal=personal)
        ):
            raise HTTPException(status_code=422, detail=PROJECT_OR_SERVER_AGENT)
        role_agents = _RoleAgents(self.factory, self.project, self.request)
        has_own_agent = (
            changes["agent_id"] is not None
            if agent_changed
            else self.identity.agent_id is not None
            and not agent_is_role_copy(self.project, self.identity)
        )
        if agent is not None:
            try:
                require_agent_keeps_approval(self.factory, agent, self.identity.name)
            except OmnigentError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "The selected agent cannot be used by this role. "
                        "Ask the owner to change it."
                    ),
                ) from exc
            agent_harness = resolve_launch_harness(agent, None, role_agents.spec(agent))
            effective = self.effective(
                overrides,
                agent_harness=agent_harness,
                has_own_agent=has_own_agent,
            )
            if agent_changed and changes["agent_id"] is not None:
                native = native_coding_agent_for_harness(agent_harness)
                project_harness = canonicalize_harness(self.project.config.get("harness"))
                if (
                    native is not None
                    and project_harness
                    and project_harness != "auto"
                    and native.harness != project_harness
                ):
                    # A concrete project harness must not replace the newly chosen agent's.
                    changes["harness"] = overrides["harness"] = native.harness
                    effective = self.effective(overrides)
            try:
                _validate_model(
                    self.factory,
                    agent,
                    effective.get("model"),
                    harness_override=effective.get("harness"),
                )
            except OmnigentError as exc:
                raise HTTPException(status_code=422, detail=exc.message) from exc
        preserve_mode = not self.caller.is_owner and (
            agent_changed
            or overrides.get("harness") != self.identity.session_overrides.get("harness")
        )
        mode = overrides.get("permission_mode")
        if preserve_mode and mode is None:
            mode = self.effective(self.identity.session_overrides).get("permission_mode")
        if (agent_changed or preserve_mode) and mode is not None:
            harness = None
            if agent is not None:
                harness, _ = role_agents.launch(
                    agent.id, overrides, self.identity.name, has_own_agent=has_own_agent
                )
            if harness is not None or (
                preserve_mode and "permission_mode" not in self.identity.session_overrides
            ):
                try:
                    role_create_permission_args(harness, mode)
                except OmnigentError as exc:
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            "This role's permission mode isn't available for the new "
                            "agent; the owner must choose a mode first."
                        ),
                    ) from exc
            if preserve_mode and "permission_mode" not in self.identity.session_overrides:
                changes["permission_mode"] = mode
        return changes


def create_identity_placement_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    person = Annotated[
        FactoryCaller, Depends(gate(access, min_level=LEVEL_MANAGE, human_only=True))
    ]
    path = "/projects/{project_id}/factory/identities/{identity_id}/placement"

    @router.get(path)
    async def get_placement(
        request: Request,
        identity_id: str,
        caller: person,
        agent_after: str | None = None,
        identity_after: str | None = None,
        identity_limit: int = Query(
            default=IDENTITY_MAX_COUNT + 1, ge=1, le=IDENTITY_MAX_COUNT + 1
        ),
    ) -> dict[str, Any]:
        factory = factory_for(request, caller.project.user_id)

        def read() -> dict[str, Any]:
            identity = factory.identities.get_identity(caller.project.id, identity_id)
            if identity is None:
                raise not_found()
            identities = factory.identities.list_identities(
                caller.project.id, limit=identity_limit, after=identity_after
            )
            return PlacementChoices(
                request,
                factory,
                caller.project,
                caller,
                identity,
                identities.items,
                agent_after=agent_after,
                identity_next_after=identities.next_cursor,
            ).view()

        return await asyncio.to_thread(read)

    @router.put(path)
    async def put_placement(request: Request, identity_id: str, caller: person) -> Any:
        factory = factory_for(request, caller.project.user_id)
        try:
            body = PlacementChange.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            raise _unlisted() from exc
        if body.placement is None and body.agent is None:
            raise _unlisted()
        # A non-owner Manager who names an agent reads the team first; a team that can't be
        # read refuses the write. On a team project that Manager copies only a project or
        # server agent; on a personal project, also one of the owner's personal agents.
        personal = caller.is_owner or not await asyncio.to_thread(
            creator_controls, factory, caller, needed=body.agent is not None
        )
        owner_user_id = caller.project.user_id

        def authorize(project: Project, session: Session) -> None:
            nonlocal owner_user_id
            owner_user_id = project.user_id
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

        def resolve(
            project: Project, identity: ProjectIdentity, identities: Sequence[ProjectIdentity]
        ) -> dict[str, Any]:
            if identity.id in retired_identities(factory_settings(project.config)):
                raise HTTPException(status_code=422, detail="Restore the role first")
            return PlacementChoices(
                request,
                factory,
                project,
                caller,
                identity,
                identities,
                list_server_agents=False,
            ).resolve(body, personal=personal)

        # The transaction chooses the host; launch admission covers the derived placement.
        identity, saved = await asyncio.to_thread(
            factory.identities.update_placement,
            caller.project.id,
            identity_id,
            actor_user_id=caller.user_id,
            expected=body.expected.model_dump(),
            authorize=authorize,
            resolve=resolve,
        )
        current = _own(identity)
        if not saved:
            return JSONResponse(status_code=409, content={"current": current})
        for key, value in current.items():
            if value != getattr(body.expected, key):
                _logger.info(
                    "Identity placement changed actor=%s project=%s identity=%s "
                    "key=%s old=%r new=%r",
                    caller.user_id,
                    identity.project_id,
                    identity.id,
                    key,
                    getattr(body.expected, key),
                    value,
                )
        if access.announce_projects_changed is not None:
            access.announce_projects_changed(owner_user_id)
        return current

    return router
