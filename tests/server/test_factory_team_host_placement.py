"""Placing a Slack manager: a team project's only on its verified team host, any other's on
its owner's own host. A team project's watcher prepares there, but this server never fires
it."""

import asyncio
import json
import uuid
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.account_authority import AccountAuthority, account_authority_scope
from omnigent.db.db_models import SqlHost
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory.beta.slack_manager import manager_configuration
from omnigent.factory.slack_manager_sessions import check_private_manager_host
from omnigent.factory.team import (
    TEAM_EXECUTION_UNAVAILABLE,
    FactoryTeam,
    family_root,
    watcher_records_a_team,
)
from omnigent.host.frames import HostHelloFrame
from omnigent.server.agent_session_scope import SESSION_SCOPE_LABEL_KEYS
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.host_registry import HostRegistry, _expected_host_owner, host_owner_scope
from omnigent.server.routes import _workspace_validation
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.fire import (
    FireDeps,
    _CannotLaunchScheduledFire,
    _make_connected_host_preflight,
    _require_pinned_host,
    _resolve_effective_task,
    _validate_fire_session_inputs,
)
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY
from omnigent.stores.host_store import HostStore
from tests._helpers.statements import recorded_statements
from tests.server.scheduled.test_fire import FakeHostRegistry, _task
from tests.server.test_factory_beta_slack_forwarding import _fake_runner
from tests.server.test_factory_beta_slack_link import (
    ALICE,
    _connect_manager_host,
    _fire,
    _fire_deps,
    _link,
)
from tests.server.test_factory_beta_slack_link import make as make
from tests.server.test_factory_rule_watcher import _body, save, watchers

OWNER = "owner@example.test"
PRINCIPAL = "team-principal@example.test"
TEAM_HOST = uuid.uuid4().hex
# The deployment may spell the host id in any form the host registry accepts.
TEAM = FactoryTeam("team-a", PRINCIPAL, str(uuid.UUID(TEAM_HOST)))
NOT_THE_TEAMS = "The Lead runs on a host other than the team's"


NOT_YOURS = "The Lead runs on a host you don't own"


# The host stat RPC itself, before any test stubs it.
_HOST_STAT = _workspace_validation._ask_host_stat


@dataclass
class _Tunnel:
    """A host's tunnel, faked behind the server's own host registry."""

    #: The owner scope each stat the registry let out went under, in order.
    stats: list[AccountAuthority | None] = field(default_factory=list)
    #: Whether the host fails the stats it gets.
    failing: bool = False


def _real_registry(app: Any, monkeypatch: pytest.MonkeyPatch, host_id: str) -> _Tunnel:
    """Connect *host_id* to a real host registry as its stored owner, faking only its
    tunnel, which answers each stat the registry sends."""
    registry = HostRegistry()
    owner = app.state.host_store.get_host(host_id)
    hello = HostHelloFrame(version="0.15.0", frame_protocol_version=1, name="box")
    with account_authority_scope(owner.user_id, owner.account_generation):
        registry.register(host_id, object(), hello, owner.user_id)
    tunnel = _Tunnel()
    send = registry.send_text

    def answer(conn: Any, data: str) -> None:
        send(conn, data)
        frame = json.loads(data)
        if frame["kind"] != "host.stat":
            return
        tunnel.stats.append(_expected_host_owner.get())
        path = frame["path"]
        result = (
            {"status": "failed", "error": "host unreachable"}
            if tunnel.failing
            else {
                "status": "ok",
                "exists": True,
                "type": "directory",
                "canonical_path": "/home/owner" if path == "~" else path,
            }
        )
        conn.pending_stats[frame["request_id"]].set_result(result)

    monkeypatch.setattr(registry, "send_text", answer)
    monkeypatch.setattr(_workspace_validation, "_ask_host_stat", _HOST_STAT)
    app.state.host_registry = app.state.runner_router._host_registry = registry
    return tunnel


def _team_hook(factory: Any, team: FactoryTeam | None, project_id: str | None = None) -> list[str]:
    """Set the deployment's team hook to answer *team* for every project, or only for
    *project_id*; returns the ids of the projects it's asked about."""
    calls: list[str] = []

    def hook(project: Any) -> FactoryTeam | None:
        calls.append(project.id)
        return team if project_id in (None, project.id) else None

    factory.factory_team = hook
    return calls


