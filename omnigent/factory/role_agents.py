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
promotable, removable through the agent routes that already protect sessions
— only the owner's personal lists keep it out.

A role's agent is prepared before its create runs — the default's bundle read
once, checked, copied — and its row lands inside the create's own write
transaction, after the locked checks: a create the store refuses, before the
lock or under it, allocates no agent, leaving at most a bundle copy nothing
references. The identity and agent stores share the Omnigent database, so both
rows commit or neither does.
"""

from __future__ import annotations

import logging
import tarfile
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

from omnigent.db.utils import generate_agent_id
from omnigent.entities import Agent, Project
from omnigent.errors import OmnigentError
from omnigent.factory.agent_rules import agent_owner, find_agent, usable_by_identities
from omnigent.server.bundles import _read_bundle_for_copy, copy_agent_bundle
from omnigent.spec import extract_safe
from omnigent.spec import load as load_spec
from omnigent.spec.tar_utils import ExtractionError

_logger = logging.getLogger(__name__)

# Minted role agents carry this marker, and only this marker, as their
# description: it tells them apart from agents the owner forked into the
# project without reading the deferred ``project_id`` column outside Factory.
# No identity text is copied into the agent row — a different storage domain,
# with no Factory encryption and reads by every project reader — so a name the
# identity store redacts stays redacted everywhere.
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


@dataclass(frozen=True)
class PreparedAgent:
    """A minted agent with everything but its row: its bundle copy is already
    stored, and the role's own create transaction inserts the row."""

    agent_id: str
    name: str
    bundle_location: str
    owner: str | None
    description: str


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


def _loads_like_the_copy(bundle: bytes) -> bool:
    """Whether a copy of this bundle loads the same spec the bundle loads today.

    A minted copy registers as one of the owner's user agents, so its loads
    expand no environment references and allowlist policy handlers, where an
    operator-authored default expands and runs its own handlers. Only a bundle
    whose spec survives both unchanged may be copied, so no role's agent ever
    executes differently from the default it replaced. Both loads read one
    extraction, so nothing rooted at it — a skill's directory, say — can
    differ between them.
    """
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bundle"
            extract_safe(bundle, root)
            trusted = load_spec(
                root,
                expand_env=True,
                enforce_handler_allowlist=False,
                prune_invalid_sub_agents=True,
            )
            copied = load_spec(
                root,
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


def _prepare(factory: RoleAgentSource, project: Project) -> PreparedAgent | None:
    """Prepare a fresh agent for a new role: everything but its row.

    An operator-authored default is copied only when the copy loads its spec
    unchanged; otherwise the role keeps running the default itself, by
    reference. The bundle is read once, for that check and for the copy: role
    creation runs on MCP hot paths. The copy is stored before any row exists,
    so a create that never lands leaves at most an orphan blob, never a row
    pointing nowhere. The copy doesn't follow later changes to the project's
    default or to the source's own bundle.
    """
    source = default_role_agent(factory, project)
    store = factory.agent_store
    artifact_store = factory.artifact_store
    if source is None or store is None or not store.supports_user_agents or artifact_store is None:
        return None
    bundle = _read_bundle_for_copy(artifact_store, source.bundle_location)
    if source.operator_authored and not _loads_like_the_copy(bundle):
        _logger.info(
            "The default agent %s runs with operator settings its copies can't keep, "
            "so the role keeps running it",
            source.name,
        )
        return None
    agent_id = generate_agent_id()
    location = copy_agent_bundle(artifact_store, source.bundle_location, agent_id, data=bundle)
    return PreparedAgent(
        agent_id=agent_id,
        name=source.name,
        bundle_location=location,
        owner=agent_owner(project),
        description=MINTED_AGENT_MARKER,
    )


def prepare_role_agent(factory: RoleAgentSource, project: Project) -> PreparedAgent | None:
    """A prepared agent for a new role, or ``None`` for it to keep inheriting.

    A preparation that fails outright leaves the role running the project's
    default, as it always did when this server couldn't hold project agents.
    """
    try:
        return _prepare(factory, project)
    except Exception:
        _logger.warning("Could not prepare an agent for a new role", exc_info=True)
        return None


def mint_role_agent(factory: RoleAgentSource, project: Project) -> Agent | None:
    """Store a fresh agent for a role that already exists, from its prepared copy.

    The row lands in its own transaction, so a claim that loses to the owner's
    concurrent choice (the Lead's mint) keeps it as a retained project agent.
    """
    prepared = _prepare(factory, project)
    if prepared is None:
        return None
    return factory.agent_store.create_project_agent(
        prepared.agent_id,
        prepared.name,
        prepared.bundle_location,
        owner=prepared.owner,
        project_id=project.id,
        description=prepared.description,
    )


def minted_role_agent_id(factory: RoleAgentSource, project: Project) -> str | None:
    """The id of a fresh agent for an existing role, or ``None`` to keep inheriting."""
    try:
        agent = mint_role_agent(factory, project)
    except Exception:
        _logger.warning("Could not give the role its own agent", exc_info=True)
        return None
    return agent.id if agent is not None else None


def mint_lead_agent(factory: RoleAgentSource, project: Project, actor_user_id: str | None) -> None:
    """Give a project's freshly created Lead its own agent, like every other role.

    Runs after the enable that created the Lead has committed, so a failure here
    leaves a Lead that inherits the project's default as before. The minted id
    is claimed only while the Lead still names no agent, inside the write
    transaction: an agent the owner chose while it was minted stands, and the
    unused mint stays as a retained project agent.
    """
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID

    try:
        lead = factory.identities.get_identity(project.id, LEAD_IDENTITY_UUID)
        if lead is None or lead.agent_id is not None:
            return
        agent_id = minted_role_agent_id(factory, project)
        if agent_id is not None:
            factory.identities.update_identity(
                project.id, lead.id, actor_user_id=actor_user_id, agent_id_if_unset=agent_id
            )
    except Exception:
        _logger.warning("Could not give the Lead its own agent", exc_info=True)
