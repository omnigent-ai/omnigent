"""Who a Factory project's work runs as.

Nothing here reads a store or the team: callers read the project's team first, with
``project_team``, and pass it in.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.factory.team import FactoryTeam
from omnigent.server.auth import canonical_owner
from omnigent.server.routes.scheduled_task_permissions import ConnectionOwner

if TYPE_CHECKING:
    from omnigent.entities import Project


@dataclass(frozen=True)
class RunPrincipal:
    """Who a project's work runs as.

    :param owner: Who its connections and watchers belong to.
    :param principal_id: The id its credentials are keyed by: the stored user id for a
        personal project, or the team's principal. Credential key only; it grants no
        session access.
    :param host_id: The team's host, or ``None`` for a personal project.
    :param team: The project's verified team, or ``None`` for a personal project.
    """

    owner: ConnectionOwner
    principal_id: str | None
    host_id: str | None
    team: FactoryTeam | None


def run_principal(project: Project, team: FactoryTeam | None) -> RunPrincipal:
    """Who *project*'s work runs as: its verified *team*, or else its owner, or the local
    user on a single-user server, as each rule's ``account_ref.principal_user_id`` records
    it. A personal project keeps its stored user id as the credential key."""
    if team is None:
        owner = ConnectionOwner("user", canonical_owner(project.user_id))
        return RunPrincipal(owner, project.user_id, None, None)
    return RunPrincipal(
        ConnectionOwner("team", team.owner_team), team.principal_id, team.host_id, team
    )
