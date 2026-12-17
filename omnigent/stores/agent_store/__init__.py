"""Agent store — manages registered agents."""

from __future__ import annotations

import builtins
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from omnigent.entities import Agent, PagedList

if TYPE_CHECKING:
    # The runner and the host import this module before any database exists, so
    # the session type stays annotation-only, never an import.
    from sqlalchemy.orm import Session

_UNSET: Any = object()


def is_original_agent(agent_id: str, bundle_location: str) -> bool:
    """Whether an agent is an original: its bundle is stored under its own id.

    Installs, uploads, edits and forks all store an agent's bundle under its own id. A
    fork or switch copy made by an older server stores the bundle of the agent it copied
    instead; the owner's agent lists skip such copies. Whether a conversation uses the
    agent plays no part.

    :param agent_id: The agent's id, e.g. ``"0f1a2b3c..."``.
    :param bundle_location: Its artifact key, e.g. ``"0f1a2b3c.../<sha256>"``.
    """
    return bundle_location.startswith((f"{agent_id}/", f"ag_{agent_id}/"))


class AgentStore(ABC):
    """
    Abstract base for agent persistence.

    Manages the lifecycle of registered template agents: creation
    with template-name uniqueness enforcement, lookup by ID or name,
    paginated listing, and deletion.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the agent store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///agents.db"`` for SQLAlchemy or a
            filesystem path for file-backed stores.
        """
        self.storage_location = storage_location

    @abstractmethod
    def create(
        self,
        agent_id: str,
        name: str,
        bundle_location: str,
        description: str | None = None,
    ) -> Agent:
        """
        Register a new template agent. Name must be unique among
        template agents and raises if a template with that name
        already exists.

        :param agent_id: Pre-generated unique agent identifier,
            e.g. ``"ag_0f1a2b3c..."``. Caller generates this so
            the bundle location can be computed before persisting.
        :param name: Human-readable agent name. Must be unique
            among template agents, e.g. ``"code-assistant"``.
        :param bundle_location: Artifact store key for the bundle,
            e.g. ``"ag_abc123/a1b2c3d4e5f6..."``.
        :param description: Optional free-text description of the
            agent's purpose.
        :returns: The newly created :class:`Agent`.
        """
        ...

    @abstractmethod
    def get(self, agent_id: str) -> Agent | None:
        """
        Return the agent, or ``None`` if it does not exist.

        :param agent_id: Unique agent identifier,
            e.g. ``"agent_abc123"``.
        :returns: The :class:`Agent` if found, otherwise ``None``.
        """
        ...

    def get_for_factory(self, agent_id: str) -> Agent | None:
        """Read an agent's project scope, only after the caller passes the Factory gate."""
        return self.get(agent_id)

    def get_many(self, agent_ids: builtins.list[str]) -> dict[str, Agent]:
        """Batch-fetch agent metadata, omitting missing ids.

        Does not require ``session_id`` resolution; use ``get`` for session authorization.
        """
        return {agent_id: agent for agent_id in set(agent_ids) if (agent := self.get(agent_id))}

    @abstractmethod
    def get_by_name(self, name: str) -> Agent | None:
        """
        Look up a registered template agent by its unique name.

        :param name: The template agent's unique name,
            e.g. ``"code-assistant"``.
        :returns: The :class:`Agent` if found, otherwise ``None``.
        """
        ...

    @abstractmethod
    def list(
        self,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
    ) -> PagedList[Agent]:
        """
        List registered template agents with cursor-based pagination.

        ``order`` controls the sort direction on ``created_at``
        (``"desc"`` = newest-first, ``"asc"`` = oldest-first).

        :param limit: Maximum number of agents to return.
        :param after: Cursor agent ID; only return agents appearing
            *after* this agent in the sort order,
            e.g. ``"agent_abc123"``.
        :param before: Cursor agent ID; only return agents appearing
            *before* this agent in the sort order.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :returns: A :class:`PagedList` of :class:`Agent` objects.
        """
        ...

    @abstractmethod
    def get_names(self, agent_ids: builtins.list[str]) -> dict[str, str]:
        """
        Batch-fetch agent names for a list of IDs.

        Returns a mapping from agent ID to agent name. IDs that do not
        exist in the store are silently omitted from the result.

        :param agent_ids: List of agent identifiers to look up,
            e.g. ``["ag_abc123", "ag_def456"]``.
        :returns: Mapping of ``{agent_id: agent_name}`` for found
            agents.
        """
        ...

    @abstractmethod
    def update(
        self,
        agent_id: str,
        bundle_location: str,
        created_by: str | None = None,
        *,
        description: str | None = _UNSET,
    ) -> Agent | None:
        """
        Update an agent's bundle location, bump its version, and
        set ``updated_at``. Returns the updated agent, or ``None``
        if no agent with the given ID exists.

        :param agent_id: Unique agent identifier,
            e.g. ``"agent_abc123"``.
        :param bundle_location: New artifact store key for the
            bundle, e.g. ``"ag_abc123/a1b2c3d4e5f6..."``.
        :param created_by: When set, stamps the agent's owner only if
            it is not already recorded (claim-on-write). Used by the
            session-scoped mutation routes to heal pre-migration rows
            whose ``created_by`` is ``None``; template-refresh callers
            leave it ``None`` so template rows stay unowned.
        :param description: Replacement description; omit to preserve, or pass
            ``None`` to clear the stored description.
        :returns: The updated :class:`Agent`, or ``None`` if not
            found.
        """
        ...

    @abstractmethod
    def delete(self, agent_id: str) -> bool:
        """
        Delete an agent. Returns ``True`` if the agent existed,
        ``False`` otherwise. Caller is responsible for cancelling
        in-flight tasks before calling this.

        :param agent_id: Unique agent identifier,
            e.g. ``"agent_abc123"``.
        :returns: ``True`` if the agent was deleted, ``False`` if
            it did not exist.
        """
        ...

    # ── User agents ─────────────────────────────────────────────
    # Agents a user installed or uploaded (kind "user", owned via created_by).
    # Non-abstract with safe defaults, so a store that doesn't implement them
    # keeps working and the server reports user agents as unsupported.

    @property
    def supports_config_edit(self) -> bool:
        """Whether :meth:`update_configuration` supports atomic configuration edits."""
        return False

    def update_configuration(
        self,
        expected: Agent,
        bundle_location: str,
        *,
        description: str | None,
        created_by: str | None = None,
    ) -> Agent | None:
        """Replace configuration only if the observed agent revision still matches.

        Match ID, creation time, kind, owner, version and bundle location in the
        current workspace.
        An unchanged bundle, description and owner checks the revision without
        bumping version or timestamp. Returns ``None`` on conflict or deletion.

        :param expected: Previously read agent, including its observed revision.
        :param bundle_location: New immutable artifact key.
        :param description: Replacement description; ``None`` clears it.
        :param created_by: Claim an unowned user agent on a successful comparison;
            never replace an existing owner or claim a server agent.
        :returns: The current or updated agent, or ``None`` on a failed comparison.
        :raises NotImplementedError: When atomic configuration edits are unsupported.
        """
        raise NotImplementedError("this agent store does not support configuration edits")

    @property
    def supports_user_agents(self) -> bool:
        """Whether :meth:`create_user_agent` and :meth:`list_user_agents` work."""
        return False

    def create_user_agent(
        self,
        agent_id: str,
        name: str,
        bundle_location: str,
        owner: str | None,
        description: str | None = None,
    ) -> Agent:
        """
        Insert a user agent owned by *owner*.

        :param agent_id: Id for the new row, e.g. ``"0f1a2b3c..."``.
        :param name: Agent name, e.g. ``"orion"``.
        :param bundle_location: Artifact key, ``"<agent_id>/<sha256>"``.
        :param owner: Owning user id, or ``None`` on an auth-less server.
        :param description: Optional description.
        :returns: The created :class:`Agent`.
        :raises NotImplementedError: When the store doesn't support user agents.
        """
        raise NotImplementedError("this agent store does not support user agents")

    def create_project_agent(
        self,
        agent_id: str,
        name: str,
        bundle_location: str,
        *,
        owner: str | None,
        project_id: str,
        description: str | None = None,
    ) -> Agent:
        """Insert a user agent owned by *owner* that belongs to project *project_id*.

        :raises NotImplementedError: When the store doesn't support user agents.
        """
        raise NotImplementedError("this agent store does not support user agents")

    def list_project_agents(
        self,
        owner: str | None,
        project_id: str,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedList[Agent]:
        """List *owner*'s agents in project *project_id*, newest first.

        Pages as :meth:`list_user_agents` does; empty when the store doesn't
        support user agents.
        """
        del owner, project_id, limit, after
        return PagedList(data=[], first_id=None, last_id=None, has_more=False)

    def promote_project_agent(
        self, agent_id: str, *, owner: str | None, project_id: str
    ) -> Agent | None:
        """Make *owner*'s agent in *project_id* a personal agent, so any project can use it.

        :returns: The agent, or ``None`` when *owner* has no such agent in the project.
        :raises NotImplementedError: When the store doesn't support user agents.
        """
        raise NotImplementedError("this agent store does not support user agents")

    def set_factory_available(self, available: Callable[[str | None], bool]) -> None:
        """Note when Factory can run for an owner — the live, owner-resolved
        gate Factory's runtime reads, never a "might be enabled" one — so a
        personal listing that can hold project agents keeps them out of it.
        Stores that never hold project agents ignore it."""
        del available

    def detach_project_agents(
        self, project_id: str, *, owner: str | None, max_batches: int = 50
    ) -> bool:
        """Detach the project's agents — make them their owner's personal
        ones, exactly what promotion does — one bounded batch per transaction.
        ``False`` when the batch cap was reached and some may remain, so the
        caller tries again and continues where this stopped. Stores that never
        hold project agents are always done."""
        del project_id, owner, max_batches
        return True

    def detach_project_agents_for_deletion(
        self, session: Session, owner: str | None, project_id: str
    ) -> bool:
        """Detach one bounded batch inside the caller's project-deletion
        transaction, so its progress commits even when the deletion must be
        retried. ``True`` when a full batch was detached and more may remain.
        Stores that never hold project agents detach nothing."""
        del session, owner, project_id
        return False

    def list_user_agents(
        self,
        owner: str | None,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedList[Agent]:
        """
        List *owner*'s own agents, newest first, each by its own id.

        Returns originals; while Factory is available on this server, project
        agents — a role's own, or one the owner forked into a project — stay
        out until promoted, since they exist for their project, not for the
        owner's chats. Legacy fork and switch copies
        (a bundle stored under another id) are skipped. Names may repeat: callers
        address an agent by id. Reads a bounded number of rows per call, so a page may
        hold fewer than ``limit`` agents; ``last_id`` is the last row read and
        continues the listing.

        :param owner: Owning user id, or ``None`` on an auth-less server.
        :param limit: Maximum agents to return, e.g. ``50``.
        :param after: ``last_id`` of the previous page.
        :returns: The page; empty when the store doesn't support user agents.
        """
        del owner, limit, after
        return PagedList(data=[], first_id=None, last_id=None, has_more=False)
