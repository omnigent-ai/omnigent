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
