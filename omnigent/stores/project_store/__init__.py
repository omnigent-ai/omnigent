"""Project store — persists first-class, owner-private projects.

A project is a user-defined container that groups sessions and exists
independently of its members (see ``designs/PROJECTS_PRD.md``). This store owns
the ``projects`` table. Session→project membership lives on the conversation's
metadata row (``project_id``) and is managed by the conversation store, not
here.

Projects have no ACL of their own (PRD §9): every method is scoped by
``user_id`` so a caller only ever sees and mutates their own projects.
"""

from __future__ import annotations

import builtins
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal, TypedDict, TypeVar

if TYPE_CHECKING:
    from omnigent.mcp_disabled_servers import ServerKey
    from omnigent.stores.project_store.access import ProjectAccessProvider

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError

#: ``projects.config`` key reserved for the Factory module's per-project settings.
#: Generic config writes ignore a client-supplied value and keep the stored one.
FACTORY_CONFIG_KEY = "factory"
PROJECT_FILES_DELETING = "files_deleting"
PROJECT_SESSION_CLEANUP_STARTED = "session_cleanup_started"
# Kept outside the seal so membership changes need no encryption key.
APPROVAL_MEMBERSHIP = "factory_approval_membership"


class ProjectAdmissionError(OmnigentError):
    """A destination disappeared or stopped accepting new members."""


def require_project_admission(config: Mapping[str, Any]) -> None:
    """Reject a destination whose file deletion has started."""
    settings = config.get(FACTORY_CONFIG_KEY)
    if isinstance(settings, dict) and settings.get(PROJECT_FILES_DELETING):
        raise ProjectAdmissionError(
            "Project deletion is in progress; choose another project.",
            code=ErrorCode.CONFLICT,
        )


def factory_config_enabled(config: Mapping[str, Any]) -> bool:
    """Whether a project's *config* turns Factory on, read from its plain flag."""
    settings = config.get(FACTORY_CONFIG_KEY)
    return isinstance(settings, dict) and settings.get("enabled") is True


class ProjectOrderPreference(TypedDict):
    sort_mode: Literal["alphabetical", "manual"]
    ordered_project_ids: list[str] | None


