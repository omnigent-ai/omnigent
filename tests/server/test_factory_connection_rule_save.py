"""Guard saving a GitHub rule: gate and Owner first, one rule per repository, one timed watcher."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import connection_rule_reads, rule_watcher
from omnigent.factory.beta.connection_rule_reads import _RULE_ID_NAMESPACE
from omnigent.factory.beta.connection_rules import ConnectionRuleStore
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.slack_link import MANAGER_OPERATION_TIMEOUT_SECONDS
from omnigent.factory.beta.store import BetaRevisionConflictError
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.slack_trigger import ManagerPlacement, factory_target, is_rule_watcher
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ
from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID
from omnigent.server.scheduled.schedule import is_trigger_automation
from omnigent.server.scheduled.scheduler import ScheduledTaskScheduler
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta_slack_link import _features, _mount_automations
from tests.server.test_factory_beta_slack_link import make as make

REPOSITORY_ID = 1296269


def _body(request_key: str = "save-1", repository: str = "example/widgets", **changes: Any):
    return {
        "request_key": request_key,
        "provider": "github",
        "provider_instance": "github.com",
        "source_scope": {"repository_id": REPOSITORY_ID, "repository": repository},
        "connection_ref": "octo",
        "events": ["issue_opened"],
        **changes,
    }


async def rule_project(make: Any, db_uri: str) -> tuple[FastAPI, httpx.AsyncClient, str]:
    """A Factory project whose Lead runs on the Owner's connected host, with its agent set."""
    app, client, project, _ = await make(
        "factory", opted_in=True, people=True, executor={"config": {"harness": "claude-native"}}
    )
    factory = app.state.factory
    lead = factory.live_router_session(factory.project(project))
    projects = SqlAlchemyProjectStore(db_uri)
    entity = projects.get(project, user_id=ALICE)
    assert entity is not None and lead is not None
    projects.update(project, user_id=ALICE, config={**entity.config, "agent_id": lead.agent_id})
    return app, client, project


async def save(
    client: httpx.AsyncClient, project: str, body: dict[str, Any], user: str = ALICE
) -> httpx.Response:
    url = f"/v1/projects/{project}/connections/rules"
    return await client.post(url, json=body, headers={"X-Forwarded-Email": user})


def watchers(app: FastAPI) -> list[Any]:
    return [task for task in app.state.scheduled_task_store.list() if is_rule_watcher(task.prompt)]


def move_lead(app: FastAPI, project: str) -> str:
    """Move the project's Lead to another connected host of the Owner's, and return its id."""
    factory, host_id = app.state.factory, uuid.uuid4().hex
    # A host's name is its key per owner, so the second gets its own.
    app.state.host_store.upsert_on_connect(host_id, "desktop", ALICE)
    app.state.host_store.update_harness_readiness(host_id, {"claude-native": True})
    app.state.host_registry.online.add(host_id)
    lead = factory.live_router_session(factory.project(project))
    factory.conversation_store.set_host_id(lead.id, host_id, workspace="/home/owner")
    return host_id


