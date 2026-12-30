"""Placing a Slack manager on a project's verified team host, beside the owner's own."""

import uuid
from types import SimpleNamespace

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.slack_manager_sessions import check_private_manager_host
from omnigent.factory.team import FactoryTeam
from omnigent.server.scheduled.fire import FireDeps
from omnigent.stores.host_store import HostStore
from tests.server.scheduled.test_fire import FakeHostRegistry

OWNER = "owner@example.test"
PRINCIPAL = "team-principal@example.test"
TEAM_HOST = uuid.uuid4().hex
# The deployment may spell the host id in any form the host registry accepts.
TEAM = FactoryTeam("team-a", PRINCIPAL, str(uuid.UUID(TEAM_HOST)))


def _deps(
    db_uri: str, host_id: str, host_user: str, team: FactoryTeam | None, *, from_lead: bool
) -> FireDeps:
    """One registered, online host, with the Lead on it or only pinned to it."""
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id=host_id, name="box", user_id=host_user)
    project = SimpleNamespace(id=uuid.uuid4().hex, user_id=OWNER)
    factory = SimpleNamespace(
        project=lambda _project_id, refresh_gate: project,
        live_router_session=lambda _project: (
            SimpleNamespace(host_id=host_id) if from_lead else None
        ),
        factory_team=None if team is None else (lambda _project: team),
    )
    return FireDeps(
        scheduled_task_store=None,
        agent_store=None,
        conversation_store=None,
        permission_store=None,
        host_store=hosts,
        host_registry=FakeHostRegistry({host_id}),
        app_state=SimpleNamespace(factory=factory),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("from_lead", [True, False], ids=["lead", "kept_pin"])
async def test_the_team_host_places_the_manager(db_uri: str, from_lead: bool) -> None:
    deps = _deps(db_uri, TEAM_HOST, PRINCIPAL, TEAM, from_lead=from_lead)
    pin = None if from_lead else TEAM_HOST
    placement = await check_private_manager_host(deps, OWNER, pin, project_id=uuid.uuid4().hex)
    assert placement is not None and placement.host_id == TEAM_HOST


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_id", "host_user", "team"),
    [
        (uuid.uuid4().hex, "erin@example.test", TEAM),
        (uuid.uuid4().hex, "other-principal@example.test", TEAM),
        (TEAM_HOST, PRINCIPAL, None),
        (TEAM_HOST, "erin@example.test", TEAM),
        (uuid.uuid4().hex, PRINCIPAL, TEAM),
    ],
    ids=[
        "non_team_host",
        "another_teams_host",
        "personal_project",
        "team_id_wrong_user",
        "team_user_wrong_id",
    ],
)
async def test_other_hosts_do_not_place_the_manager(
    db_uri: str, host_id: str, host_user: str, team: FactoryTeam | None
) -> None:
    deps = _deps(db_uri, host_id, host_user, team, from_lead=True)
    with pytest.raises(OmnigentError, match="The Lead runs on a host you don't own") as refused:
        await check_private_manager_host(deps, OWNER, project_id=uuid.uuid4().hex)
    assert refused.value.code == ErrorCode.CONFLICT
