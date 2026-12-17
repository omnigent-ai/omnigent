"""A dedicated agent for each Factory project role.

A role (a ``project_identities`` row) whose project names a default agent gets
its own agent at creation, a copy of that default. Per-role state, such as
memory, keys on the agent id, so roles must not share one; the role's own row
keeps its project-specific instructions. An agent someone chooses for the role
stays by reference, and a role whose project names no default keeps inheriting,
since the native default it would run is chosen per host when its session
starts. A server that can't hold project agents leaves the role's agent unset
as before.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from omnigent.db.utils import generate_agent_id
from omnigent.entities import Agent, Project
from omnigent.factory.agent_rules import agent_owner, find_agent, usable_by_identities
from omnigent.server.bundles import copy_agent_bundle

_logger = logging.getLogger(__name__)

# Minted role agents carry this marker in their description, which every agent
# read already loads. It tells them apart from agents the owner forked into the
# project without reading the deferred ``project_id`` column outside Factory.
MINTED_AGENT_MARKER = "Factory role agent"


class RoleAgentSource(Protocol):
    """Where role agents are minted and forgotten: the Factory runtime."""

    @property
    def agent_store(self) -> Any: ...

    @property
    def agent_cache(self) -> Any: ...

    @property
    def artifact_store(self) -> Any: ...

    @property
    def identities(self) -> Any: ...


def minted_agent_description(role_name: str) -> str:
    """The description that marks an agent as one Factory minted for *role_name*."""
    return f"{MINTED_AGENT_MARKER}: {role_name}"


def is_minted_role_agent(agent: Agent) -> bool:
    """Whether *agent* is one Factory minted for a role, not one the owner added."""
    return isinstance(agent.description, str) and agent.description.startswith(MINTED_AGENT_MARKER)


def default_role_agent(factory: RoleAgentSource, project: Project) -> Agent | None:
    """The project's default agent when its identities may run it, else ``None``.

    Only a default the project names is copied: the native default a project
    without one would run is chosen per host when a session starts, so freezing
    it at creation would pin a role to a harness its host may not have.
    """
    configured = project.config.get("agent_id")
    if not isinstance(configured, str):
        return None
    agent = find_agent(factory, configured)
    if agent is not None and usable_by_identities(agent, project):
        return agent
    return None


def mint_role_agent(factory: RoleAgentSource, project: Project, role_name: str) -> Agent | None:
    """Copy the role's default agent into the project; ``None`` when this server can't.

    The bundle is copied first, so a failure below leaves at most an orphan blob,
    never a role whose agent row points nowhere. The copy doesn't follow later
    changes to the project's default or to the source agent's own bundle.
    """
    source = default_role_agent(factory, project)
    store = factory.agent_store
    if (
        source is None
        or store is None
        or not store.supports_user_agents
        or factory.artifact_store is None
    ):
        return None
    agent_id = generate_agent_id()
    location = copy_agent_bundle(factory.artifact_store, source.bundle_location, agent_id)
    return store.create_project_agent(
        agent_id,
        source.name,
        location,
        owner=agent_owner(project),
        project_id=project.id,
        description=minted_agent_description(role_name),
    )


def minted_role_agent_id(factory: RoleAgentSource, project: Project, role_name: str) -> str | None:
    """The id of a fresh agent for a new role, or ``None`` to keep inheriting."""
    try:
        agent = mint_role_agent(factory, project, role_name)
    except Exception:
        _logger.warning("Could not give the %s role its own agent", role_name, exc_info=True)
        return None
    return agent.id if agent is not None else None


def forget_role_agent(factory: RoleAgentSource, project: Project, agent_id: str | None) -> None:
    """Delete a role's minted agent once nothing in the project runs it.

    Agents the owner chose stay: only ones Factory minted are removed, and only
    while they belong to the project and no identity references them.
    """
    if not agent_id or factory.agent_store is None:
        return
    try:
        agent = find_agent(factory, agent_id)
        if (
            agent is None
            or not is_minted_role_agent(agent)
            or agent.project_id != project.id
            or agent.created_by != agent_owner(project)
        ):
            return
        identities = factory.identities.list_identities(project.id).items
        if any(identity.agent_id == agent_id for identity in identities):
            return
        factory.agent_store.delete(agent_id)
    except Exception:
        _logger.warning("Could not remove the minted agent %s", agent_id, exc_info=True)


def mint_lead_agent(factory: RoleAgentSource, project: Project, actor_user_id: str | None) -> None:
    """Give a project's freshly created Lead its own agent, like every other role.

    Runs after the enable that created the Lead has committed, so a failure here
    leaves a Lead that inherits the project's default as before.
    """
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID

    try:
        lead = factory.identities.get_identity(project.id, LEAD_IDENTITY_UUID)
        if lead is None or lead.agent_id is not None:
            return
        agent_id = minted_role_agent_id(factory, project, lead.name)
        if agent_id is not None:
            factory.identities.update_identity(
                project.id, lead.id, actor_user_id=actor_user_id, agent_id=agent_id
            )
    except Exception:
        _logger.warning("Could not give the Lead its own agent", exc_info=True)