@pytest.mark.asyncio
async def test_the_owner_saves_a_rule_whose_watcher_continues_beside_the_lead(
    make: Any, db_uri: str
) -> None:
    app, client, project = await rule_project(make, db_uri)
    factory = app.state.factory
    forged = {"created_by": BOB, "account_ref": {"principal_user_id": BOB}}
    response = await save(client, project, _body(**forged))
    assert response.status_code == 200, response.text
    rule = ConnectionRuleStore(factory.beta).get(project, response.json()["id"])
    assert rule is not None
    # One source holds one rule: its id comes from GitHub's stable repository id.
    key = f"github:{REPOSITORY_ID}"
    assert (rule.scope_key, rule.created_by, rule.account_ref.principal_user_id) == (
        key,
        ALICE,
        ALICE,
    )
    assert rule.id == uuid.uuid5(_RULE_ID_NAMESPACE, f"{project}/github.com/{key}").hex
    [task] = watchers(app)
    assert (rule.manager_task_id, rule.manager_operation) == (task.id, None)
    expected = rule_watcher.rule_watcher_configuration(
        project, rule.id, "example/widgets", "issue_opened"
    )
    assert {name: getattr(task, name) for name in expected} == expected
    # Hourly, and a run due while the last one still works is skipped rather than stacked.
    assert (task.rrule, task.overlap_mode) == ("FREQ=MINUTELY;INTERVAL=60", "skip")
    assert factory_target(task.prompt) == (project, rule.id)
    # Hourly and staggered like a scheduled automation, not polled like a trigger.
    assert not is_trigger_automation(task)
    lead = factory.live_router_session(factory.project(project))
    assert (task.state, task.project_id, task.permission_mode) == ("active", None, None)
    assert task.host_id == lead.host_id and task.session_id is not None
    # With no saved mode it runs as Slack's manager does: a reviewer answers its approvals.
    session = factory.conversation_store.get_conversation(task.session_id)
    assert session.terminal_launch_args == PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]
    assert response.json()["health"]["state"] == "healthy"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_save_registers_its_watcher_with_a_legacy_scheduler(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    app, client, project = await rule_project(make, db_uri)
    # With automations_v2 off, this scheduler loads tasks only when it starts.
    scheduler = ScheduledTaskScheduler(app.state.scheduled_task_store, AsyncMock())
    app.state.scheduled_task_dispatch_enabled = False
    app.state.scheduled_task_scheduler = scheduler
    loop = asyncio.get_running_loop()
    request: list[asyncio.Task[httpx.Response]] = []
    save_rule = connection_rule_reads._save_rule

    def cancelled_after_the_write(*args: Any) -> Any:
        saved = save_rule(*args)
        # The client goes away once the rule and its watcher are stored.
        loop.call_soon_threadsafe(request[0].cancel)
        return saved

    if cancelled:
        monkeypatch.setattr(connection_rule_reads, "_save_rule", cancelled_after_the_write)
    await scheduler.start()
    try:
        request.append(asyncio.create_task(save(client, project, _body())))
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await request[0]
        else:
            response = await request[0]
            assert response.status_code == 200, response.text
        [task] = watchers(app)
        assert scheduler.next_run_at(task.id) is not None
    finally:
        scheduler.stop()


@pytest.mark.asyncio
async def test_a_save_that_fails_after_its_request_is_cancelled_logs_the_failure(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, client, project = await rule_project(make, db_uri)
    loop = asyncio.get_running_loop()
    request: list[asyncio.Task[httpx.Response]] = []

    def fails_after_the_client_goes_away(*args: Any) -> Any:
        loop.call_soon_threadsafe(request[0].cancel)
        raise RuntimeError("Synthetic save failure")

    monkeypatch.setattr(connection_rule_reads, "_save_rule", fails_after_the_client_goes_away)
    request.append(asyncio.create_task(save(client, project, _body())))
    with caplog.at_level(logging.WARNING, connection_rule_reads.__name__):
        with pytest.raises(asyncio.CancelledError):
            await request[0]
    [record] = [
        record for record in caplog.records if record.name == connection_rule_reads.__name__
    ]
    assert str(record.exc_info[1]) == "Synthetic save failure"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "edited", "archived"])
async def test_a_re_save_resumes_a_watcher_an_older_server_paused(
    make: Any, db_uri: str, change: str
) -> None:
    app, client, project = await rule_project(make, db_uri)
    assert (await save(client, project, _body())).status_code == 200
    [task] = watchers(app)
    tasks = app.state.scheduled_task_store
    tasks.configure_dispatch(True)  # Durable dispatch keeps each active task's next run.
    # An older server pauses the task, as for a Slack manager whose link is gone.
    tasks.update(task.id, state="paused")
    if change == "edited":
        tasks.update(task.id, rrule="FREQ=MINUTELY;INTERVAL=5")
    elif change == "archived":
        app.state.factory.conversation_store.update_conversation(task.session_id, archived=True)
    assert (await save(client, project, _body())).status_code == 200
    # Only a watcher that still matches its rule and has a usable session resumes.
    resumed = tasks.get(task.id)
    assert resumed is not None
    assert (resumed.state == "active") is (change == "none")
    assert (resumed.next_run_at is not None) is (change == "none")


