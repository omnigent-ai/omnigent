"""Slack link, watcher and ticket-label journeys guard claims, destinations and lifecycle."""

from __future__ import annotations

import asyncio
import re
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.errors import OmnigentError
from omnigent.factory.beta import slack_link
from omnigent.factory.beta.slack_link import SlackLinkBody
from omnigent.factory.beta.store import WORKSPACE_SCOPE, SqlAlchemyBetaFactoryStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.test_factory_beta import ALICE, BOB
from tests.server.test_factory_beta import make as _beta_make


@pytest_asyncio.fixture
async def make(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests.server.helpers import create_test_session

    async for base in _beta_make.__wrapped__(runtime_init, db_uri, tmp_path):

        async def build(
            *args: Any,
            _base: Any = base,
            lead_started: bool = True,
            clock: list[float] | None = None,
            **kwargs: Any,
        ) -> Any:
            app, client, project, session = await _base(*args, **kwargs)
            if clock is not None:
                app.state.factory._stores["beta"] = SqlAlchemyBetaFactoryStore(
                    db_uri, gate=app.state.factory.beta_open, clock=lambda: clock[0]
                )
            app.state.factory.start_beta_hooks()
            app.state.scheduled_task_store = SqlAlchemyScheduledTaskStore(db_uri)
            host_id = _connect_manager_host(
                app,
                db_uri,
                monkeypatch,
                owner=app.state.factory.project(project).user_id or "local",
            )
            seeded = await create_test_session(client)
            conversation = app.state.factory.conversation_store.get_conversation(seeded["id"])
            agent = app.state.agent_store.get(conversation.agent_id)
            app.state.agent_store.create(uuid.uuid4().hex, "slack-default", agent.bundle_location)
            if lead_started and kwargs.get("opted_in"):
                from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
                from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

                conversations = app.state.factory.conversation_store
                conversations.set_conversation_project(conversation.id, project)
                conversations.set_host_id(conversation.id, host_id, workspace="/home/owner")
                conversations.set_labels(
                    conversation.id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
                )
                assert app.state.factory.identities.set_active_session(
                    project, LEAD_IDENTITY_UUID, conversation.id
                )
            return app, client, project, session

        yield build


CHANNEL = "C0FACTORY"
BOB_HEADERS = {"X-Forwarded-Email": BOB}


def _connect_manager_host(
    app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch, *, owner: str = ALICE
) -> str:
    """Use the existing host fixture and stub only its filesystem RPC."""
    from omnigent.server.routes import _workspace_validation
    from omnigent.stores.host_store import HostStore
    from tests.server.integration.test_scheduled_tasks_routes import _register_host
    from tests.server.scheduled.test_fire import FakeHostRegistry

    host_id = uuid.uuid4().hex
    app.state.host_store = HostStore(db_uri)
    _register_host(app, host_id, owner)
    online = getattr(app.state.host_registry, "online", set())
    app.state.host_registry = FakeHostRegistry({*online, host_id})
    # Keep the real routing classifier pointed at this test host registry and store.
    app.state.runner_router._host_registry = app.state.host_registry
    app.state.runner_router._host_store = app.state.host_store

    owner_loop = asyncio.get_running_loop()

    async def stat(**fields: Any) -> dict[str, Any]:
        assert asyncio.get_running_loop() is owner_loop
        path = fields["path"]
        return {
            "exists": True,
            "type": "directory",
            "canonical_path": "/home/owner" if path == "~" else path,
        }

    monkeypatch.setattr(_workspace_validation, "_ask_host_stat", stat)
    return host_id


def _links(project: str) -> str:
    return f"/v1/projects/{project}/slack/links"


async def _project(client: httpx.AsyncClient, db_uri: str) -> str:
    """Another opted-in project of Alice's, next to the one the server was built with."""
    project = (await client.post("/v1/projects", json={"name": uuid.uuid4().hex})).json()["id"]
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    return project


async def _link(client: httpx.AsyncClient, project: str, channel: str = CHANNEL) -> httpx.Response:
    return await client.post(_links(project), json={"channel_id": channel})


def _claim(app: FastAPI, channel: str = CHANNEL) -> dict[str, Any] | None:
    doc = app.state.factory.beta.get_doc(WORKSPACE_SCOPE, slack_link.CLAIM_KIND, channel)
    return None if doc is None else doc.payload


@contextmanager
def _sql_hook(engine: Any, callback: Any, event: str = "before_cursor_execute") -> Any:
    sa.event.listen(engine, event, callback)
    try:
        yield
    finally:
        sa.event.remove(engine, event, callback)


@contextmanager
def _sql_failure(engine: Any, fragment: str, *, error: Exception | None = None) -> Any:
    def fail(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if fragment.upper() in sql.upper():
            raise error or sa.exc.SQLAlchemyError("Synthetic database outage")

    with _sql_hook(engine, fail):
        yield


async def _fire(
    app: FastAPI, task: Any, *, runtime: Any = None
) -> tuple[list[tuple[str, str]], Any]:
    from omnigent.server.scheduled.fire import FireDeps, build_on_fire
    from tests.server.scheduled.test_fire import _drain

    state = app.state
    runtime = runtime or app.state.factory
    delivered: list[tuple[str, str]] = []

    async def dispatch(conversation: Any, effective: Any) -> None:
        delivered.append((conversation.id, effective.prompt))

    deps = FireDeps(
        scheduled_task_store=state.scheduled_task_store,
        agent_store=state.agent_store,
        conversation_store=runtime.conversation_store,
        permission_store=state.permission_store,
        host_store=state.host_store,
        host_registry=state.host_registry,
        runner_router=state.runner_router,
        agent_cache=runtime.agent_cache,
        artifact_store=runtime.artifact_store,
        file_store=runtime.file_store,
        project_store=runtime._project_store,
        app_state=state,
    )
    assert await build_on_fire(deps, launch_dispatch=dispatch)(task.workspace_id, task.id)
    await _drain()
    return delivered, state.scheduled_task_store.list_runs(task.id)[0][0]


def _factory_tables(statements: list[str]) -> set[str]:
    tables = {
        match[1].lower()
        for sql in statements
        for match in re.finditer(r'(?i)(?:FROM|JOIN|INTO|UPDATE)\s+["`]?([a-z_][a-z_0-9]*)', sql)
    }
    return {
        table
        for table in tables
        if table.startswith(("beta_factory_", "project_")) or table == "projects"
    }


def test_a_link_s_slack_ids_are_tidied_and_checked() -> None:
    """Slack identifiers normalize case and whitespace and reject invalid destinations."""
    body = SlackLinkBody(channel_id=" c0factory ", team_id="t0team", channel_name="#ops")
    assert slack_link._cleaned(body) == (CHANNEL, "T0TEAM", "ops")
    assert slack_link._cleaned(SlackLinkBody(channel_id="G0PRIVATE")) == ("G0PRIVATE", None, None)
    # A direct message's id, free text, and a team id that isn't one are refused.
    for bad in (
        {"channel_id": "D0DIRECT"},
        {"channel_id": "ops chat"},
        {"channel_id": CHANNEL, "team_id": "x"},
    ):
        with pytest.raises(OmnigentError):
            slack_link._cleaned(SlackLinkBody(**bad))


async def _edit(client: httpx.AsyncClient, task_id: str, fields: dict[str, Any]) -> httpx.Response:
    return await client.patch(f"/v1/scheduled-tasks/{task_id}", json=fields)


async def _repair(client: httpx.AsyncClient, project: str, binding_id: str) -> httpx.Response:
    return await client.post(f"{_links(project)}/{binding_id}/repair")


async def _manager(make: Any, **kwargs: Any) -> tuple[Any, Any, str, dict[str, Any], Any]:
    app, client, project, _ = await make("factory", opted_in=True, people=True, **kwargs)
    _mount_automations(app)
    response = await _link(client, project)
    assert response.status_code == 200, response.text
    binding = response.json()
    return (
        app,
        client,
        project,
        binding,
        app.state.scheduled_task_store.get(binding["manager_task_id"]),
    )


@pytest.mark.asyncio
async def test_only_the_owner_reaches_the_link_routes_and_a_manager_is_refused(
    make: Any, db_uri: str
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
    assert entity is not None
    SqlProjectShareProvider(db_uri).grant(entity, BOB, LEVEL_MANAGE, actor=ALICE)
    links = _links(project)
    for method, path in (
        ("GET", links),
        ("POST", links),
        ("POST", f"{links}/{uuid.uuid4().hex}/repair"),
        ("POST", f"{links}/{uuid.uuid4().hex}/pause"),
        ("POST", f"{links}/{uuid.uuid4().hex}/resume"),
        ("DELETE", f"{links}/{uuid.uuid4().hex}"),
        ("GET", f"/v1/projects/{project}/slack/audit"),
    ):
        body = {"channel_id": CHANNEL} if method == "POST" else None
        response = await client.request(method, path, json=body, headers=BOB_HEADERS)
        assert response.status_code == 404, (method, path)
    assert _claim(app) is None
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    denied = await client.post(
        links,
        json={"channel_id": CHANNEL},
        headers={ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex},
    )
    assert denied.status_code == 403 and _claim(app) is None

    body = {"channel_id": " c0factory ", "team_id": "t0team", "channel_name": "#ops"}
    linked = (await client.post(links, json=body)).json()
    assert linked == {
        "object": "project.slack_link",
        "id": linked["id"],
        "channel_id": CHANNEL,
        "team_id": "T0TEAM",
        "channel_name": "ops",
        "linked_by": ALICE,
        "linked_at": linked["linked_at"],
        "manager_task_id": linked["manager_task_id"],
        "created_manager_task_id": linked["manager_task_id"],
        "desired_state": "active",
        "manager_operation_pending": False,
        "manager_state": "active",
    }
    # Linking the same channel again returns the link it has, and an id that isn't a
    # channel's is refused.
    assert (await _link(client, project)).json() == linked
    assert (await _link(client, project, "D0DIRECT")).status_code == 400
    assert (await client.get(links)).json() == {
        "object": "list",
        "data": [linked],
        "next_cursor": None,
    }

    # The list is paged by link id.
    second = (await _link(client, project, "C0SECOND")).json()
    page = (await client.get(links, params={"limit": 1})).json()
    rest = (await client.get(links, params={"limit": 1, "after": page["next_cursor"]})).json()
    assert len(page["data"]) == len(rest["data"]) == 1 and rest["next_cursor"] is None
    assert {link["id"] for link in page["data"] + rest["data"]} == {linked["id"], second["id"]}
    # The page asked for doesn't change which links a repeated request finds.
    assert (await _link(client, project, "C0SECOND")).json() == second

    assert (await client.delete(f"{links}/{linked['id']}")).json()["deleted"] is True
    assert [link["id"] for link in (await client.get(links)).json()["data"]] == [second["id"]]
    assert (await client.delete(f"{links}/{linked['id']}")).status_code == 404
    before = app.state.scheduled_task_store.list(owner_user_id=ALICE)
    app.state.picker_curation = replace(app.state.picker_curation, default_agent_name="missing")
    assert (await _link(client, project, "C0NOAGENT")).status_code == 400
    assert _claim(app, "C0NOAGENT") is None
    assert app.state.scheduled_task_store.list(owner_user_id=ALICE) == before


@pytest.mark.asyncio
async def test_a_claim_follows_its_link_through_unlink_and_project_delete(
    make: Any, db_uri: str
) -> None:
    """Each binding names its channel and each claim its binding, so every way a link
    ends frees the channel for another project."""
    app, client, first, _ = await make("factory", opted_in=True, people=True)
    second = await _project(client, db_uri)

    async def linked(project: str) -> str:
        response = await _link(client, project)
        assert response.status_code == 200, response.text
        binding = app.state.factory.beta.get_doc(
            project, slack_link.BINDING_KIND, response.json()["id"]
        )
        assert binding is not None and binding.payload["channel_id"] == CHANNEL
        claim = _claim(app)
        assert claim is not None and claim["project_id"] == uuid.UUID(project).hex
        return response.json()["id"]

    # The dashed id reaches the same project, and the claim still names it in bare hex.
    binding = await linked(str(uuid.UUID(first)))
    refused = await _link(client, second)
    assert refused.status_code == 409 and first not in refused.text

    # Unlinking frees the channel.
    assert (await client.delete(f"{_links(first)}/{binding}")).is_success
    assert _claim(app) is None
    binding = await linked(second)
    assert (await client.delete(f"{_links(second)}/{binding}")).is_success

    # So does deleting the project: its claim stays for the sweep to release, and
    # another project takes the channel over meanwhile, which its audit says.
    await linked(first)
    assert (await client.delete(f"/v1/projects/{first}")).is_success
    claim = _claim(app)
    assert claim is not None and claim["project_id"] == first
    taken = await linked(second)
    audit = [
        event
        for event in (await client.get(f"/v1/projects/{second}/slack/audit")).json()["data"]
        if event["action"] in ("linked", "unlinked")
    ]
    assert [(event["action"], event["took_over"]) for event in audit] == [
        ("linked", False),
        ("unlinked", False),
        ("linked", True),
    ]
    last = {key: value for key, value in audit[-1].items() if key not in ("id", "created_at")}
    assert last == {
        "action": "linked",
        "actor": ALICE,
        "binding_id": taken,
        "channel_id": CHANNEL,
        "took_over": True,
    }


@pytest.mark.asyncio
async def test_link_changes_are_audited_oldest_first(make: Any) -> None:
    _, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()["id"]
    await client.delete(f"{_links(project)}/{binding}")
    url = f"/v1/projects/{project}/slack/audit"
    pages = [(await client.get(url, params={"limit": 1})).json()]
    pages.append((await client.get(url, params={"after": pages[0]["next_cursor"]})).json())
    events = [event for page in pages for event in page["data"]]
    assert [(event["action"], event["binding_id"]) for event in events] == [
        ("linked", binding),
        ("manager_created", binding),
        ("manager_removed", binding),
        ("unlinked", binding),
    ]
    assert {event["actor"] for event in events} == {ALICE}
    assert [(event["action"], event["channel_id"]) for event in events] == [
        ("linked", CHANNEL),
        ("manager_created", None),
        ("manager_removed", None),
        ("unlinked", CHANNEL),
    ]
    assert pages[1]["next_cursor"] is None


def _mount_automations(app: FastAPI) -> None:
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.scheduled_tasks import create_scheduled_tasks_router

    count = len(app.router.routes)
    app.include_router(
        create_scheduled_tasks_router(
            app.state.scheduled_task_store,
            agent_store=app.state.agent_store,
            agent_cache=app.state.factory.agent_cache,
            conversation_store=app.state.factory.conversation_store,
            permission_store=app.state.permission_store,
            auth_provider=(
                UnifiedAuthProvider(source="header") if app.state.factory.authenticated else None
            ),
        ),
        prefix="/v1",
    )
    app.router.routes[:] = app.router.routes[count:] + app.router.routes[:count]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,change",
    [
        ("generated", change)
        for change in (
            {"name": "Edited"},
            {"prompt": "Ordinary work"},
            {"rrule": "FREQ=DAILY"},
            {"timezone": "America/New_York"},
            {"agent_id": "missing"},
            {"model_override": None},
            {"reasoning_effort": None},
            {"permission_mode": None},
            {"mcp_services": []},
            {"max_cost_usd": 1},
            {"notifications": False},
            {"max_retries": 1},
            {"overlap_mode": "skip"},
            {"session_mode": "new"},
            {"session_id": None},
            {"workflow_id": None},
            {"workspace": "/tmp"},
            {"base_branch": None},
            {"host_id": "a" * 32},
            {"project_id": None},
            {"state": "active"},
            {"state": "paused"},
            "delete",
            "run-paused",
            "run-stale",
        )
    ]
    + [
        (mode, action)
        for mode in (
            "off",
            "ordinary-on",
            "ordinary-off",
            "opted-out",
            "manual",
            "scoped-agent",
            "missing-binding",
            "damaged-binding",
            "unsupported-binding",
        )
        for action in ("edit", "delete", "run")
    ]
    + [
        pytest.param(mode, {"session_mode": "new"}, id=f"{mode}-new-session")
        for mode in ("off", "opted-out")
    ]
    + [pytest.param("opted-out", {"state": "paused"}, id="opted-out-state-pause")],
)
async def test_generated_watcher_mutations_belong_to_settings(
    make: Any, db_uri: str, mode: str, change: Any
) -> None:
    """Stored ownership uses one binding read; ordinary and rollback mutations read none."""
    from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler
    from omnigent.server.scheduled.fire import ClaimedRunExecutor, FireDeps

    app, client, project, binding, task = await _manager(make)
    tasks, factory = app.state.scheduled_task_store, app.state.factory
    headers = {}
    if mode == "scoped-agent":
        from omnigent.runner.identity import (
            ORCHESTRATION_SOURCE_HEADER,
            RUNNER_TUNNEL_TOKEN_HEADER,
            token_bound_runner_id,
        )
        from omnigent.server.auth import LEVEL_OWNER

        token = "slack-watcher-scoped-agent"
        conversations = factory.conversation_store
        source = conversations.create_conversation()
        app.state.permission_store.grant(ALICE, source.id, LEVEL_OWNER)
        conversations.set_conversation_project(source.id, project)
        conversations.set_runner_id(source.id, token_bound_runner_id(token))
        headers = {
            ORCHESTRATION_SOURCE_HEADER: source.id,
            RUNNER_TUNNEL_TOKEN_HEADER: token,
        }
    if mode.startswith("ordinary"):
        task = tasks.update(task.id, prompt="Ordinary scheduled work")
    if mode == "manual":
        factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"created_manager_task_id": None},
            claim_kind=slack_link.CLAIM_KIND,
        )
    if mode == "missing-binding":
        assert slack_link.unlink(factory.beta, project, binding["id"], actor=ALICE)
    elif mode in ("damaged-binding", "unsupported-binding"):
        from tests.factory._beta_helpers import _damage

        stored = factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
        _damage(
            db_uri,
            project,
            slack_link.BINDING_KIND,
            {**stored.payload, "v": 2} if mode == "unsupported-binding" else None,
        )
    if mode in ("off", "ordinary-off"):
        _features(app, "-factory")
    if mode == "opted-out":
        factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": False})
    executor = ClaimedRunExecutor(
        FireDeps(
            scheduled_task_store=tasks,
            agent_store=app.state.agent_store,
            conversation_store=factory.conversation_store,
            permission_store=app.state.permission_store,
            host_store=app.state.host_store,
            host_registry=app.state.host_registry,
            app_state=app.state,
        )
    )
    scheduler = PersistentTaskScheduler(tasks, executor.fire, executor.recover)
    app.state.scheduled_task_dispatch_enabled = True
    app.state.scheduled_task_scheduler = scheduler
    path = f"/v1/scheduled-tasks/{task.id}"
    operation = change if isinstance(change, str) else "edit"
    if operation in ("run-paused", "run-stale"):
        factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"desired_state": "paused"}
            if operation == "run-paused"
            else {"manager_task_id": None},
            claim_kind=slack_link.CLAIM_KIND,
        )
    try:
        with recorded_statements(engines=[factory.beta._engine]) as statements:
            response = (
                await client.post(path + "/run", headers=headers)
                if operation.startswith("run")
                else await client.delete(path, headers=headers)
                if operation == "delete"
                else await client.patch(
                    path,
                    json=change if isinstance(change, dict) else {"name": "Edited"},
                    headers=headers,
                )
            )
        reads = [
            sql
            for sql in statements
            if sql.lstrip().upper().startswith("SELECT") and "beta_factory_docs" in sql
        ]
        guarded = mode in ("generated", "damaged-binding", "unsupported-binding") or (
            mode == "missing-binding" and operation == "run"
        )
        if mode == "scoped-agent":
            assert (response.status_code, len(reads)) == (403, 0), response.text
            assert tasks.get(task.id) == task
        elif guarded:
            assert response.status_code == 409, response.text
            assert response.json()["error"]["message"] == (
                "This automation is run by the project's Slack link. "
                "Use Project Settings to pause, resume, repair or unlink it."
            )
            assert tasks.get(task.id) == task
            assert (await client.get(path)).status_code == 200
        else:
            assert response.status_code == (202 if operation == "run" else 200), response.text
            if change == {"session_mode": "new"}:
                changed = tasks.get(task.id)
                assert changed.session_id is None
                assert changed.state == "active"
        expected_reads = (
            1
            if guarded or (mode == "manual" and operation == "run")
            else 2
            if mode in ("manual", "missing-binding")
            else 0
        )
        assert len(reads) == expected_reads, reads
        assert all(
            "doc_key =" in sql and "project_id =" in sql and "kind =" in sql for sql in reads
        )
        if operation == "run" and not guarded and mode != "scoped-agent":
            assert tasks.get_run(response.json()["run_id"]).status == "scheduled"
        if mode == "opted-out" and operation in ("edit", "delete"):
            factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
            listed = await client.get(_links(project))
            assert listed.json()["data"][0]["manager_state"] == "needs_repair"
            repaired = await client.post(f"{_links(project)}/{binding['id']}/repair")
            assert repaired.status_code == 200, repaired.text
    finally:
        await scheduler.stop()
        app.state.scheduled_task_scheduler = None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "repair"])
