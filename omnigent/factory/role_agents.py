"""A dedicated agent for each Factory project role.

A role (a ``project_identities`` row) whose project names a default agent gets
its own agent at creation, a copy of that default. Per-role state, such as
memory, keys on the agent id, so roles must not share one; the role's own row
keeps its project-specific instructions. An agent someone chooses for the role
stays by reference, and a role whose project names no default keeps inheriting,
since the native default it would run is chosen per host when its session
starts. A server that can't hold project agents leaves the role's agent unset
as before.

A minted agent is never deleted on the role's behalf: the role's sessions stay
in the project after it is gone, so its agent must outlive it. A retained
minted agent is an ordinary project agent — listed with the project's agents,
promotable, removable through the agent routes that already protect sessions —
only the owner's personal lists keep it out.
"""

from __future__ import annotations

import logging
import tarfile
import tempfile
import zlib
from pathlib import Path
from typing import Any, Protocol

import yaml

from omnigent.db.utils import generate_agent_id
from omnigent.entities import Agent, Project
from omnigent.errors import OmnigentError
from omnigent.factory.agent_rules import agent_owner, find_agent, usable_by_identities
from omnigent.server.bundles import copy_agent_bundle
from omnigent.spec import load as load_spec
from omnigent.spec.tar_utils import ExtractionError

_logger = logging.getLogger(__name__)

# Minted role agents carry this marker in their description, which every agent
# read already loads. It tells them apart from agents the owner forked into the
# project without reading the deferred ``project_id`` column outside Factory.
MINTED_AGENT_MARKER = "Factory role agent"


class RoleAgentSource(Protocol):
    """Where role agents are minted: the Factory runtime."""

    @property
    def agent_store(self) -> Any: ...

    @property
    def agent_cache(self) -> Any: ...

    @property
    def artifact_store(self) -> Any: ...

    @property
    def identities(self) -> Any: ...

    @property
    def conversation_store(self) -> Any: ...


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


def _loads_like_the_copy(artifact_store: Any, source: Agent) -> bool:
    """Whether a copy of *source* loads the same spec as *source* loads today.

    A minted copy registers as one of the owner's user agents, so its loads
    expand no environment references and allowlist policy handlers, where an
    operator-authored default expands and runs its own handlers. Only a default
    whose spec survives both unchanged may be copied, so no role's agent ever
    executes differently from the default it replaced.
    """
    try:
        bundle = artifact_store.get(source.bundle_location)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            trusted = load_spec(
                bundle,
                dest=path / "trusted",
                expand_env=True,
                enforce_handler_allowlist=False,
                prune_invalid_sub_agents=True,
            )
            copied = load_spec(
                bundle,
                dest=path / "copied",
                expand_env=False,
                enforce_handler_allowlist=True,
                prune_invalid_sub_agents=True,
            )
    except (
        OmnigentError,
        ExtractionError,
        tarfile.TarError,
        zlib.error,
        EOFError,
        yaml.YAMLError,
        KeyError,
        ValueError,
        ImportError,
        OSError,
    ):
        # A bundle that loads only one way, or not at all, is not copied.
        return False
    return trusted == copied


def mint_role_agent(factory: RoleAgentSource, project: Project, role_name: str) -> Agent | None:
    """Copy the role's default agent into the project; ``None`` when this server can't.

    An operator-authored default is copied only when the copy loads its spec
    unchanged; otherwise the role keeps running the default itself, by
    reference. The bundle is copied first, so a failure below leaves at most an
    orphan blob, never a role whose agent row points nowhere. The copy doesn't
    follow later changes to the project's default or to the source's bundle.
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
    if source.operator_authored and not _loads_like_the_copy(factory.artifact_store, source):
        _logger.info(
            "The default agent %s runs with operator settings its copies can't keep, "
            "so the %s role keeps running it",
            source.name,
            role_name,
        )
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
    """Delete an agent minted moments ago for a role whose create then failed.

    Only a create's own compensation passes here, so no role can hold the agent,
    but an explicit choice or a started session may have found it in that
    window; both are checked before the row goes, and any surprise keeps it.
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
        conversations = factory.conversation_store
        if conversations is not None and conversations.count_sessions_for_agent(agent_id, 1):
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
