"""The deployment's Factory team hook, answered and counted by a test."""

from __future__ import annotations

from typing import Any

from omnigent.factory.team import FactoryTeam


def team_hook(
    factory: Any,
    team: FactoryTeam | None,
    project_id: str | None = None,
    *,
    error: Exception | None = None,
) -> list[str]:
    """Set the deployment's team hook to answer *team* for every project, or only for
    *project_id*, or to raise *error*; returns the ids of the projects it's asked about."""
    calls: list[str] = []

    def hook(project: Any) -> FactoryTeam | None:
        calls.append(project.id)
        if error is not None:
            raise error
        return team if project_id in (None, project.id) else None

    factory.factory_team = hook
    return calls