def _deps(
    db_uri: str,
    host_id: str,
    host_user: str,
    *,
    from_lead: bool,
    generation: str | None = None,
    sandbox: bool = False,
    team: FactoryTeam | None = TEAM,
) -> FireDeps:
    """One registered, online host, with the Lead on it or only pinned to it, in a project
    *OWNER* owns whose verified team is *team*. *generation* is the account registration the
    host connected under."""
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
        factory_team=lambda _project: team,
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


@pytest.mark.parametrize(
    ("host_id", "host_user", "host_generation", "error"),
    [
        (TEAM_HOST, PRINCIPAL, None, None),
        (TEAM_HOST, "erin@example.test", None, "host_not_owned"),
        (uuid.uuid4().hex, PRINCIPAL, None, "host_not_owned"),
        (uuid.uuid4().hex, "team-b-principal@example.test", None, "host_not_owned"),
        (uuid.uuid4().hex, OWNER, "owner-generation", "host_not_owned"),
        # A team host that carries any account registration is refused.
        (TEAM_HOST, PRINCIPAL, "principal-generation", "host_authority_revoked"),
    ],
    ids=[
        "team_host",
        "team_id_wrong_user",
        "principals_other_host",
        "another_teams_host",
        "owners_own_host",
        "team_principal_registered_as_an_account",
    ],
)
# The team's host may be marked as a sandbox, as a managed deployment's is. That changes
# nothing for a team: it's the project's lasting host, and every other host stays refused.
@pytest.mark.parametrize("sandbox", [False, True], ids=["unmarked", "sandbox_marked"])
def test_only_the_teams_verified_host_runs_a_team_projects_work(
    db_uri: str,
    host_id: str,
    host_user: str,
    host_generation: str | None,
    error: str | None,
    sandbox: bool,
) -> None:
    deps = _deps(
        db_uri, host_id, host_user, from_lead=True, generation=host_generation, sandbox=sandbox
    )
    host = deps.host_store.get_host(host_id)
    if error is None:
        assert _require_pinned_host(host, OWNER, "owner-generation", host_id, team=TEAM) is host
        return
    with pytest.raises(_CannotLaunchScheduledFire) as refused:
        _require_pinned_host(host, OWNER, "owner-generation", host_id, team=TEAM)
    assert refused.value.error_code == error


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
    # Another principal's sandbox-marked host isn't the team's either.
    other = uuid.uuid4().hex
    deps = _deps(db_uri, other, "team-b-principal@example.test", from_lead=True, sandbox=True)
    with pytest.raises(OmnigentError, match=NOT_THE_TEAMS):
        await check_private_manager_host(deps, OWNER, project_id=uuid.uuid4().hex, team=TEAM)


@pytest.mark.asyncio
async def test_a_team_projects_manager_runs_on_its_sandbox_marked_team_host(db_uri: str) -> None:
    """A managed deployment marks the team's host as a sandbox. It's still the project's
    lasting host, so the manager is placed on it like on an unmarked one."""
    deps = _deps(db_uri, TEAM_HOST, PRINCIPAL, from_lead=True, sandbox=True)
    placement = await check_private_manager_host(
        deps, OWNER, project_id=uuid.uuid4().hex, team=TEAM
    )
    assert placement is not None
    assert (placement.host_id, placement.execution_target) == (TEAM_HOST, "connected_host")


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
    ("host_user", "owner_team", "project_team", "allowed"),
    [
        (PRINCIPAL, "team-a", TEAM, True),
        (OWNER, None, TEAM, True),
        (PRINCIPAL, None, TEAM, False),
        (OWNER, "team-a", TEAM, False),
        # A team task whose project no longer has a team stops, even on its owner's own host.
        (OWNER, "team-a", None, False),
        (OWNER, None, None, True),
        # One whose project now has another team stops, even on that team's host.
        (PRINCIPAL, "team-a", replace(TEAM, owner_team="team-b"), False),
    ],
    ids=[
        "team_task_team_host",
        "personal_task_own_host",
        "personal_task_team_host",
        "team_task_own_host",
        "team_task_project_without_a_team",
        "personal_task_project_without_a_team",
        "team_task_project_of_another_team",
    ],
)
async def test_a_watchers_pin_is_checked_for_its_recorded_team_before_any_host_rpc(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    host_user: str,
    owner_team: str | None,
    project_team: FactoryTeam | None,
    allowed: bool,
) -> None:
    """A team task's preparation asks only its project's verified team host, read through
    the project, and as that team; a personal task's fire and preparation ask only its
    owner's own host. A pinned watcher never moves."""
    deps = _deps(db_uri, TEAM_HOST, host_user, from_lead=False, team=project_team)
    prompt = manager_configuration(uuid.uuid4().hex, uuid.uuid4().hex, "C0TEAM")["prompt"]
    task = _task(
        user_id=OWNER, host_id=TEAM_HOST, workspace="/repo", prompt=prompt, owner_team=owner_team
    )
    asked: list[str | None] = []

    async def home(_deps: FireDeps, host_id: str) -> str:
        asked.append(getattr(_expected_host_owner.get(), "user_id", None))
        return "/home/owner"

    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", home)
    checks = [lambda: _resolve_effective_task(deps, replace(task, workspace=None))]
    if owner_team is None:
        # Only a personal task's fire reaches its preflight on this server.
        checks.append(lambda: _make_connected_host_preflight(deps)(task))
    for check in checks:
        if allowed:
            await check()
            continue
        with pytest.raises(_CannotLaunchScheduledFire) as refused:
            await check()
        assert refused.value.error_code == "host_not_owned"
    assert asked == ([PRINCIPAL if owner_team else None] if allowed else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["slack_link", "rule"])