class ProjectStore(ABC):
    """
    Abstract base for project persistence.

    Manages the lifecycle of projects (CRUD). All reads and writes are scoped
    by ``user_id`` because projects are owner-private.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the project store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///chat.db"`` for SQLAlchemy.
        """
        self.storage_location = storage_location

    def factory_tables_ready(self) -> bool:
        """Stores without a Factory-table gate keep their existing deletion behavior."""
        return True

    def sql_grants_ready(self) -> bool:
        """Whether deletion may clean up historical SQL grants and member markers."""
        return self.factory_tables_ready()

    def ticket_numbers_ready(self) -> bool:
        """Whether stable ticket-number storage may be read or cleaned up."""
        return self.factory_tables_ready()

    @contextmanager
    def project_deletion_scope(self) -> Iterator[None]:
        """Allow stores with a readiness gate to snapshot it for a project deletion."""
        yield

    def set_access_provider(self, provider: ProjectAccessProvider) -> None:
        """Bind the server's provider for stores that clean up grants during deletion."""
        del provider

    @abstractmethod
    def create(
        self,
        project_id: str,
        name: str,
        user_id: str | None,
        config: dict[str, Any] | None = None,
    ) -> Project:
        """
        Insert a new, empty project.

        :param project_id: Pre-generated unique project id (a UUID string).
        :param name: Human-readable project name. Trimmed, non-empty, unique
            among the owner's projects.
        :param user_id: Owning user, or ``None`` in single-user mode.
        :param config: Optional default session settings (opaque JSON object);
            ``None`` or empty stores no defaults.
        :returns: The newly created :class:`Project`.
        :raises OmnigentError: ``ALREADY_EXISTS`` if the owner already has a
            project with this name.
        """
        ...

    @abstractmethod
    def get(self, project_id: str, *, user_id: str | None) -> Project | None:
        """
        Return an owned project by id, or ``None`` if not found.

        :param project_id: Opaque project identifier.
        :param user_id: The requesting owner; a project owned by someone
            else is treated as not found.
        :returns: The :class:`Project` if found and owned, else ``None``.
        """
        ...

    @abstractmethod
    def list(self, *, user_id: str | None) -> list[Project]:
        """
        List the owner's projects ordered by ``created_at ASC, id ASC``.

        :param user_id: The owner whose projects to return.
        :returns: List of :class:`Project` instances.
        """
        ...

    def get_many(
        self, project_ids: Sequence[str], *, user_id: str | None
    ) -> builtins.list[Project]:
        """
        Return the owner's projects among ``project_ids`` in ``list`` order.

        Ids that are unknown or owned by someone else are skipped. This default
        filters ``list``; the SQL store reads only the given ids.

        :param project_ids: Candidate project ids, e.g. a caller's session projects.
        :param user_id: The owner whose projects to return.
        :returns: The matching owned projects.
        """
        wanted = set(project_ids)
        return [project for project in self.list(user_id=user_id) if project.id in wanted]

    @abstractmethod
    def list_page(
        self, *, user_id: str | None, limit: int, after_id: str | None = None
    ) -> tuple[builtins.list[Project], bool]:
        """
        Return one page of the owner's projects in ``list`` order.

        :param user_id: The owner whose projects to return.
        :param limit: Maximum projects to return, at least 1.
        :param after_id: Continue after this project, the previous page's last id.
        :returns: ``(projects, has_more)``.
        :raises ValueError: If ``after_id`` is not one of the owner's projects.
        """
        ...

    @abstractmethod
    def update(
        self,
        project_id: str,
        *,
        user_id: str | None,
        name: str | None = None,
        config: dict[str, Any] | None = None,
        expected_runtime_config: dict[str, Any] | None = None,
    ) -> Project | None:
        """
        Update mutable fields of an owned project.

        ``None`` leaves a field unchanged. Returns ``None`` if the project does
        not exist or is not owned by ``user_id``.

        :param project_id: Opaque project identifier.
        :param user_id: The requesting owner.
        :param name: New name, or ``None`` to leave unchanged. Trimmed,
            non-empty, unique among the owner's projects.
        :param config: New config object to replace the stored one, or ``None``
            to leave it unchanged. An empty dict clears the stored defaults.
        :param expected_runtime_config: If set, reject the write when the locked
            row's Factory enabled state or runtime target no longer matches it.
        :returns: The updated :class:`Project`, or ``None`` if not found.
        :raises OmnigentError: ``ALREADY_EXISTS`` if the new name collides with
            another of the owner's projects.
        """
        ...

    @abstractmethod
    def delete(
        self, project_id: str, *, user_id: str | None, actor_user_id: str | None = None
    ) -> bool:
        """
        Delete an owned project. Idempotent.

        Deleting a project does not delete its member sessions; unfiling them
        (clearing ``project_id``) is the caller's responsibility.

        :param project_id: Opaque project identifier.
        :param user_id: The requesting owner.
        :param actor_user_id: A deleting Manager whose grant must survive cleanup retries.
        :returns: ``True`` if removed; ``False`` if not found / not owned.
        """
        ...

    @abstractmethod
    def get_order(self, *, user_id: str | None) -> builtins.list[str] | None:
        """Read saved IDs; None means alphabetical order."""
        raise NotImplementedError

    @abstractmethod
    def get_order_preference(self, *, user_id: str | None) -> ProjectOrderPreference:
        """Read the sorting mode and remembered manual order."""
        raise NotImplementedError

    @abstractmethod
    def save_order(
        self, ids: builtins.list[str] | None, *, user_id: str | None
    ) -> ProjectOrderPreference:
        """Save owned IDs; unranked projects append. Null retains IDs in alphabetical mode."""
        raise NotImplementedError

    def get_mcp_disabled(
        self, project_id: str, *, user_id: str | None
    ) -> builtins.list[ServerKey] | None:
        """The MCP servers an owned project disables, or ``None`` if not found or not owned.

        This default stores none, so every project reads as not found.
        """
        del project_id, user_id
        return None

    def set_mcp_disabled(
        self, project_id: str, *, user_id: str | None, key: ServerKey, disabled: bool
    ) -> builtins.list[ServerKey] | None:
        """Add or remove one disable on an owned project, keeping the others.

        :returns: The project's disables after the write, or ``None`` if not found
            or not owned.
        :raises DisabledServerWriteError: If *key* is not a valid server key.
        :raises ProjectMcpDisabledLimitError: If the write exceeds the project cap.
        """
        raise NotImplementedError

    def resolve_mcp_disabled(
        self, project_id: str, *, project: Project | None = None
    ) -> builtins.list[ServerKey] | None:
        """A launch's disables from its project, read under the project owner.

        Never return this to a caller other than the project owner or the
        session's runner.

        :param project: The already-loaded project, to skip reading it again.
        :returns: The disables, or ``None`` when the project does not exist.
        """
        del project_id, project
        return None

    def get_for_access(self, project_ids: Sequence[str]) -> dict[str, Project]:
        """Projects by id, whoever owns them, for deciding a caller's access.

        Never return one to a caller before checking their access to it. This
        default finds none, so a store without it shares no project.
        """
        del project_ids
        return {}


_T = TypeVar("_T")


def apply_project_order(
    projects: list[_T],
    order: list[str] | None,
    *,
    project_id: Callable[[_T], str | None],
    project_name: Callable[[_T], str],
) -> list[_T]:
    """Order projects, retaining input order for unranked entries in custom mode."""
    if order is None:
        return sorted(projects, key=project_name)
    by_id = {
        project_id(project): project for project in projects if project_id(project) is not None
    }
    ranked = dict.fromkeys(order)
    return [by_id[id] for id in ranked if id in by_id] + [
        project for project in projects if project_id(project) not in ranked
    ]
