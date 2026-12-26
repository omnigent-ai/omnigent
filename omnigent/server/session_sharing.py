"""Server policy for granting another user or group access to a session.

The session share route applies these checks. Automations that share their runs
reuse them when they save and when they run. The functions take ``app.state`` and
plain values, not a request, so background paths can call them too.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Protocol, runtime_checkable

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
    SharingMode,
    workspace_sharing_blocked,
)
from omnigent.server.sharing_settings import PublicSharingMaxLevel
from omnigent.stores.project_store import ProjectStore, factory_config_enabled

_logger = logging.getLogger(__name__)

# Levels a read-only sharing mode allows. Downstream deployments may patch this to add levels.
# Comment is a reader that can comment, so read-only modes allow it too.
READ_ONLY_MODE_LEVELS: frozenset[int] = frozenset({LEVEL_READ, LEVEL_COMMENT})

# Levels an automation may grant; Edit would turn off its runs' orchestration. The
# permission store enforces it; widening it needs no migration.
SCHEDULED_TASK_GRANT_LEVELS: frozenset[int] = frozenset({LEVEL_READ})

# Levels a saved workflow may grant: people it is shared with view, run and copy it.
# The permission store enforces it; widening it needs no migration.
WORKFLOW_GRANT_LEVELS: frozenset[int] = frozenset({LEVEL_READ})

# Levels a space may grant: Can view, Can edit (records and versions) and Can manage.
# "Can use as template": create one's own space from its published code, without opening it.
# Below Can view, so a grant at any other level (or a group's) gives more.
LEVEL_SPACE_TEMPLATE = 0
SPACE_GRANT_LEVELS: frozenset[int] = frozenset(
    {LEVEL_SPACE_TEMPLATE, LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE}
)
# Levels a read-only sharing mode allows for a space on top of Can view: "Can use as template",
# which gives less than Can view (published code only, never the space's data). Only space
# grants add this; sessions, automations and workflows get READ_ONLY_MODE_LEVELS alone.
SPACE_EXTRA_READ_ONLY_LEVELS: frozenset[int] = frozenset({LEVEL_SPACE_TEMPLATE})
# The levels each share mode takes: a template-mode space only "Can use as template".
SPACE_GRANT_LEVELS_BY_MODE: dict[str, frozenset[int]] = {
    "space": frozenset({LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE}),
    "template": frozenset({LEVEL_SPACE_TEMPLATE}),
}


@runtime_checkable
class FactorySessionPolicy(Protocol):
    """The live, owner-specific Factory gate; policy reads never open sealed settings."""

    def may_be_enabled(self) -> bool: ...

    def enabled_for(self, owner_id: str | None) -> bool: ...


@dataclass
class _ProjectPolicyReads:
    projects: dict[tuple[str, int, str], Project | None] = field(default_factory=dict)
    active: dict[tuple[str, int, str], bool] = field(default_factory=dict)
    roots: dict[tuple[str, int, str], Conversation] = field(default_factory=dict)
    lock: Any = field(default_factory=threading.RLock)


_factory_policy: ContextVar[FactorySessionPolicy | None] = ContextVar(
    "factory_session_policy", default=None
)
_project_policy_reads: ContextVar[_ProjectPolicyReads | None] = ContextVar(
    "project_policy_reads", default=None
)


@contextmanager
def factory_session_policy_scope(factory: FactorySessionPolicy | None) -> Iterator[None]:
    """Supply the live gate without caching its answer across operations."""
    token = _factory_policy.set(factory)
    try:
        yield
    finally:
        _factory_policy.reset(token)


@contextmanager
def project_policy_read_scope(*, fresh: bool = False) -> Iterator[None]:
    """Share project facts within one authorization, list pull, or trigger event."""
    if not fresh and _project_policy_reads.get() is not None:
        yield
        return
    token = _project_policy_reads.set(_ProjectPolicyReads())
    try:
        yield
    finally:
        _project_policy_reads.reset(token)


def factory_session_policy_enabled() -> bool:
    """Whether any project can use Factory now, without a store read."""
    factory = _factory_policy.get()
    return factory is not None and factory.may_be_enabled()


def factory_session_policy_enabled_for(user_id: str | None) -> bool:
    """Whether *user_id*'s own live Factory flag is on, without a store read."""
    factory = _factory_policy.get()
    return factory is not None and factory.may_be_enabled() and factory.enabled_for(user_id)


def project_uses_factory(project: Project) -> bool:
    """Honor the owner's live flag and the project's plain Factory setting."""
    return factory_session_policy_enabled_for(project.user_id) and factory_config_enabled(
        project.config
    )