@pytest.mark.parametrize(
    ("team", "sandbox"),
    [(False, False), (True, False), (True, True)],
    ids=["personal", "team_owner", "team_owner_sandbox_marked_host"],
)
async def test_a_saved_watcher_prepares_on_its_projects_host_and_fires_only_if_personal(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, kind: str, team: bool, sandbox: bool
) -> None:
    """A personal project's watcher runs on its owner's own host. A team project's prepares
    on its verified team host, asking it only as the team, and this server never fires it
    or lets anyone prompt its session. The owner saves it and owns its runs; the team's
    principal only provides the host."""
    app, client, project, _ = await make(
        "factory", opted_in=True, people=True, executor={"config": {"harness": "claude-native"}}
    )
    factory = app.state.factory
    lead = factory.live_router_session(factory.project(project))
    host = lead.host_id
    if team:
        host = _connect_manager_host(app, db_uri, monkeypatch, owner=PRINCIPAL)
        factory.conversation_store.set_host_id(lead.id, host, workspace="/home/owner")
    if sandbox:
        # A managed deployment marks the team's host as a sandbox.
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlHost)
                .where(SqlHost.host_id == host)
                .values(sandbox_provider="example")
            )
    tunnel = _real_registry(app, monkeypatch, host)
    calls = _team_hook(factory, FactoryTeam("team-a", PRINCIPAL, host) if team else None)
    if kind == "slack_link":
        saved = await _link(client, project)
        assert saved.status_code == 200, saved.text
        assert saved.json()["manager_state"] == "active"
        task = app.state.scheduled_task_store.get(saved.json()["manager_task_id"])
    else:
        saved = await save(client, project, _body())
        assert saved.status_code == 200, saved.text
        assert saved.json()["desired_state"] == "active"
        [task] = watchers(app)
    owner_team = "team-a" if team else None
    assert (task.state, task.host_id, task.user_id, task.owner_team) == (
        "active",
        host,
        ALICE,
        owner_team,
    )
    assert app.state.host_store.get_host(host).user_id == (PRINCIPAL if team else ALICE)
    # Preparing the session asked the host, a team's only as its team.
    as_team = AccountAuthority(PRINCIPAL, None, 0)
    assert tunnel.stats and set(tunnel.stats) == {as_team if team else None}
    tunnel.stats.clear()
    calls.clear()
    delivered, run = await _fire(app, task)
    if team:
        # A team task's fire stops before it reads its team or asks its host anything.
        assert (delivered, run.error_code, run.error) == (
            [],
            "team_execution_unavailable",
            TEAM_EXECUTION_UNAVAILABLE,
        )
        assert (tunnel.stats, calls) == ([], [])
    else:
        assert delivered == [(task.session_id, task.prompt)], run.error
    # Even inside the owner's own scope, as a fire's is, preparing asks the host only as the
    # team. It authorizes once: one host read besides the new session's binding lock, and a
    # team's project and team read once.
    deps = _fire_deps(app)
    owner = AccountAuthority(ALICE, task.account_generation, 0)
    manager_project = factory.project(project)
    tunnel.stats.clear()
    calls.clear()
    with recorded_statements(db_uri) as statements:
        with host_owner_scope(ALICE, task.account_generation):
            prepared = await asyncio.to_thread(
                factory.slack_manager_create_session, task, manager_project
            )
            assert _expected_host_owner.get() == owner
    await asyncio.to_thread(prepared.discard)
    assert tunnel.stats and set(tunnel.stats) == {as_team if team else owner}
    selected = [sql.split(".", 1)[0] for sql in statements]
    counts = (len(calls), selected.count("SELECT projects"), selected.count("SELECT hosts"))
    assert counts == (team, team, 2), selected
    if team:
        # A host that fails its stat leaves the caller's own scope in place.
        tunnel.failing = True
        with host_owner_scope(ALICE, task.account_generation):
            with pytest.raises(_CannotLaunchScheduledFire):
                await _resolve_effective_task(deps, task)
            assert _expected_host_owner.get() == owner
        tunnel.failing = False
        # A team task pinned to any host but its team's is refused before any RPC.
        with pytest.raises(_CannotLaunchScheduledFire) as refused:
            await _validate_fire_session_inputs(
                deps,
                replace(task, host_id=lead.host_id, workspace="/home/owner"),
                validate_workspace=True,
            )
        assert refused.value.error_code == "host_not_owned"
    assert factory.conversation_store.get_conversation(task.session_id).host_id == host
    assert app.state.permission_store.check_access(ALICE, task.session_id, LEVEL_OWNER)
    await _no_one_prompts_a_team_watcher(app, client, task, team, calls)
    if team:
        # Filed into its owner's personal project, a team watcher's session stays its team's.
        personal = (await client.post("/v1/projects", json={"name": "Personal"})).json()["id"]
        calls = _team_hook(factory, FactoryTeam("team-a", PRINCIPAL, host), project)
        filed = await client.patch(
            f"/v1/sessions/{task.session_id}", json={"project_id": personal}
        )
        assert filed.status_code == 200, filed.text
        await _no_one_prompts_a_team_watcher(app, client, task, team, calls)
    if not team:
        # With a team hook set, a deleted automation's kept session stays its owner's.
        _team_hook(factory, None)
        app.state.scheduled_task_store.delete(task.id)
        assert app.state.scheduled_task_store.get(task.id) is None
        text = {"type": "input_text", "text": "Summarize the channel."}
        person = {"type": "message", "data": {"role": "user", "content": [text]}}
        async with _fake_runner(monkeypatch, []):
            answer = await client.post(f"/v1/sessions/{task.session_id}/events", json=person)
        assert answer.status_code == 202, answer.text


