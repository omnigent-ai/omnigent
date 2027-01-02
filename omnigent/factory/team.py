"""Whether a Factory project belongs to a verified team, as the deployment says."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime

_logger = logging.getLogger(__name__)


#: Why this server runs no team work: a team task's run, or a prompt to its session.
TEAM_EXECUTION_UNAVAILABLE = "Team execution is not available yet."


@dataclass(frozen=True)
class FactoryTeam:
    """A verified team Factory: the owning team, its service principal and its host."""

    owner_team: str
    principal_id: str
    host_id: str


def factory_team(runtime: FactoryRuntime, project: Project) -> FactoryTeam | None:
    """The project's verified team, or None for a personal project or where no hook is set.

    The hook may block on bounded reads, so call this from a worker thread, never on the
    event loop. A hook that raises propagates: ``None`` means personal, so a failure must
    never read as one and send a team project's replies as its owner.
    """
    hook = runtime.factory_team
    return hook(project) if hook is not None else None


def _team_unreadable() -> OmnigentError:
    return OmnigentError(
        "This project's team can't be read now; try again", code=ErrorCode.STORAGE_UNAVAILABLE
    )


def require_factory_team(runtime: FactoryRuntime, project: Project) -> FactoryTeam | None:
    """:func:`factory_team` for a request, where a hook that fails is a retryable 503."""
    try:
        return factory_team(runtime, project)
    except Exception as error:
        _logger.warning("Couldn't read project %s's Factory team", project.id, exc_info=True)
        raise _team_unreadable() from error


def project_team(runtime: FactoryRuntime, project: Project) -> FactoryTeam | None:
    """*project*'s verified team, or None for a personal project, which calls no hook.

    The project's row says whether to read the team, and the hook's team must be the row's,
    or this refuses as :func:`require_factory_team` does; a team project never reads as
    personal, nor does a read that left the row's team out. Blocking.
    """
    if not project.team_read:
        _logger.warning("Project %s was read without its team", project.id)
        raise _team_unreadable()
    if project.owner_team is None:
        return None
    team = require_factory_team(runtime, project)
    if team is None or team.owner_team != project.owner_team:
        _logger.warning("Project %s's verified team isn't its row's", project.id)
        raise _team_unreadable()
    return team


def is_team_host(team: FactoryTeam, host_id: str, host_user_id: str | None) -> bool:
    """Whether the host *host_id*, registered to *host_user_id*, is *team*'s verified host.

    The id may be spelled in any form the host registry accepts. The host must also be
    registered to the team's principal, so the principal's other hosts never match.
    """
    from omnigent.server.host_registry import _canonical_host_id

    return (
        _canonical_host_id(host_id) == _canonical_host_id(team.host_id)
        and host_user_id == team.principal_id
    )


def _is_family_root(conv: Conversation) -> bool:
    return conv.root_conversation_id in (None, conv.id)


def may_be_a_watchers(conv: Conversation) -> bool:
    """Whether *conv*'s family may be a watcher's, as its own row shows: it's a sub-agent, or
    it carries a watcher's origin label. Reads nothing."""
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    return not _is_family_root(conv) or bool(conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY))


def family_root(
    state: Any, conv: Conversation, known: Mapping[str, Conversation | None] | None = None
) -> Conversation | None:
    """The root of *conv*'s session family, or None if it's gone, from *known* rows this request
    read with all their labels, or else read with only its origin and lineage labels. Blocking."""
    from omnigent.server.agent_session_scope import SESSION_SCOPE_LABEL_KEYS
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    if _is_family_root(conv):
        return conv
    if known is not None and conv.root_conversation_id in known:
        return known[conv.root_conversation_id]
    return state.factory.conversation_store.get_conversation(
        conv.root_conversation_id,
        label_keys=(SCHEDULED_TASK_ORIGIN_LABEL_KEY, *SESSION_SCOPE_LABEL_KEYS),
    )


def watcher_records_a_team(
    state: Any,
    conv: Conversation,
    known: Mapping[str, Conversation | None] | None = None,
    *,
    missing_task: bool = True,
) -> bool:
    """Whether the automation that started *conv*'s family records a team, however it's filed,
    or its root is gone. A gone task answers *missing_task*; *known* is as above. Blocking."""
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    root = family_root(state, conv, known)
    if root is None:
        return True
    task_id = root.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
    if not task_id:
        return False
    tasks = getattr(state, "scheduled_task_store", None)
    task = tasks.get(task_id) if tasks is not None else None
    return missing_task if task is None else task.owner_team is not None