def session_policy_project(
    storage_location: str, project_id: str, load: Callable[[], Project | None]
) -> Project | None:
    """Reuse a primary-key row loaded by another project-policy consumer."""
    reads = _project_policy_reads.get()
    key = (storage_location, current_workspace_id(), project_id)
    if reads is None:
        return load()
    with reads.lock:
        if key not in reads.projects:
            reads.projects[key] = load()
        return reads.projects[key]


def read_session_policy_project(storage_location: str, project_id: str) -> Project | None:
    """The row an earlier policy check in this operation read, without a store read."""
    reads = _project_policy_reads.get()
    if reads is None:
        return None
    with reads.lock:
        return reads.projects.get((storage_location, current_workspace_id(), project_id))


def remember_session_root(storage_location: str, root: Conversation) -> None:
    """Keep the root a parent walk reached while Factory may be on, in memory only."""
    reads = _project_policy_reads.get()
    if reads is not None and factory_session_policy_enabled():
        with reads.lock:
            reads.roots[(storage_location, current_workspace_id(), root.id)] = root


def read_session_root(storage_location: str, root_id: str) -> Conversation | None:
    """The root an earlier parent walk in this operation reached, without a store read."""
    reads = _project_policy_reads.get()
    if reads is None:
        return None
    with reads.lock:
        return reads.roots.get((storage_location, current_workspace_id(), root_id))


def remember_session_policy_project(
    storage_location: str, project_id: str, project: Project | None
) -> None:
    """Refresh facts when a write supplies a newer project row in this operation."""
    reads = _project_policy_reads.get()
    if reads is not None:
        key = (storage_location, current_workspace_id(), project_id)
        with reads.lock:
            if reads.projects.get(key) != project:
                reads.active.pop(key, None)
            reads.projects[key] = project


def remember_active_session_projects(storage_location: str, projects: Sequence[Project]) -> None:
    """Seed facts from an authoritative, already-active project read."""
    reads = _project_policy_reads.get()
    if reads is not None:
        with reads.lock:
            for project in projects:
                key = (storage_location, current_workspace_id(), project.id)
                reads.projects[key] = project
                reads.active[key] = True


def session_policy_projects(
    projects: ProjectStore, project_ids: Sequence[str]
) -> dict[str, Project]:
    """Read bounded project candidates once in the current operation, including misses."""
    from itertools import batched

    from omnigent.stores.project_store.access import MAX_LEVELS_BATCH

    reads = _project_policy_reads.get()
    from contextlib import nullcontext

    with reads.lock if reads is not None else nullcontext():
        wanted = dict.fromkeys(project_ids)
        known: dict[str, Project] = {}
        if reads is not None:
            for project_id in list(wanted):
                key = (projects.storage_location, current_workspace_id(), project_id)
                if key in reads.projects:
                    project = reads.projects[key]
                    if project is not None:
                        known[project_id] = project
                    wanted.pop(project_id)
        for chunk in batched(wanted, MAX_LEVELS_BATCH):
            found = projects.get_for_access(chunk)
            known.update(found)
            if reads is not None:
                for project_id in chunk:
                    reads.projects[
                        (projects.storage_location, current_workspace_id(), project_id)
                    ] = found.get(project_id)
        return known


def project_activity(
    storage_location: str, project: Project, active: Callable[[Project], bool]
) -> bool:
    """Reuse the runtime's activity witness within this operation."""
    reads = _project_policy_reads.get()
    key = (storage_location, current_workspace_id(), project.id)
    if reads is None:
        return active(project)
    with reads.lock:
        if key not in reads.active:
            reads.active[key] = active(project)
        return reads.active[key]


def factory_projects(storage_location: str, project_ids: list[str]) -> dict[str, Project]:
    """Project facts governed by live Factory policy, read once per operation."""
    if not project_ids or not factory_session_policy_enabled():
        return {}
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    return {
        project.id: project
        for project in session_policy_projects(
            SqlAlchemyProjectStore(storage_location), project_ids
        ).values()
        if project_uses_factory(project)
    }


def factory_project_ids(storage_location: str, project_ids: list[str]) -> set[str]:
    """Projects governed by the live Factory policy, with one read per operation."""
    return set(factory_projects(storage_location, project_ids))


def require_session_share_allowed(storage_location: str, project_id: str | None) -> None:
    """Refuse session grants in a Factory project; its project's Share manages access."""
    if project_id and factory_project_ids(storage_location, [project_id]):
        raise OmnigentError(
            "This session gets access from its Factory project. Use the project's Share instead.",
            code=ErrorCode.FORBIDDEN,
        )