async def _no_one_prompts_a_team_watcher(
    app: Any, client: Any, task: Any, team: bool, calls: list[str]
) -> None:
    """A team watcher's session, wherever it's filed, runs as the team its task records, read
    without asking for the team now, so no person or agent prompts it here. For its
    credentials, one whose task is gone can't show it's personal."""
    conversations = app.state.factory.conversation_store
    watcher = conversations.get_conversation(task.session_id)
    calls.clear()
    events = f"/v1/sessions/{watcher.id}/events"
    text = {"type": "input_text", "text": "Check the channel now."}
    peer = {"type": "session_message", "data": {"message": "Check the channel now."}}
    person = {"type": "message", "data": {"role": "user", "content": [text]}}
    # A personal watcher's session refuses this peer message as before, for its missing
    # source. A person's message there would start its runner, so it isn't sent here.
    for event in (peer, person) if team else (peer,):
        answer = await client.post(events, json=event)
        refused = (answer.status_code, TEAM_EXECUTION_UNAVAILABLE in answer.text)
        assert refused == ((409, True) if team else (403, False)), answer.text
    assert calls == []
    gone = {**watcher.labels, SCHEDULED_TASK_ORIGIN_LABEL_KEY: uuid.uuid4().hex}
    assert watcher_records_a_team(app.state, replace(watcher, labels=gone))
    # A sub-agent's root, read for it, carries only the labels these checks read, however
    # many updates gave it others.
    for batch in range(3):
        conversations.set_labels(watcher.id, {f"note.{batch}.{n}": "x" for n in range(20)})
    sub_agent = replace(watcher, id=uuid.uuid4().hex, root_conversation_id=watcher.id)
    kept = {SCHEDULED_TASK_ORIGIN_LABEL_KEY, *SESSION_SCOPE_LABEL_KEYS}
    full = conversations.get_conversation(watcher.id).labels
    assert len(full) > 60
    assert family_root(app.state, sub_agent).labels == {
        key: value for key, value in full.items() if key in kept
    }