@pytest.mark.parametrize("target", ["ordinary", "another-binding"])
async def test_settings_preserves_a_watcher_repurposed_while_opted_out(
    make: Any, action: str, target: str
) -> None:
    """A stale binding cannot pause an automation the owner repurposed during rollback."""
    from omnigent.factory.beta.slack_manager import manager_configuration

    app, client, project, binding, task = await _manager(make)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": False})
    prompt = (
        "Owner's ordinary work"
        if target == "ordinary"
        else manager_configuration(project, uuid.uuid4().hex, CHANNEL)["prompt"]
    )
    edited = await client.patch(f"/v1/scheduled-tasks/{task.id}", json={"prompt": prompt})
    assert edited.status_code == 200, edited.text
    repurposed = tasks.get(task.id)
    factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    result = await client.post(f"{_links(project)}/{binding['id']}/{action}")
    assert result.status_code == 200, result.text
    assert tasks.get(task.id) == repurposed
    if action == "repair":
        assert result.json()["manager_task_id"] != task.id


@pytest.mark.asyncio
async def test_marked_fire_without_runtime_stays_inert(make: Any) -> None:
    # Missing runtime must never send a marked task through ordinary public-session creation.
    from omnigent.server.auth import RESERVED_USER_PUBLIC

    app, _client, _project_id, _binding, task = await _manager(make)
    runtime = app.state.factory
    app.state.default_public_sessions = lambda: "all"
    app.state.factory = None
    try:
        delivered, run = await _fire(app, task, runtime=runtime)
    finally:
        app.state.factory = runtime
    assert delivered == [] and run.status == "skipped"
    assert app.state.permission_store.get(RESERVED_USER_PUBLIC, task.session_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "not-opted-in"])