def drop_factory_session_grants(
    storage_location: str, project_id: str | None, grants: dict[str, int]
) -> dict[str, int]:
    """Keep only owner grants for a session copied out of a live Factory project.

    The project's ACL gives everyone else their access. Reads nothing unless a
    non-owner grant is copied, and reuses a project row this operation already read.
    """
    if not project_id or all(level == LEVEL_OWNER for level in grants.values()):
        return grants
    if project_id not in factory_project_ids(storage_location, [project_id]):
        return grants
    return {grantee: level for grantee, level in grants.items() if level == LEVEL_OWNER}


def is_reserved_grantee(user_id: str) -> bool:
    """Whether *user_id* names the local user or the public, ignoring case and outer space.

    A database collation can match more variants, such as accented ones on MySQL.
    """
    return user_id.strip().casefold() in (RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC)


def _sharing_mode(state: Any) -> SharingMode:
    """Return the live sharing mode from ``app.state``; ``ON`` when hand-built without it."""
    return getattr(state, "sharing_mode", lambda: SharingMode.ON)()


def require_sharing_mode_allows_grant(
    state: Any,
    *,
    level: int,
    load_workspace: Callable[[], str | None],
    allow_unknown_workspace: bool = True,
    also_read_only: frozenset[int] = frozenset(),
) -> None:
    """Raise unless the sharing mode allows a new grant at *level*.

    Only new grants are gated; revoking, listing and owner grants never call this.
    The mode is read once. Checks run in this order: ``OFF`` refuses everything;
    ``RESTRICTED_READ_ONLY`` refuses a home or root workspace, even for read, and an
    unknown one unless *allow_unknown_workspace*; read-only modes refuse any level
    outside :data:`READ_ONLY_MODE_LEVELS` and *also_read_only*.

    :param state: ``app.state``, which carries the live policy callables.
    :param level: The level to grant, e.g. ``LEVEL_READ``.
    :param load_workspace: Returns the session's working directory, or ``None`` when
        unknown. Called only under ``RESTRICTED_READ_ONLY``, so a store read happens
        only when the policy needs it.
    :param allow_unknown_workspace: Whether ``RESTRICTED_READ_ONLY`` allows a grant
        without a known workspace. The session share route allows it; automation
        runs fail closed instead.
    :param also_read_only: Levels the caller's resource adds to what read-only modes allow
        (a space: :data:`SPACE_EXTRA_READ_ONLY_LEVELS`). Read at call time with
        :data:`READ_ONLY_MODE_LEVELS`, so a deployment that patches that constant still applies.
    :raises OmnigentError: ``FORBIDDEN`` naming the refused policy.
    """
    mode = _sharing_mode(state)
    if mode == SharingMode.OFF:
        raise OmnigentError(
            "Sharing has been disabled for this Omnigent server.",
            code=ErrorCode.FORBIDDEN,
        )
    if mode == SharingMode.RESTRICTED_READ_ONLY:
        workspace = load_workspace()
        # A home or root directory is too broad to expose, even read-only.
        if workspace_sharing_blocked(workspace):
            raise OmnigentError(
                "This session's working directory (a home or root directory) "
                "cannot be shared on this Omnigent server.",
                code=ErrorCode.FORBIDDEN,
            )
        if not workspace and not allow_unknown_workspace:
            raise OmnigentError(
                "This session has no known working directory, so it cannot be shared "
                "on this Omnigent server.",
                code=ErrorCode.FORBIDDEN,
            )
    read_only = mode in (SharingMode.READ_ONLY, SharingMode.RESTRICTED_READ_ONLY)
    if read_only and level not in READ_ONLY_MODE_LEVELS | also_read_only:
        raise OmnigentError(
            "Sharing is limited to read-only access on this Omnigent server.",
            code=ErrorCode.FORBIDDEN,
        )


def require_public_grant_allowed(state: Any, *, level: int) -> None:
    """Raise unless a ``__public__`` grant at *level* is allowed.

    Checks the public-access kill switch first, then the public ceiling. The kill
    switch is independent of the sharing mode, so user-to-user sharing still works
    when it is off. Call :func:`require_sharing_mode_allows_grant` first.

    :param state: ``app.state``, which carries ``public_sharing`` and
        ``public_sharing_max_level``; a hand-built state defaults to enabled, read.
    :param level: The level to grant, e.g. ``LEVEL_READ``.
    :raises OmnigentError: ``FORBIDDEN`` when the kill switch is off, or
        ``INVALID_INPUT`` when *level* is above the ceiling.
    """
    if not getattr(state, "public_sharing", lambda: True)():
        raise OmnigentError(
            "Public access has been disabled for this Omnigent server.",
            code=ErrorCode.FORBIDDEN,
        )
    ceiling = getattr(state, "public_sharing_max_level", lambda: PublicSharingMaxLevel.READ)()
    # A raw compare on purpose: Comment (5) exceeds both ceilings, so public Comment stays
    # rejected; a rank compare would let it through the Edit ceiling.
    if level > ceiling.level:
        raise OmnigentError(
            f"Public access is limited to {ceiling.value} (level {ceiling.level})",
            code=ErrorCode.INVALID_INPUT,
        )


