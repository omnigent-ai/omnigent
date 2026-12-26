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
— and out of the owner's personal lists, which exclude project agents by
scope, not by any marker on the row: nothing the owner can edit moves an
agent between lists.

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
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import yaml
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import builtin_agent_id
from omnigent.entities import Agent, Project
from omnigent.errors import OmnigentError
from omnigent.factory.agent_rules import agent_owner, find_agent, usable_by_identities
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
from omnigent.server.bundles import _read_bundle_for_copy, copy_agent_bundle
from omnigent.spec import extract_safe
from omnigent.spec import load as load_spec
from omnigent.spec.tar_utils import ExtractionError

if TYPE_CHECKING:
    from omnigent.native.native_coding_agents import NativeCodingAgent

_logger = logging.getLogger(__name__)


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
    stored, and the role's own create transaction inserts the row.

    Its description is the source agent's own, copied like a fork's — never
    identity text, which the agent row (a different storage domain, with no
    Factory encryption and reads by every project reader) must not carry."""

    agent_id: str
    name: str
    bundle_location: str
    owner: str | None
    description: str | None


#: The namespace a role's own agent id derives in. Deriving it from the role
#: makes the copy recognizable without a provenance column: the same role
#: always names the same agent, and a fork or another role's copy never does.
#: An agent id is a secret to no one — authorization reads the agent's row and
#: the owner's authority, never the id's unguessability, the same as every
#: built-in's deterministic id — so a predictable shape gives nothing away.
_ROLE_AGENT_ID_NAMESPACE = uuid.UUID("6d0bc14e-a076-4fcd-9890-6a4561185d9a")

#: The namespace an automatic native copy's id derives in, distinct from the role's
#: namespace above. A copy of a named default that happens to be a native agent must
#: never look like an automatic copy: its id is the role's named-default id, and an
#: automatic copy's id is this one, so the id alone says which the role holds.
_NATIVE_COPY_ID_NAMESPACE = uuid.UUID("3f9a2c71-6b8e-4d15-9a2f-c4e1b7d05a86")


def role_agent_id(
    workspace_id: int, project_id: str, identity_id: str, source_agent_id: str
) -> str:
    """The id of the agent a role was given — the copy Factory makes for it of
    *source_agent_id*, the project default the copy came from.

    Same shape as :func:`generate_agent_id` (bare 32-char hex), but derived
    from the role and its source, so the identity that runs it can always
    tell its own copy of the default it names from any other agent — a
    chosen one, or a copy of a default the project has since replaced — and
    a re-mint of the same role and default finds the copy it already has
    instead of piling up another.
    """
    return uuid.uuid5(
        _ROLE_AGENT_ID_NAMESPACE,
        f"{workspace_id}/{project_id}/{identity_id}/{source_agent_id}",
    ).hex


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


def _prepare(factory: RoleAgentSource, project: Project, identity_id: str) -> PreparedAgent | None:
    """Prepare a fresh agent for a new role: everything but its row, under the
    id the role derives from the default it copies.

    An operator-authored default is copied only when the copy loads its spec
    unchanged; otherwise the role keeps running the default itself, by
    reference. The bundle is read once, for that check and for the copy: role
    creation runs on MCP hot paths. The copy is stored before any row exists,
    so a create that never lands leaves at most an orphan blob, never a row
    pointing nowhere. The copy doesn't follow later changes to the project's
    default or to the source's own bundle.
    """
    source = default_role_agent(factory, project)
    if source is None:
        return None
    return _prepare_from(
        factory,
        project,
        source,
        role_agent_id(current_workspace_id(), project.id, identity_id, source.id),
    )


def _prepare_from(
    factory: RoleAgentSource,
    project: Project,
    source: Agent,
    agent_id: str,
) -> PreparedAgent | None:
    """Prepare a role's copy of an already-resolved *source* default, under
    *agent_id*: everything but its row (see :func:`_prepare`)."""
    store = factory.agent_store
    artifact_store = factory.artifact_store
    if store is None or not store.supports_user_agents or artifact_store is None:
        return None
    bundle = _read_bundle_for_copy(artifact_store, source.bundle_location)
    if source.operator_authored and not _loads_like_the_copy(bundle):
        _logger.info(
            "The default agent %s runs with operator settings its copies can't keep, "
            "so the role keeps running it",
            source.name,
        )
        return None
    location = copy_agent_bundle(artifact_store, source.bundle_location, agent_id, data=bundle)
    return PreparedAgent(
        agent_id=agent_id,
        name=source.name,
        bundle_location=location,
        owner=agent_owner(project),
        description=source.description,
    )


def prepare_role_agent(
    factory: RoleAgentSource, project: Project, identity_id: str
) -> PreparedAgent | None:
    """A prepared agent for a new role — whose id the role itself derives from
    the default it copies — or ``None`` for it to keep inheriting.

    A preparation that fails outright leaves the role running the project's
    default, as it always did when this server couldn't hold project agents.
    """
    try:
        return _prepare(factory, project, identity_id)
    except Exception:
        _logger.warning("Could not prepare an agent for a new role", exc_info=True)
        return None


def native_copy_id(project_id: str, identity_id: str, native_agent_name: str) -> str:
    """The id of a role's automatic copy of the native default named *native_agent_name*.

    Derived in its own namespace from the native's built-in id, not its row's id, so
    the copy names the same native default on every server, and never equals the id
    of the role's copy of a named default.
    """
    return uuid.uuid5(
        _NATIVE_COPY_ID_NAMESPACE,
        f"{current_workspace_id()}/{project_id}/{identity_id}/{builtin_agent_id(native_agent_name)}",
    ).hex


def native_role_copy_source(
    project: Project, identity_id: str, agent_id: str | None
) -> NativeCodingAgent | None:
    """The native default *agent_id* is a role's automatic copy of, or ``None``.

    A pure derivation: no agent is read. Only the automatic copies' own namespace
    matches, so a role's copy of a named default is never one, whichever agent it
    copies.
    """
    if agent_id is None:
        return None
    for native in NATIVE_CODING_AGENTS:
        if agent_id == native_copy_id(project.id, identity_id, native.agent_name):
            return native
    return None


def split_agent_reference(
    project: Project, identity_id: str, agent_id: str | None
) -> tuple[str | None, str | None]:
    """A role's stored agent as ``(explicit, automatic)``: an explicit choice, or an automatic
    native copy the role's host default may replace. Exactly one is set, or neither.

    A pure derivation, no read. Start, the views and the edits resolve the pair alike, so
    an automatic copy never reads as a choice in one place and as inherited in another.
    """
    if (
        agent_id is not None
        and native_role_copy_source(project, identity_id, agent_id) is not None
    ):
        return None, agent_id
    return agent_id, None


def effective_native_copy(
    project: Project,
    identity_id: str,
    stored_copy_id: str,
    host_native: Agent | None,
    loaded_copy: Agent | None,
) -> Agent | None:
    """The agent an automatic copy runs: decided here for Start, the views, the edits and
    placement alike, so they cannot disagree.

    The host's native default is the source the copy follows. Start reuses the role's
    stored copy of that same default when it is loaded and usable, so that copy is what
    runs, edits to it included. With no usable native default, the stored copy runs if it
    is usable. Otherwise the native default runs by reference, and Start copies it. Nothing
    is minted here.
    """
    copy_usable = loaded_copy is not None and usable_by_identities(loaded_copy, project)
    if host_native is None or not usable_by_identities(host_native, project):
        return loaded_copy if copy_usable else None
    if (
        loaded_copy is not None
        and copy_usable
        and loaded_copy.id
        == stored_copy_id
        == native_copy_id(project.id, identity_id, host_native.name)
    ):
        return loaded_copy
    return host_native


def mint_role_agent(factory: RoleAgentSource, project: Project, identity_id: str) -> Agent | None:
    """Store a fresh agent for a role that already exists: its copy of the
    default the project names NOW.

    The row lands in its own transaction, so a claim that loses to the owner's
    concurrent choice (the Lead's mint) keeps it as a retained project agent.
    The id derives from the role and that current default, so a re-mint of the
    same role and default finds the copy it already has instead of piling up
    another — and a role whose default changed gets a copy of the new one,
    never a retained copy of the old, whose row stays untouched for the
    sessions that still run it. ``None`` when the project names no default
    this server can copy: the role then inherits, as plain as that.
    """
    source = default_role_agent(factory, project)
    if source is None:
        return None
    copy_id = role_agent_id(current_workspace_id(), project.id, identity_id, source.id)
    return _mint_copy_of(factory, project, source, copy_id)


def mint_role_copy(
    factory: RoleAgentSource, project: Project, source: Agent, copy_id: str
) -> Agent | None:
    """Store a role's copy of *source* under *copy_id* when a session starts: an existing
    copy is reused, a missing one is minted again under the same id.

    A failure of any kind returns ``None``: the session then runs *source* by
    reference, and a copy never fails a start.
    """
    try:
        return _mint_copy_of(factory, project, source, copy_id)
    except Exception:
        _logger.warning("Could not give the role its own copy of a default", exc_info=True)
        return None


def _mint_copy_of(
    factory: RoleAgentSource, project: Project, source: Agent, agent_id: str
) -> Agent | None:
    """The role's copy of *source* under *agent_id*: the existing one when it has it,
    else a new one."""
    if factory.agent_store is None:
        return None
    retained = factory.agent_store.get_for_factory(agent_id)
    if retained is not None:
        return retained
    prepared = _prepare_from(factory, project, source, agent_id)
    if prepared is None:
        return None
    try:
        return factory.agent_store.create_project_agent(
            prepared.agent_id,
            prepared.name,
            prepared.bundle_location,
            owner=prepared.owner,
            project_id=project.id,
            description=prepared.description,
        )
    except IntegrityError:
        # A concurrent mint of the same role and default won the insert. The
        # winner is the copy this one was making: reload it, check it really
        # is — this project's, its owner's, a user agent — and return it; a
        # concurrent winner is not an unavailable default.
        winner = factory.agent_store.get_for_factory(agent_id)
        if (
            winner is not None
            and winner.kind == "user"
            and winner.project_id == project.id
            and winner.created_by == prepared.owner
        ):
            return winner
        raise


def minted_role_agent_id(
    factory: RoleAgentSource, project: Project, identity_id: str
) -> str | None:
    """The id of a fresh agent for an existing role, or ``None`` to keep inheriting."""
    try:
        agent = mint_role_agent(factory, project, identity_id)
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
        agent_id = minted_role_agent_id(factory, project, lead.id)
        if agent_id is not None:
            factory.identities.update_identity(
                project.id, lead.id, actor_user_id=actor_user_id, agent_id_if_unset=agent_id
            )
    except Exception:
        _logger.warning("Could not give the Lead its own agent", exc_info=True)