async def test_closed_link_routes_do_no_factory_work(make: Any, mode: str) -> None:
    # Disabled link routes must reject before any Factory or project storage access.
    app, client, project, _ = await make(
        "-factory" if mode == "off" else "factory", opted_in=mode == "off", people=True
    )
    with recorded_statements(engines=[sa.Engine]) as statements:
        for method, suffix in (
            ("POST", "/links"),
            ("GET", "/links"),
            ("DELETE", f"/links/{uuid.uuid4().hex}"),
            ("POST", f"/links/{uuid.uuid4().hex}/repair"),
            ("GET", "/audit"),
        ):
            response = await client.request(
                method,
                f"/v1/projects/{project}/slack{suffix}",
                json={"channel_id": CHANNEL} if method == "POST" else None,
            )
            assert response.status_code == 404, response.text
    assert not any(table.startswith("beta_factory_") for table in _factory_tables(statements))
    assert app.state.scheduled_task_store.list(owner_user_id=ALICE) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["damaged", "unsupported"])
async def test_unknown_binding_never_authorizes_task_retirement(
    make: Any, db_uri: str, payload: str
) -> None:
    # Corrupt or future payloads cannot authorize deleting a task named by untrusted fields.
    from omnigent.factory.beta.slack_manager import stop_deleted_project_managers
    from tests.factory._beta_helpers import _damage

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()
    runtime, tasks = app.state.factory, app.state.scheduled_task_store
    task = tasks.get(binding["manager_task_id"])
    stored = runtime.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
    _damage(
        db_uri,
        project,
        slack_link.BINDING_KIND,
        {**stored.payload, "v": 2} if payload == "unsupported" else None,
    )
    if payload == "damaged":
        path = f"{_links(project)}/{binding['id']}"
        assert (await client.delete(path, headers=BOB_HEADERS)).status_code == 404
        assert (await client.delete(path)).status_code == 200
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=ALICE)
    stop_deleted_project_managers(runtime, project)
    assert tasks.get(task.id) == task
    delivered, run = await _fire(app, task)
    assert delivered == [] and run.status == "skipped"


