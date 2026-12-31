"""Whether a Factory project belongs to a verified team, as the deployment says."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime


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
