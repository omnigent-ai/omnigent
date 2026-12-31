"""Placing a Slack manager: a team project's only on its verified team host, any other's on
its owner's own host, and never on a principal's host at fire."""

import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import SqlHost
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.slack_manager_sessions import check_private_manager_host
from omnigent.factory.team import FactoryTeam
from omnigent.server.scheduled.fire import (
    FireDeps,
    _CannotLaunchScheduledFire,
    _make_connected_host_preflight,
    _resolve_effective_task,
)
from omnigent.stores.host_store import HostStore
from tests.server.scheduled.test_fire import FakeHostRegistry, _task

OWNER = "owner@example.test"
PRINCIPAL = "team-principal@example.test"
TEAM_HOST = uuid.uuid4().hex
# The deployment may spell the host id in any form the host registry accepts.
TEAM = FactoryTeam("team-a", PRINCIPAL, str(uuid.UUID(TEAM_HOST)))
NOT_THE_TEAMS = "The Lead runs on a host other than the team's"
NOT_YOURS = "The Lead runs on a host you don't own"


def _deps(
    db_uri: str,
    host_id: str,
    host_user: str,
    *,
    from_lead: bool,
    generation: str | None = None,
    sandbox: bool = False,
) -> FireDeps:
    """One registered, online host, with the Lead on it or only pinned to it, in a project
    *OWNER* owns. *generation* is the account registration the host connected under."""
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id=host_id, name="box", user_id=host_user)
    registered = {
        "account_generation": generation,
        "sandbox_provider": "example" if sandbox else None,
    }
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlHost).where(SqlHost.host_id == host_id).values(**registered)
        )
    project = SimpleNamespace(id=uuid.uuid4().hex, user_id=OWNER)
    factory = SimpleNamespace(
        project=lambda _project_id, refresh_gate: project,
        live_router_session=lambda _project: (
            SimpleNamespace(host_id=host_id) if from_lead else None
        ),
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
async def test_the_team_host_places_the_owners_manager(db_uri: str, from_lead: bool) -> None:
    deps = _deps(db_uri, TEAM_HOST, PRINCIPAL, from_lead=from_lead)
    pin = None if from_lead else TEAM_HOST
    placement = await check_private_manager_host(
        deps, OWNER, pin, project_id=uuid.uuid4().hex, team=TEAM
    )
    assert placement is not None and placement.host_id == TEAM_HOST


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_id", "host_user", "team", "message"),
    [
        (TEAM_HOST, PRINCIPAL, None, NOT_YOURS),
        (TEAM_HOST, "erin@example.test", TEAM, NOT_THE_TEAMS),
        (uuid.uuid4().hex, PRINCIPAL, TEAM, NOT_THE_TEAMS),
        (uuid.uuid4().hex, OWNER, TEAM, NOT_THE_TEAMS),
    ],
    ids=[
        "personal_project",
        "team_id_wrong_user",
        "principals_other_host",
        "team_project_on_the_owners_host",
    ],
)
async def test_other_hosts_do_not_place_the_manager(
    db_uri: str, host_id: str, host_user: str, team: FactoryTeam | None, message: str
) -> None:
    deps = _deps(db_uri, host_id, host_user, from_lead=True)
    with pytest.raises(OmnigentError, match=message) as refused:
        await check_private_manager_host(deps, OWNER, project_id=uuid.uuid4().hex, team=team)
    assert refused.value.code == ErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_a_team_projects_manager_never_runs_in_the_owners_sandbox(db_uri: str) -> None:
    """A sandbox runs as the owner, so only a personal project's Lead there places one."""
    deps = _deps(db_uri, TEAM_HOST, OWNER, from_lead=True, sandbox=True)
    placement = await check_private_manager_host(
        deps, OWNER, project_id=uuid.uuid4().hex, team=None
    )
    assert placement is not None and placement.execution_target == "managed_sandbox"
    with pytest.raises(OmnigentError, match=NOT_THE_TEAMS):
        await check_private_manager_host(deps, OWNER, project_id=uuid.uuid4().hex, team=TEAM)


@pytest.mark.asyncio
async def test_a_team_projects_manager_is_placed_only_for_its_owner(db_uri: str) -> None:
    """The principal never owns a team project's manager; it only provides the host."""
    deps = _deps(db_uri, TEAM_HOST, PRINCIPAL, from_lead=True)
    with pytest.raises(OmnigentError, match="This server can't place the manager"):
        await check_private_manager_host(deps, PRINCIPAL, project_id=uuid.uuid4().hex, team=TEAM)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_user", "team", "host_generation", "placed"),
    [
        (PRINCIPAL, TEAM, None, True),
        (OWNER, None, "owner-generation", True),
        (OWNER, None, "earlier-generation", False),
        # A team host that carries any account registration is refused.
        (PRINCIPAL, TEAM, "principal-generation", False),
    ],
    ids=[
        "team_host",
        "personal_owners_host",
        "personal_earlier_registration",
        "team_principal_registered_as_an_account",
    ],
)
async def test_placement_checks_the_hosts_own_registration_in_a_bound_request(
    db_uri: str,
    host_user: str,
    team: FactoryTeam | None,
    host_generation: str | None,
    placed: bool,
) -> None:
    """In a request bound to the owner's registration, the owner's own host must carry that
    registration, and a team host must carry no account registration at all."""
    deps = _deps(db_uri, TEAM_HOST, host_user, from_lead=True, generation=host_generation)
    with account_authority_scope(OWNER, "owner-generation"):
        if placed:
            placement = await check_private_manager_host(
                deps, OWNER, project_id=uuid.uuid4().hex, team=team
            )
            assert placement is not None and placement.host_id == TEAM_HOST
        else:
            with pytest.raises(OmnigentError, match="different account registration"):
                await check_private_manager_host(
                    deps, OWNER, project_id=uuid.uuid4().hex, team=team
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_user", "allowed"),
    [(PRINCIPAL, False), (OWNER, True)],
    ids=["principals_host", "owners_host"],
)
@pytest.mark.parametrize("team_host", [True, False], ids=["team_host", "second_host"])
async def test_a_fire_authorizes_a_watchers_pin_as_its_owner_only(
    db_uri: str, host_user: str, allowed: bool, team_host: bool
) -> None:
    """A fire reads no team: it accepts only the owner's own pinned host, so no principal host,
    the team's included, runs a watcher, and a pinned watcher never moves to another host."""
    host_id = TEAM_HOST if team_host else uuid.uuid4().hex
    deps = _deps(db_uri, host_id, host_user, from_lead=False)
    task = _task(user_id=OWNER, host_id=host_id, workspace="/repo")
    preflight = _make_connected_host_preflight(deps)
    if allowed:
        await preflight(task)
        return
    for check in (
        lambda: preflight(task),
        lambda: _resolve_effective_task(deps, replace(task, workspace=None)),
    ):
        with pytest.raises(_CannotLaunchScheduledFire) as refused:
            await check()
        assert refused.value.error_code == "host_not_owned"