def _is_public_grantee(user_id: str) -> bool:
    """Whether *user_id* names the public grantee, ignoring case and outer space."""
    return user_id.strip().casefold() == RESERVED_USER_PUBLIC


def require_comment_sharing_allows_grant(state: Any, *, level: int) -> None:
    """Raise if *level* is the comment level and comment sharing is off.

    Reads ``state.comment_sharing`` on each call; a state without it refuses.

    :param state: ``app.state``, which carries the live ``comment_sharing`` callable.
    :param level: The level to grant, e.g. ``LEVEL_COMMENT``.
    :raises OmnigentError: ``FORBIDDEN`` when a comment grant is not enabled.
    """
    if level == LEVEL_COMMENT and not getattr(state, "comment_sharing", lambda: False)():
        raise OmnigentError(
            "Comment access is not enabled on this Omnigent server.",
            code=ErrorCode.FORBIDDEN,
        )


# Most grants a continuation fork copies; more is refused rather than copied in part.
CONTINUATION_MAX_GRANTS = 100


def drop_disallowed_continuation_grants(
    state: Any,
    grants: dict[str, int],
    *,
    load_workspace: Callable[[], str | None],
    allow_unknown_workspace: bool = True,
) -> dict[str, int]:
    """Return the *grants* a continuation may keep under the current sharing policy.

    Each non-owner grant passes the checks a new share does: the sharing mode, the
    comment-sharing switch for a comment grant and, for ``__public__`` (including
    case/whitespace variants), the public switch and ceiling. A grant a check
    refuses is dropped rather than failing the continuation. The owner's grant is
    kept so the continuation stays owned. Policy callables and *load_workspace* are
    read at most once per continuation.

    :param state: ``app.state``, which carries the live policy callables.
    :param grants: The source session's grants, as grantee to level.
    :param load_workspace: Returns the session's working directory, or ``None`` when unknown.
    :param allow_unknown_workspace: Whether ``RESTRICTED_READ_ONLY`` keeps a grant when the
        working directory is unknown. ``False`` drops it, failing closed.
    :returns: The grants to copy, in their original order.
    """
    if not any(level != LEVEL_OWNER for level in grants.values()):
        return dict(grants)

    mode = _sharing_mode(state)
    workspace = load_workspace() if mode == SharingMode.RESTRICTED_READ_ONLY else None
    has_public = any(
        _is_public_grantee(grantee) and level != LEVEL_OWNER for grantee, level in grants.items()
    )
    need_public = has_public and mode != SharingMode.OFF
    public_enabled = getattr(state, "public_sharing", lambda: True)() if need_public else True
    public_ceiling = (
        getattr(state, "public_sharing_max_level", lambda: PublicSharingMaxLevel.READ)()
        if need_public and public_enabled
        else PublicSharingMaxLevel.READ
    )
    has_comment = any(level == LEVEL_COMMENT for level in grants.values())
    comment_enabled = getattr(state, "comment_sharing", lambda: False)() if has_comment else False
    snapshot = SimpleNamespace(
        sharing_mode=lambda: mode,
        public_sharing=lambda: public_enabled,
        public_sharing_max_level=lambda: public_ceiling,
        comment_sharing=lambda: comment_enabled,
    )

    kept: dict[str, int] = {}
    for grantee, level in grants.items():
        if level != LEVEL_OWNER:
            try:
                _require_continuation_grant_allowed(
                    snapshot,
                    grantee=grantee,
                    level=level,
                    load_workspace=lambda: workspace,
                    allow_unknown_workspace=allow_unknown_workspace,
                )
            except OmnigentError as exc:
                _logger.info(
                    "Dropped a level-%s grant copying onto a continuation: %s",
                    level,
                    exc.message,
                )
                continue
        kept[grantee] = level
    return kept


def _require_continuation_grant_allowed(
    state: Any,
    *,
    grantee: str,
    level: int,
    load_workspace: Callable[[], str | None],
    allow_unknown_workspace: bool = True,
) -> None:
    """Raise unless a new grant of *level* to *grantee* passes the session share route's checks."""
    require_sharing_mode_allows_grant(
        state,
        level=level,
        load_workspace=load_workspace,
        allow_unknown_workspace=allow_unknown_workspace,
    )
    require_comment_sharing_allows_grant(state, level=level)
    if _is_public_grantee(grantee):
        require_public_grant_allowed(state, level=level)
