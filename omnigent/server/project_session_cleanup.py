"""Archive and detach families when the owner deletes a Factory project."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from omnigent.entities import Conversation, Project
from omnigent.stores.conversation_store import (
    ProjectFenceOptions,
    RunnerBindingOptions,
    RunnerRollbackOptions,
)
from omnigent.stores.project_store import (
    FACTORY_CONFIG_KEY,
    PROJECT_SESSION_CLEANUP_STARTED,
    factory_config_enabled,
)

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime


def project_fence_options(
    factory: FactoryRuntime | None, caller_id: str | None
) -> ProjectFenceOptions:
    """Keep off callers dark; check the destination owner under its store lock."""
    if factory is not None and factory.may_be_enabled() and factory.enabled_for(caller_id):
        return {"fence_project": factory.enabled_for}
    return {}


def runner_binding_project(
    factory: FactoryRuntime | None,
    member: Conversation,
    *,
    refuse_missing: bool = False,
    read_project: Callable[[str], Project | None] | None = None,
) -> str | None:
    """Read only an opted-in launch's project, retaining its placement through admission.

    :param read_project: Reads the project row on the caller's session; ``None`` uses
        the Factory runtime's own read.
    """
    return cleanup_project_id(
        factory, member.project_id, refuse_missing=refuse_missing, read_project=read_project
    )


def cleanup_project_id(
    factory: FactoryRuntime | None,
    project_id: str | None,
    *,
    refuse_missing: bool = False,
    read_project: Callable[[str], Project | None] | None = None,
) -> str | None:
    """*project_id* when its project needs session cleanup's guards, without a read while off."""
    if project_id is None or factory is None or not factory.may_be_enabled():
        return None
    project = (
        read_project(project_id)
        if read_project is not None
        else factory.project(project_id, refresh_gate=False)
    )
    if project is None:
        return project_id if refuse_missing else None
    return project_id if project_requires_session_cleanup(project, factory) else None


def guarded_launch_read(
    factory: FactoryRuntime | None, read: Conversation | None
) -> Conversation | None:
    """*read* when cleanup's guard may decide a later bind from it; reads nothing."""
    if factory is None or not factory.may_be_enabled() or read is None or read.project_id is None:
        return None
    return read


def runner_rollback_options(factory: FactoryRuntime | None) -> RunnerRollbackOptions:
    """Options for a rollback clear: its runner may be live, so no receipt may claim it."""
    if factory is None or not factory.may_be_enabled():
        return {}
    return {"withdraw_receipt": True}


async def runner_binding_options(
    factory: FactoryRuntime | None, member: Conversation, *, project: Project | None = None
) -> RunnerBindingOptions:
    """Options for *member*'s bind; the bind reads the project row and decides from it.

    :param project: The project this request already read. Its owner's flag, checked
        without I/O, may skip the guard; its settings never decide one.
    """
    if factory is None or member.project_id is None:
        return {}
    # With the deployment gate off, no owner flag is read.
    if (
        project is not None
        and project.id == member.project_id
        and factory.may_be_enabled()
        and not factory.enabled_for(project.user_id)
    ):
        return {}
    return {"launch_binding": member}


def factory_project_resolver(
    factory: FactoryRuntime | None, *, include_cleanup: bool = False
) -> Callable[[Project], bool]:
    """Resolve Factory lazily, caching deployment and owner flags for one request."""
    may_be_enabled: bool | None = None
    tables_ready: bool | None = None
    enabled_owners: dict[str | None, bool] = {}

    def uses_factory(project: Project) -> bool:
        nonlocal may_be_enabled, tables_ready
        settings = project.config.get(FACTORY_CONFIG_KEY)
        if factory is None or not isinstance(settings, dict):
            return False
        if not include_cleanup and not factory_config_enabled(project.config):
            return False
        if may_be_enabled is None:
            may_be_enabled = factory.may_be_enabled()
        if not may_be_enabled:
            return False
        if project.user_id not in enabled_owners:
            enabled_owners[project.user_id] = factory.enabled_for(project.user_id)
        if not enabled_owners[project.user_id]:
            return False
        if include_cleanup and not (
            factory_config_enabled(project.config)
            or settings.get(PROJECT_SESSION_CLEANUP_STARTED) is True
        ):
            return False
        if include_cleanup and tables_ready is None:
            tables_ready = factory.tables_ready()
        return not include_cleanup or bool(tables_ready)

    return uses_factory


def project_requires_session_cleanup(project: Project, factory: FactoryRuntime | None) -> bool:
    """Preserve strict deletion after the ticket step disables Factory work."""
    return factory_project_resolver(factory, include_cleanup=True)(project)