@pytest.mark.asyncio
async def test_settings_owns_the_watcher_lifecycle(make: Any) -> None:
    """Settings owns state and canonical rebuilding, while Automations exposes only reads."""
    from omnigent.factory.beta.slack_manager import manager_configuration

    app, client, project, binding, original = await _manager(make)
    path = f"{_links(project)}/{binding['id']}"
    assert binding["desired_state"] == "active"
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    for fingerprint in (None, "changed"):
        assert factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"manager_configuration_fingerprint": fingerprint},
            claim_kind=slack_link.CLAIM_KIND,
        )
        before = factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload
        assert (await client.get(_links(project))).json()["data"][0][
            "manager_state"
        ] == "needs_repair"
        with recorded_statements(engines=[factory.beta._engine]) as statements:
            assert factory.slack_manager_preflight(
                tasks, tasks.get(original.id), (project, binding["id"])
            )
        assert not any(
            "beta_factory_docs" in sql
            and sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
            for sql in statements
        ), statements
        assert (
            factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload == before
        )
    restored = await client.post(path + "/repair")
    assert restored.status_code == 200 and restored.json()["manager_state"] == "active"
    original = tasks.get(restored.json()["manager_task_id"])
    paused = await client.post(path + "/pause")
    assert paused.status_code == 200, paused.text
    assert paused.json()["desired_state"] == "paused"
    factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": False})
    assert (
        await client.patch(f"/v1/scheduled-tasks/{original.id}", json={"state": "active"})
    ).status_code == 200
    factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    assert (await client.get(_links(project))).json()["data"][0]["manager_state"] == "needs_repair"
    assert (await client.post(path + "/pause")).status_code == 200
    # A binding saved before desired_state existed must inherit its accepted paused task.
    from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
    from omnigent.factory.beta.kinds import DOC_KINDS

    stored = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
    legacy = dict(stored.payload)
    legacy.pop("desired_state")
    with app.state.factory.beta._engine.begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == DOC_KINDS[slack_link.BINDING_KIND].code,
                SqlBetaFactoryDoc.doc_key == binding["id"].encode(),
            )
            .values(payload=legacy)
        )
    assert (await client.get(_links(project))).json()["data"][0]["desired_state"] == "paused"
    repaired = await client.post(path + "/repair")
    assert repaired.status_code == 200, repaired.text
    task = app.state.scheduled_task_store.get(repaired.json()["manager_task_id"])
    assert task.id != original.id and task.state == "paused"
    assert task.prompt == manager_configuration(project, binding["id"], CHANNEL)["prompt"]
    assert task.rrule == manager_configuration(project, binding["id"], CHANNEL)["rrule"]
    assert app.state.scheduled_task_store.get(original.id) is None
    resumed = await client.post(path + "/resume")
    assert resumed.status_code == 200 and resumed.json()["desired_state"] == "active"
    assert app.state.scheduled_task_store.get(task.id).state == "active"
    assert (await client.put(path + "/manager", json={"task_id": task.id})).status_code == 404
    assert (await client.delete(path)).status_code == 200
    assert app.state.scheduled_task_store.get(task.id) is None and _claim(app) is None


