"""Who a Factory project's work runs as."""

from __future__ import annotations

from omnigent.entities import Project
from omnigent.factory.run_scope import RunPrincipal, run_principal
from omnigent.factory.team import FactoryTeam
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes.scheduled_task_permissions import ConnectionOwner

OWNER = "owner@example.test"
TEAM = FactoryTeam("team-a", "principal@example.test", "host-team")
PROJECT = Project(id="a" * 32, name="Example", user_id=OWNER, created_at=1)


def test_a_project_runs_as_its_stored_owner_or_its_verified_teams_principal() -> None:
    """A personal project keeps its stored owner as the credential key, even the ownerless
    local one, and a team project runs as its team's principal on its team's host."""
    ownerless = Project(id="b" * 32, name="Example", user_id=None, created_at=1)
    assert run_principal(PROJECT, None) == RunPrincipal(
        ConnectionOwner("user", OWNER), OWNER, None, None
    )
    assert run_principal(ownerless, None) == RunPrincipal(
        ConnectionOwner("user", RESERVED_USER_LOCAL), None, None, None
    )
    assert run_principal(PROJECT, TEAM) == RunPrincipal(
        ConnectionOwner("team", "team-a"), "principal@example.test", "host-team", TEAM
    )