@pytest.mark.asyncio
async def test_a_retried_or_concurrent_save_keeps_one_rule_and_one_watcher(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project = await rule_project(make, db_uri)
    factory = app.state.factory
    tasks = app.state.scheduled_task_store
    rules = ConnectionRuleStore(factory.beta)
    agent = factory.project(project).config["agent_id"]
    # The Owner's own automation, listed before the watcher; the retry's restore leaves it alone.
    # Tasks list by creation second, then id, so this id keeps it first within the same second.
    neighbour = tasks.create("0" * 32, "Personal", "Watch", "FREQ=DAILY", ALICE, agent, "UTC")
    create = tasks.create
    failures = [RuntimeError("Synthetic task store outage")]

    def first_create_fails(*args: Any, **kwargs: Any) -> Any:
        if failures:
            raise failures.pop()
        return create(*args, **kwargs)

    monkeypatch.setattr(tasks, "create", first_create_fails)
    with pytest.raises(RuntimeError):
        await save(client, project, _body())
    [partial] = rules.list_by_project(project).items
    reserved = rule_watcher._reserved_task(partial)
    assert reserved is not None and partial.manager_task_id == reserved
    # The next stops after the task is created; the Owner then edits that reserved task.
    prepare = factory.slack_manager_create_session
    monkeypatch.setattr(factory, "slack_manager_create_session", None)
    assert (await save(client, project, _body())).status_code == 409
    monkeypatch.setattr(factory, "slack_manager_create_session", prepare)
    stored = tasks.get(reserved)
    assert stored is not None and stored.session_id is None
    # The rule records its task first, so Automations refuses to delete it mid-start.
    _mount_automations(app)
    owner = {"X-Forwarded-Email": ALICE}
    refused = await client.delete(f"/v1/scheduled-tasks/{reserved}", headers=owner)
    assert refused.status_code == 409, refused.text
    path = f"/v1/projects/{project}/connections/rules/{partial.id}"
    view = await client.get(path, headers=owner)
    assert view.json()["health"]["state"] == "starting", view.text
    # Past Slack's start timeout, a start nobody has retried reads as needing repair.
    now = factory.beta.now
    monkeypatch.setattr(factory.beta, "now", lambda: now() + MANAGER_OPERATION_TIMEOUT_SECONDS)
    view = await client.get(path, headers=owner)
    expired = {"state": "needs_repair", "action": None, "reason": None}
    assert view.json()["health"] == expired, view.text
    monkeypatch.setattr(factory.beta, "now", now)
    tasks.update(reserved, rrule="FREQ=MINUTELY;INTERVAL=5")
    moved = move_lead(app, project)
    # A retry restores and finishes the reserved watcher beside the moved Lead.
    for _ in range(2):
        response = await save(client, project, _body())
        assert response.status_code == 200, response.text
        assert response.json()["id"] == partial.id
    assert [(task.id, task.rrule) for task in watchers(app)] == [(reserved, stored.rrule)]
    task = tasks.get(reserved)
    assert (task.host_id, task.execution_target) == (moved, "connected_host")
    assert factory.conversation_store.get_conversation(task.session_id).host_id == moved
    assert tasks.get(neighbour.id) == neighbour

    # A duplicate start that runs while the first is creating the watcher shares it.
    other = 1296270
    second = uuid.uuid5(_RULE_ID_NAMESPACE, f"{project}/github.com/github:{other}").hex
    duplicate: list[Any] = []
    placement = await factory.slack_manager_check_host(ALICE, None, project, "connected_host")

    def duplicate_starts_meanwhile(*args: Any, **kwargs: Any) -> Any:
        if not duplicate:
            duplicate.append(None)
            stored = rules.get(project, second)
            assert stored is not None
            entity = factory.project(project)
            agent = entity.config["agent_id"]
            duplicate[0] = rule_watcher.start_rule_watcher(
                factory, entity, stored, agent, placement
            )
        return create(*args, **kwargs)

    monkeypatch.setattr(tasks, "create", duplicate_starts_meanwhile)
    scope = {"repository_id": other, "repository": "example/gadgets"}
    for _ in range(2):
        response = await save(client, project, _body("save-2", source_scope=scope))
        assert response.status_code == 200, response.text
        assert response.json()["id"] == second
    assert [task.id for task in watchers(app) if task.id != reserved] == [
        duplicate[0].manager_task_id
    ]


@pytest.mark.asyncio
async def test_a_retry_refuses_a_reserved_task_shared_meanwhile(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project = await rule_project(make, db_uri)
    factory = app.state.factory
    prepare = factory.slack_manager_create_session
    monkeypatch.setattr(factory, "slack_manager_create_session", None)
    assert (await save(client, project, _body())).status_code == 409
    monkeypatch.setattr(factory, "slack_manager_create_session", prepare)
    [rule] = ConnectionRuleStore(factory.beta).list_by_project(project).items
    # Shared while unlocked, with its header edited away; the retry would restore it.
    app.state.scheduled_task_store.update(rule.manager_task_id, prompt="Watch")
    app.state.permission_store.ensure_user(BOB)
    app.state.permission_store.grant_for_scheduled_task(BOB, rule.manager_task_id, LEVEL_READ)
    response = await save(client, project, _body())
    assert response.status_code == 409, response.text
    task = app.state.scheduled_task_store.get(rule.manager_task_id)
    assert task is not None and task.session_id is None


@pytest.mark.asyncio
async def test_a_start_on_the_old_pin_cannot_attach_after_a_retry_moved_the_watcher(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project = await rule_project(make, db_uri)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    prepare = factory.slack_manager_create_session
    monkeypatch.setattr(factory, "slack_manager_create_session", None)
    assert (await save(client, project, _body())).status_code == 409
    [rule] = ConnectionRuleStore(factory.beta).list_by_project(project).items
    old_pin = tasks.get(rule.manager_task_id)
    moved = move_lead(app, project)
    prepared: list[str] = []

    def recorded_prepare(task: Any, project: Any) -> Any:
        session = prepare(task, project)
        prepared.append(session.session_id)
        return session

    monkeypatch.setattr(factory, "slack_manager_create_session", recorded_prepare)
    update, lost = tasks.update, []

    def old_start_attaches_after_the_re_pin(task_id: str, **fields: Any) -> Any:
        updated = update(task_id, **fields)
        if "execution_target" in fields and not lost:
            entity = factory.project(project)
            try:
                rule_watcher._attach_session(factory, tasks, old_pin, entity, "active")
            except OmnigentError as error:
                lost.append(error.code)
        return updated

    monkeypatch.setattr(tasks, "update", old_start_attaches_after_the_re_pin)
    response = await save(client, project, _body())
    assert response.status_code == 200, response.text
    # Only the retry's own session attaches; the old pin's is discarded with a 409.
    assert lost == [ErrorCode.CONFLICT]
    [old_session, retry_session] = prepared
    assert factory.conversation_store.get_conversation(old_session) is None
    task = tasks.get(rule.manager_task_id)
    assert (task.host_id, task.session_id) == (moved, retry_session)
    assert [watcher.id for watcher in watchers(app)] == [task.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["before", "during"])
async def test_a_settings_write_read_before_the_watcher_started_cannot_undo_it(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    app, client, project = await rule_project(make, db_uri)
    rules = ConnectionRuleStore(app.state.factory.beta)
    tasks = app.state.scheduled_task_store
    snapshots: list[Any] = []
    reserved, create = rule_watcher._reserved_task, tasks.create

    def read_before(rule: Any) -> Any:
        if read == "before" and not snapshots:
            snapshots.append(rules.get(project, rule.id))
        return reserved(rule)

    def read_during(*args: Any, **kwargs: Any) -> Any:
        if read == "during" and not snapshots:
            [rule] = rules.list_by_project(project).items
            snapshots.append(rule)
        return create(*args, **kwargs)

    monkeypatch.setattr(rule_watcher, "_reserved_task", read_before)
    monkeypatch.setattr(tasks, "create", read_during)
    response = await save(client, project, _body())
    assert response.status_code == 200, response.text
    [stale] = snapshots
    # Each watcher write advances the revision, so a settings write read before one conflicts.
    settings = replace(stale, revision=stale.revision + 1)
    with pytest.raises(BetaRevisionConflictError):
        rules.put(settings, expected_revision=stale.revision)
    [task] = watchers(app)
    stored = rules.get(project, response.json()["id"])
    assert stored is not None
    assert (stored.manager_task_id, stored.manager_operation) == (task.id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", ["factory_off", "manager"])
async def test_a_closed_gate_or_a_manager_reads_and_saves_nothing(
    make: Any, db_uri: str, closed: str
) -> None:
    app, client, project = await rule_project(make, db_uri)
    if closed == "factory_off":
        _features(app, "-factory")
    else:
        entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
        assert entity is not None
        SqlProjectShareProvider(db_uri).grant(entity, BOB, LEVEL_MANAGE, actor=ALICE)
    with recorded_statements(db_uri) as statements:
        response = await save(client, project, _body(), BOB if closed == "manager" else ALICE)
    assert response.status_code == 404, response.text
    # With Factory off nothing is read; a Manager's request stops before any beta read.
    read = statements if closed == "factory_off" else [s for s in statements if "beta_" in s]
    assert read == []
    assert watchers(app) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second",
    [
        pytest.param({"request_key": "save-2", "repository": "example/renamed"}, id="renamed"),
        pytest.param({"request_key": "save-2", "paused": True}, id="paused"),
    ],
)
async def test_one_repository_holds_one_rule(
    make: Any, db_uri: str, second: dict[str, Any]
) -> None:
    app, client, project = await rule_project(make, db_uri)
    first = await save(client, project, _body())
    assert first.status_code == 200, first.text
    rules = ConnectionRuleStore(app.state.factory.beta)
    if second.get("paused"):
        stored = rules.get(project, first.json()["id"])
        assert stored is not None
        paused = replace(stored, desired_state="paused", revision=stored.revision + 1)
        assert rules.put(paused, expected_revision=stored.revision)
    changes = {name: value for name, value in second.items() if name != "paused"}
    response = await save(client, project, _body(**changes))
    assert response.status_code == 409, response.text
    assert len(rules.list_by_project(project).items) == len(watchers(app)) == 1


@pytest.mark.asyncio
async def test_the_rule_cap_stops_a_new_repository_before_a_watcher(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project = await rule_project(make, db_uri)
    monkeypatch.setitem(DOC_KINDS, "connection_rule", replace(DOC_KINDS["connection_rule"], cap=1))
    assert (await save(client, project, _body())).status_code == 200
    scope = {"repository_id": 1296270, "repository": "example/gadgets"}
    response = await save(client, project, _body("save-2", source_scope=scope))
    assert response.status_code == 409, response.text
    assert len(watchers(app)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placement",
    [None, ManagerPlacement(execution_target="managed_sandbox")],
    ids=["no-lead", "sandbox-lead"],
)
async def test_a_watcher_with_no_place_to_run_saves_nothing(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, placement: Any
) -> None:
    app, client, project = await rule_project(make, db_uri)

    async def place(*_: Any) -> Any:
        return placement

    monkeypatch.setattr(app.state.factory, "slack_manager_check_host", place)
    response = await save(client, project, _body())
    assert response.status_code == 409, response.text
    assert ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items == []
    assert watchers(app) == []


@pytest.mark.asyncio
async def test_a_server_without_automations_keeps_the_rule_and_answers_409(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project = await rule_project(make, db_uri)
    monkeypatch.setattr(app.state.factory, "slack_manager_tasks", lambda: None)
    response = await save(client, project, _body())
    assert response.status_code == 409, response.text
    assert len(ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items) == 1
    assert watchers(app) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent", "status"),
    [("missing", 404), ("another-users", 404), ("proactive", 400), ("disabled", 409)],
)
async def test_an_unusable_project_agent_saves_nothing(
    make: Any, db_uri: str, agent: str, status: int
) -> None:
    app, client, project = await rule_project(make, db_uri)
    projects, agents = SqlAlchemyProjectStore(db_uri), app.state.agent_store
    entity = projects.get(project, user_id=ALICE)
    assert entity is not None
    lead = agents.get(entity.config["agent_id"])
    named = {"proactive": PROACTIVE_AGENT_ID, "disabled": lead.id}
    configured = named.get(agent, uuid.uuid4().hex)
    if agent == "another-users":
        configured = agents.create_user_agent(configured, lead.name, lead.bundle_location, BOB).id
    app.state.suppressed_agent_names = frozenset({lead.name} if agent == "disabled" else ())
    projects.update(project, user_id=ALICE, config={**entity.config, "agent_id": configured})
    response = await save(client, project, _body())
    assert response.status_code == status, response.text
    assert ConnectionRuleStore(app.state.factory.beta).list_by_project(project).items == []
    assert app.state.scheduled_task_store.list() == []