@pytest.mark.asyncio
async def test_pause_wins_while_repair_prepares_a_replacement(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Pause accepted during external host preparation must govern the replacement too."""
    from omnigent.server.routes import _workspace_validation

    app, client, project, binding, original = await _manager(make)
    reached, release = asyncio.Event(), asyncio.Event()
    stat = _workspace_validation._ask_host_stat

    async def hold(**fields: Any) -> Any:
        reached.set()
        await asyncio.wait_for(release.wait(), 30)
        return await stat(**fields)

    monkeypatch.setattr(_workspace_validation, "_ask_host_stat", hold)
    path = f"{_links(project)}/{binding['id']}"
    repairing = asyncio.create_task(client.post(path + "/repair"))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        assert app.state.scheduled_task_store.get(original.id).state == "paused"
        paused = await client.post(path + "/pause")
        assert paused.status_code == 200, paused.text
        assert paused.json()["desired_state"] == "paused"
    finally:
        release.set()
        result = await repairing
    assert result.status_code == 200, result.text
    current = app.state.scheduled_task_store.get(result.json()["manager_task_id"])
    assert current.state == "paused" and result.json()["desired_state"] == "paused"
    assert (await client.get(_links(project))).json()["data"][0]["desired_state"] == "paused"


@pytest.mark.asyncio
async def test_provisioning_failure_and_manual_conversion_recover(make: Any) -> None:
    """A committed link and manual retirement survive failures before a replacement is created."""
    from omnigent.factory.beta.slack_manager import manager_configuration

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    tasks, factory = app.state.scheduled_task_store, app.state.factory
    with _sql_failure(tasks._engine, "INSERT INTO scheduled_tasks"):
        linked = await _link(client, project)
    assert linked.status_code == 200 and linked.json()["manager_state"] == "needs_repair"
    binding = linked.json()
    path = f"{_links(project)}/{binding['id']}"
    repaired = await client.post(path + "/repair")
    assert repaired.status_code == 200, repaired.text
    manual = tasks.get(repaired.json()["manager_task_id"])
    assert factory.beta.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {"created_manager_task_id": None},
        claim_kind=slack_link.CLAIM_KIND,
    )
    with _sql_failure(tasks._engine, "INSERT INTO scheduled_tasks"):
        with pytest.raises(sa.exc.SQLAlchemyError):
            await client.post(path + "/repair")
    pending = factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload
    assert pending["manager_pending_retirement"]["generated"] is False
    assert pending["manager_pending_retirement"]["task_id"] == manual.id
    assert tasks.get(manual.id).state == "active"
    renamed = await client.patch(
        f"/v1/scheduled-tasks/{manual.id}", json={"name": "Owner's retained manual work"}
    )
    assert renamed.status_code == 200, renamed.text
    recovered = await client.post(path + "/repair")
    assert recovered.status_code == 200, recovered.text
    current = tasks.get(recovered.json()["manager_task_id"])
    assert current.id != manual.id and current.state == "active"
    assert current.prompt == manager_configuration(project, binding["id"], CHANNEL)["prompt"]
    assert tasks.get(manual.id).prompt == manual.prompt and tasks.get(manual.id).state == "paused"
    payload = factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload
    assert (
        payload["manager_pending_retirement"] is None
        and "manual" in recovered.json()["manager_reason"]
    )
    assert tasks.get(manual.id).name == "Owner's retained manual work"
    assert (await client.delete(path)).status_code == 200
    assert _claim(app) is None
    assert tasks.get(manual.id).name == "Owner's retained manual work"
    assert tasks.get(manual.id).state == "paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_failed_unlink_holds_its_claim_until_retry(make: Any, manual: bool) -> None:
    """Cleanup failure must retain authority; legacy manual work is paused rather than deleted."""
    app, client, project, binding, task = await _manager(make)
    if manual:
        app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"created_manager_task_id": None},
            claim_kind=slack_link.CLAIM_KIND,
        )
    path = f"{_links(project)}/{binding['id']}"
    with _sql_failure(app.state.scheduled_task_store._engine, "UPDATE scheduled_tasks"):
        failed = await client.delete(path)
    assert failed.status_code == 409, failed.text
    assert _claim(app) is not None
    assert (await client.delete(path)).status_code == 200
    assert _claim(app) is None
    saved = app.state.scheduled_task_store.get(task.id)
    assert saved is not None and saved.state == "paused" if manual else saved is None


def _features(app: FastAPI, features: str) -> None:
    from omnigent.server.feature_flags import resolve_feature_flags

    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permalink, accepted",
    [
        ("https://slack.com/archives/C0FACTORY/p1700000000000100", True),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000200"
            "?thread_ts=1700000000.000100&cid=C0FACTORY&tracking=ignored",
            True,
        ),
        ("http://slack.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://example.test/archives/C0FACTORY/p1700000000000100", False),
        ("https://slack.example.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://user@slack.com/archives/C0FACTORY/p1700000000000100", False),
        ("https://slack.com:443/archives/C0FACTORY/p1700000000000100", False),
        ("https://slack.com/archives/C0FACTORY/p170000000000010", False),
        ("https://slack.com/archives/C0FACTORY", False),
        ("https://slack.com/archives/C0FACTORY/p1700000000000100#reply", False),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000100?cid=C0OTHER",
            False,
        ),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000100?thread_ts=bad",
            False,
        ),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000100"
            "?thread_ts=1700000000.000100&thread_ts=1700000000.000200",
            False,
        ),
        (
            "https://slack.com/archives/C0FACTORY/p1700000000000100?thread_ts=1700000000.00010000",
            False,
        ),
        ("https://slack.com/archives/C0UNLINKED/p1700000000000100", False),
        ("https://slack.com/archives/C0OTHER/p1700000000000100", False),
    ],
)
async def test_ticket_thread_labels_validate_both_writes_against_live_links(
    make: Any, db_uri: str, permalink: str, accepted: bool
) -> None:
    """Real create/edit routes reject forged destinations before saving a durable label."""
    _app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()["id"]
    other = await _project(client, db_uri)
    await _link(client, other, "C0OTHER")
    path = f"/v1/projects/{project}/tickets"
    existing = await client.post(path, json={"title": "Existing Slack request"})
    assert existing.is_success, existing.text
    label = {"key": "slack-thread", "value": permalink}
    for method, url, body in (
        ("POST", path, {"title": "Slack request", "labels": [label]}),
        ("PATCH", f"{path}/{existing.json()['id']}", {"add_labels": [label]}),
    ):
        response = await client.request(method, url, json=body)
        if accepted:
            assert response.is_success, response.text
            assert label in response.json()["labels"]
        else:
            assert response.status_code == 400, response.text
            assert response.json()["error"]["code"] == "invalid_input"
    if accepted:
        assert (await client.delete(f"{_links(project)}/{binding}")).is_success
        refused = await client.patch(
            f"{path}/{existing.json()['id']}", json={"add_labels": [label]}
        )
        assert refused.status_code == 400, refused.text
