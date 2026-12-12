"""Slack link, watcher and ticket-label journeys guard claims, destinations and lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import slack_link
from omnigent.factory.beta.slack_link import SlackLinkBody
from omnigent.factory.beta.store import WORKSPACE_SCOPE
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_OWNER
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
            **kwargs: Any,
        ) -> Any:
            app, client, project, session = await _base(*args, **kwargs)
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
            if kwargs.get("opted_in"):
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
CAROL = "carol@example.com"
DANA = "dana@example.com"
EVE = "eve@example.com"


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
    app: FastAPI, task: Any, *, runtime: Any = None, observed: list[Any] | None = None
) -> tuple[list[tuple[str, str]], Any]:
    from omnigent.server.scheduled.fire import FireDeps, build_on_fire
    from omnigent.server.scheduled.source_session import MANAGER_CHECKPOINT
    from tests.server.scheduled.test_fire import _drain

    state = app.state
    runtime = runtime or app.state.factory
    delivered: list[tuple[str, str]] = []

    async def dispatch(conversation: Any, effective: Any) -> None:
        delivered.append((conversation.id, effective.prompt))
        if observed is not None:
            observed.append(MANAGER_CHECKPOINT.get())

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


def test_the_saved_manager_prompt_keeps_its_exact_bytes() -> None:
    """Saved watchers must match every release, so the stored prompt text must not drift."""
    from omnigent.factory.beta.slack_manager import manager_configuration

    prompt = manager_configuration("1" * 32, "2" * 32, "C0FORWARD")["prompt"]
    assert hashlib.sha256(prompt.encode()).hexdigest() == (
        "b6ae09f4ff23272691a369381b8a35c3666483b3c8ba95780ff2a27c1530c10c"
    )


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
async def test_a_failed_marker_write_keeps_the_attached_watcher_session(
    make: Any, db_uri: str
) -> None:
    """A marker write that fails at the database keeps the committed target.

    The watcher's update has committed the prepared session; the retention
    marker is optional after it. Its failure must not discard the session or
    its owner grant, pause the watcher, or fail the link request.
    """
    from sqlalchemy import event

    from omnigent.stores.conversation_store import CONTINUED_BY_AUTOMATION_LABEL_KEY
    from omnigent.stores.permission_store.sqlalchemy_store import (
        SqlAlchemyPermissionStore,
    )

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    conversations = app.state.factory.conversation_store
    engine = conversations._conv_engine
    # The marker write only runs while retention coordination is on; a wired
    # deployment's gate evaluates the live flag, and this test turns it on.
    conversations.idle_archive_gate = lambda: True
    marker_writes = {"count": 0}

    def fail_marker_insert(
        _conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any
    ) -> None:
        if CONTINUED_BY_AUTOMATION_LABEL_KEY in str(parameters):
            marker_writes["count"] += 1
            raise RuntimeError("marker storage unavailable")

    assert engine is not None
    event.listen(engine, "before_cursor_execute", fail_marker_insert)
    try:
        linked = await _link(client, project)
    finally:
        event.remove(engine, "before_cursor_execute", fail_marker_insert)
    assert linked.status_code == 200, linked.text
    # The marker write really reached the database, and really failed there.
    assert marker_writes["count"] >= 1

    # The committed target survives: the conversation exists, the owner grant
    # stands, and the watcher is active — only the marker is missing.
    task = app.state.scheduled_task_store.get(linked.json()["manager_task_id"])
    assert task is not None and task.session_id is not None
    assert task.state == "active"
    target = conversations.get_conversation(task.session_id)
    assert target is not None and not target.archived
    permissions = SqlAlchemyPermissionStore(db_uri)
    grant = permissions.get(app.state.factory.project(project).user_id or "local", task.session_id)
    assert grant is not None and grant.level >= LEVEL_OWNER
    assert CONTINUED_BY_AUTOMATION_LABEL_KEY not in target.labels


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
async def test_pilot_hook_refuses_new_shares_and_links_for_its_owner_but_keeps_existing_ones(
    make: Any, db_uri: str
) -> None:
    """Bob's pilot seat ends: his new shares and links are refused, including a Manager's
    share on his project, while his existing share and link still list and revoke."""
    pilot = {ALICE, BOB}
    app, alice, alice_project, _ = await make("factory", opted_in=True, people=True)
    app.state.factory_sharing_allowed = lambda owner_id: owner_id in pilot
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=BOB_HEADERS
    ) as bob:
        bob_project = (await bob.post("/v1/projects", json={"name": "Bob board"})).json()["id"]
        SqlAlchemyFactorySettingsStore(db_uri).update(
            bob_project, actor_user_id=BOB, changes={"enabled": True}
        )
        bob_shares = f"/v1/projects/{bob_project}/factory/shares"
        bob_links = _links(bob_project)
        # While Bob is in the pilot, his share, a Manager's share and his link all succeed.
        assert (
            await bob.put(f"{bob_shares}/{CAROL}", json={"level": "viewer"})
        ).status_code == 200
        assert (
            await bob.put(f"{bob_shares}/{ALICE}", json={"level": "manager"})
        ).status_code == 200
        linked = await bob.post(bob_links, json={"channel_id": "C0BOB"})
        assert linked.status_code == 200, linked.text
        link_id = linked.json()["id"]
        # The owner's own pilot project is allowed too.
        assert (
            await alice.put(
                f"/v1/projects/{alice_project}/factory/shares/{BOB}", json={"level": "viewer"}
            )
        ).status_code == 200
        assert (
            await alice.post(_links(alice_project), json={"channel_id": "C0ALICE"})
        ).status_code == 200
        # A Manager may share Bob's project while he is in the pilot.
        assert (
            await alice.put(f"{bob_shares}/{EVE}", json={"level": "viewer"})
        ).status_code == 200

        pilot.discard(BOB)
        # Bob's new share and link are refused, and so is Alice's Manager share on his project.
        assert (await bob.put(f"{bob_shares}/{DANA}", json={"level": "viewer"})).status_code == 403
        assert (await bob.post(bob_links, json={"channel_id": "C0NEW"})).status_code == 403
        # Retrying a link that already exists returns it, not a refusal.
        retried = await bob.post(bob_links, json={"channel_id": "C0BOB"})
        assert retried.status_code == 200 and retried.json()["id"] == link_id
        assert (
            await alice.put(f"{bob_shares}/{DANA}", json={"level": "viewer"})
        ).status_code == 403
        assert _claim(app, "C0NEW") is None

        # Existing grants and links still read, list and revoke, and stay listed as Bob's.
        carol = {"X-Forwarded-Email": CAROL}
        shared = (await bob.get("/v1/factory/shared-with-me", headers=carol)).json()["data"]
        assert [project["id"] for project in shared] == [bob_project]
        listed = (await bob.get(bob_shares)).json()["data"]
        assert CAROL in {grant["user_id"] for grant in listed}
        assert [link["id"] for link in (await bob.get(bob_links)).json()["data"]] == [link_id]
        assert (await bob.post(f"{bob_links}/{link_id}/pause")).status_code == 200
        assert (await bob.post(f"{bob_links}/{link_id}/resume")).status_code == 200
        assert (await bob.delete(f"{bob_shares}/{CAROL}")).status_code == 204
        assert (await bob.delete(f"{bob_links}/{link_id}")).json()["deleted"] is True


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
            "scoped-agent",
            "missing-binding",
            "damaged-binding",
            "unsupported-binding",
        )
        for action in ("edit", "delete", "run")
    ]
    + [pytest.param("off", {"session_mode": "new"}, id="off-new-session")],
)
async def test_generated_watcher_mutations_belong_to_settings(
    make: Any, db_uri: str, mode: str, change: Any
) -> None:
    """Stored ownership uses one binding read, also while opted out; Factory-off reads none."""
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
        guarded = mode in ("generated", "opted-out", "damaged-binding", "unsupported-binding") or (
            mode == "missing-binding" and operation == "run"
        )
        if mode == "scoped-agent":
            # The watcher's continuation is unfiled, so a project agent sees it as missing.
            assert (response.status_code, len(reads)) == (404, 0), response.text
            assert tasks.get(task.id) == task
        elif guarded:
            assert response.status_code == 409, response.text
            assert response.json()["error"]["message"] == (
                "This automation is run by the project's Slack link. "
                "Use Connections to pause, resume, repair or unlink it."
            )
            assert tasks.get(task.id) == task
            assert (await client.get(path)).status_code == 200
        else:
            assert response.status_code == (202 if operation == "run" else 200), response.text
            if change == {"session_mode": "new"}:
                changed = tasks.get(task.id)
                assert changed.session_id is None
                assert changed.state == "active"
        # An opted-out project refuses Run before reading its binding.
        expected_reads = (
            0
            if mode == "opted-out" and operation == "run"
            else 1
            if guarded
            else 2
            if mode == "missing-binding"
            else 0
        )
        assert len(reads) == expected_reads, reads
        assert all(
            "doc_key =" in sql and "project_id =" in sql and "kind =" in sql for sql in reads
        )
        if operation == "run" and not guarded and mode != "scoped-agent":
            assert tasks.get_run(response.json()["run_id"]).status == "scheduled"
        if mode == "opted-out":
            factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
            listed = await client.get(_links(project))
            assert listed.json()["data"][0]["manager_state"] == "active"
    finally:
        await scheduler.stop()
        app.state.scheduled_task_scheduler = None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "repair"])
@pytest.mark.parametrize("target", ["ordinary", "another-binding"])
async def test_settings_preserves_a_watcher_repurposed_while_factory_is_off(
    make: Any, action: str, target: str
) -> None:
    """A stale binding leaves an automation repurposed during rollback alone."""
    from omnigent.factory.beta.slack_manager import manager_configuration

    app, client, project, binding, task = await _manager(make)
    tasks = app.state.scheduled_task_store
    _features(app, "-factory")
    prompt = (
        "Owner's ordinary work"
        if target == "ordinary"
        else manager_configuration(project, uuid.uuid4().hex, CHANNEL)["prompt"]
    )
    edited = await client.patch(f"/v1/scheduled-tasks/{task.id}", json={"prompt": prompt})
    assert edited.status_code == 200, edited.text
    repurposed = tasks.get(task.id)
    _features(app, "factory")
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
            ("POST", f"/links/{uuid.uuid4().hex}/pause"),
            ("POST", f"/links/{uuid.uuid4().hex}/resume"),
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
    paused = await client.post(path + "/pause")
    assert paused.status_code == 200, paused.text
    assert paused.json()["desired_state"] == "paused"
    assert (await client.get(_links(project))).json()["data"][0]["manager_state"] == "paused"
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
async def test_resume_after_repair_convergence_is_applied_after_lease_release(make: Any) -> None:
    """A Resume accepted after Repair's last state snapshot must not strand a paused watcher."""
    import threading

    from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, open_envelope

    app, client, project, binding, _ = await _manager(make)
    path = f"{_links(project)}/{binding['id']}"
    assert (await client.post(path + "/pause")).status_code == 200
    engine = app.state.factory.beta._engine
    reached, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def observe_audit(
        conn: Any, _cursor: Any, sql: str, _params: Any, context: Any, *_: Any
    ) -> None:
        if "INSERT INTO beta_factory_events" not in sql:
            return
        for row in context.compiled_parameters:
            event = open_envelope(row["payload"], domain=FACTORY_ENVELOPE_DOMAIN)
            if event.get("action") == "manager_created":
                conn.info["hold_repair_release"] = True

    def after_commit(_connection: Any, connection_record: Any) -> None:
        if connection_record.info.pop("hold_repair_release", False):
            # The audit commits after convergence, but before Repair releases its marker.
            loop.call_soon_threadsafe(reached.set)
            assert release.wait(30), "Resume did not finish while Repair held its marker"

    sa.event.listen(engine.pool, "checkin", after_commit)
    try:
        with _sql_hook(engine, observe_audit):
            repairing = asyncio.create_task(client.post(path + "/repair"))
            try:
                await asyncio.wait_for(reached.wait(), 30)
                current = app.state.factory.beta.get_doc(
                    project, slack_link.BINDING_KIND, binding["id"]
                )
                task_id = current.payload["manager_task_id"]
                assert current.payload["manager_operation"] is not None
                assert app.state.scheduled_task_store.get(task_id).state == "paused"
                resumed = await client.post(path + "/resume")
                assert resumed.status_code == 200, resumed.text
                assert resumed.json()["desired_state"] == "active"
                assert app.state.scheduled_task_store.get(task_id).state == "paused"
            finally:
                release.set()
                repaired = await repairing
    finally:
        sa.event.remove(engine.pool, "checkin", after_commit)
    assert repaired.status_code == 200, repaired.text
    current = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
    assert current.payload["manager_operation"] is None
    assert current.payload["desired_state"] == "active"
    assert app.state.scheduled_task_store.get(task_id).state == "active"


@pytest.mark.asyncio
async def test_provisioning_failure_and_interrupted_repair_recover(make: Any) -> None:
    """A committed link and a displaced watcher's retirement survive failures before a
    replacement is created; the displaced watcher stays managed until it is retired."""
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
    displaced = tasks.get(repaired.json()["manager_task_id"])
    with _sql_failure(tasks._engine, "INSERT INTO scheduled_tasks"):
        with pytest.raises(sa.exc.SQLAlchemyError):
            await client.post(path + "/repair")
    pending = factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload
    assert pending["manager_pending_retirement"] == {"v": 1, "task_id": displaced.id}
    listed = (await client.get(_links(project))).json()["data"][0]
    assert listed["retiring_manager_task_id"] == displaced.id
    for refused in (
        await client.patch(f"/v1/scheduled-tasks/{displaced.id}", json={"name": "Edited"}),
        await client.delete(f"/v1/scheduled-tasks/{displaced.id}"),
    ):
        assert refused.status_code == 409, refused.text
    assert tasks.get(displaced.id) == displaced
    recovered = await client.post(path + "/repair")
    assert recovered.status_code == 200, recovered.text
    current = tasks.get(recovered.json()["manager_task_id"])
    assert current.id != displaced.id and current.state == "active"
    assert current.prompt == manager_configuration(project, binding["id"], CHANNEL)["prompt"]
    assert tasks.get(displaced.id) is None
    payload = factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload
    assert payload["manager_pending_retirement"] is None
    assert "retiring_manager_task_id" not in recovered.json()
    assert (await client.delete(path)).status_code == 200
    assert _claim(app) is None and tasks.get(current.id) is None


@pytest.mark.asyncio
async def test_link_resends_to_the_lead_replica_without_repair(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Lead on another replica gets one watcher from the client's resend; a client that
    doesn't resend, and an offline Lead, still get the saved link."""
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
    from omnigent.server.routes import _host_launch
    from omnigent.session_host import SessionRoutingTransport
    from tests.server.scheduled.test_fire import FakeHostRegistry

    app, _, project, _ = await make("factory", opted_in=True, people=True)
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    host_id = factory.live_router_session(factory.project(project)).host_id
    holder = app.state.host_registry
    elsewhere = FakeHostRegistry(holder.online - {host_id})
    replicas: list[str] = []

    async def ingress(scope: dict[str, Any], receive: Any, send: Any) -> None:
        # Host-sharded ingress: only the host's key reaches replica B, which holds its tunnel.
        keyed = (OMNIGENT_SLICE_KEY_HEADER.lower().encode(), host_id.encode()) in scope["headers"]
        if keyed and replicas == ["A"]:
            assert _claim(app) is None
        registry = holder if keyed else elsewhere
        app.state.host_registry = app.state.runner_router._host_registry = registry
        replicas.append("B" if keyed else "A")
        await app(scope, receive, send)

    def client(transport: httpx.AsyncBaseTransport) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"X-Forwarded-Email": ALICE}
        )

    async with (
        client(SessionRoutingTransport(transport=httpx.ASGITransport(app=ingress))) as routed,
        client(httpx.ASGITransport(app=ingress)) as legacy,
    ):
        linked = await _link(routed, project)
        assert linked.status_code == 200, linked.text
        assert replicas == ["A", "B"] and linked.json()["manager_state"] == "active"
        watcher = linked.json()["manager_task_id"]
        # A repeated Link lands anywhere and keeps the one link and its watcher.
        assert (await _link(routed, project)).json() == linked.json()
        assert replicas == ["A", "B", "A"]
        bindings = factory.beta.list_docs(project, slack_link.BINDING_KIND).items
        assert [doc.key for doc in bindings] == [linked.json()["id"]]
        assert [task.id for task in tasks.list(owner_user_id=ALICE)] == [watcher]

        old = await _link(legacy, project, "C0LEGACY")
        app.state.host_store.set_offline(host_id)
        offline = await _link(routed, project, "C0OFFLINE")
    for saved, channel, reason in (
        (old, "C0LEGACY", "The Lead's host is connected to another replica"),
        (offline, "C0OFFLINE", "The Lead's host is offline; reconnect it and try again"),
    ):
        assert saved.status_code == 200, saved.text
        assert (saved.json()["manager_state"], saved.json()["manager_reason"]) == (
            "needs_repair",
            reason,
        )
        assert _claim(app, channel) is not None
    assert replicas == ["A", "B", "A", "A", "A"]
    assert [task.id for task in tasks.list(owner_user_id=ALICE)] == [watcher]


@pytest.mark.asyncio
async def test_failed_unlink_holds_its_claim_until_retry(make: Any) -> None:
    """Cleanup failure must retain the claim and polling hold until a retry retires the watcher."""
    app, client, project, binding, task = await _manager(make)
    path = f"{_links(project)}/{binding['id']}"
    with _sql_failure(app.state.scheduled_task_store._engine, "UPDATE scheduled_tasks"):
        failed = await client.delete(path)
    assert failed.status_code == 409, failed.text
    assert _claim(app) is not None
    assert (await client.delete(path)).status_code == 200
    assert _claim(app) is None
    assert app.state.scheduled_task_store.get(task.id) is None


def _features(app: FastAPI, features: str) -> None:
    from omnigent.server.feature_flags import resolve_feature_flags

    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permalink, accepted",
    [
        ("https://slack.com/archives/C0FACTORY/p1700000000000100", True),
        ("https://slack.example.com/archives/C0FACTORY/p1700000000000100", False),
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


# ── Lazy Repair: the replacement is prepared off the pointer, then swapped in ─────────

LAZY_FEATURES = "factory,factory_slack_manager_lazy_start"


def _hold_repair_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event]:
    """Park a Repair inside the replacement's host preparation until the test releases it."""
    from omnigent.server.routes import _workspace_validation

    reached, release = asyncio.Event(), asyncio.Event()
    stat = _workspace_validation._ask_host_stat

    async def hold(**fields: Any) -> Any:
        reached.set()
        await asyncio.wait_for(release.wait(), 30)
        return await stat(**fields)

    monkeypatch.setattr(_workspace_validation, "_ask_host_stat", hold)
    return reached, release


def _ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed_checkpoint(app: FastAPI, session_id: str, checked_through: str) -> None:
    from omnigent.entities import MessageData, NewConversationItem

    text = f"Forwarded the thread.\n\nCHECKED_THROUGH: {checked_through}"
    app.state.factory.conversation_store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="turn",
                data=MessageData(
                    role="assistant",
                    agent="manager",
                    content=[{"type": "output_text", "text": text}],
                ),
            )
        ],
    )


def _stored_binding(app: FastAPI, project: str, binding_id: str) -> dict[str, Any]:
    return app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding_id).payload


@pytest.mark.asyncio
async def test_lazy_repair_keeps_the_working_watcher_until_the_swap(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the replacement prepares, the working watcher still holds the binding and session."""
    app, client, project, binding, original = await _manager(make)
    _features(app, LAZY_FEATURES)
    reached, release = _hold_repair_preparation(monkeypatch)
    path = f"{_links(project)}/{binding['id']}"
    repairing = asyncio.create_task(client.post(path + "/repair"))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        during = app.state.scheduled_task_store.get(original.id)
        assert during.state == "active" and during.session_id == original.session_id
    finally:
        release.set()
        result = await repairing
    assert result.status_code == 200, result.text
    assert result.json()["manager_task_id"] != original.id
    assert app.state.scheduled_task_store.get(original.id) is None


@pytest.mark.asyncio
async def test_lazy_repair_carries_the_checkpoint_into_the_replacement_run(make: Any) -> None:
    """The replaced manager's CHECKED_THROUGH is stored, and the first run names it."""
    app, client, project, binding, original = await _manager(make)
    checked = _ago(2)
    _seed_checkpoint(app, original.session_id, checked)
    _features(app, LAZY_FEATURES)
    result = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert result.status_code == 200, result.text
    assert _stored_binding(app, project, binding["id"])["slack_checked_through"] == checked
    assert result.json()["manager_residual"].startswith("Deliveries the replaced manager")
    replacement = app.state.scheduled_task_store.get(result.json()["manager_task_id"])
    assert f"CHECKED_THROUGH: {checked}" not in replacement.prompt
    observed: list[Any] = []
    await _fire(app, replacement, observed=observed)
    await _fire(app, replacement, observed=observed)
    # The note is carried once; later runs name no checkpoint, and the stored cursor stays.
    assert observed == [checked, None]
    assert _stored_binding(app, project, binding["id"])["slack_checked_through"] == checked


@pytest.mark.asyncio
async def test_a_skipped_first_fire_keeps_the_checkpoint_for_the_next_run(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first run skipped before its prompt was accepted still names the checkpoint next time."""
    from omnigent.server.scheduled import fire as fire_mod

    app, client, project, binding, original = await _manager(make)
    checked = _ago(2)
    _seed_checkpoint(app, original.session_id, checked)
    _features(app, LAZY_FEATURES)
    result = await client.post(f"{_links(project)}/{binding['id']}/repair")
    replacement = app.state.scheduled_task_store.get(result.json()["manager_task_id"])
    reconnect = fire_mod._await_host_reconnect

    async def host_offline(*_args: Any, **_kwargs: Any) -> None:
        raise fire_mod._CannotLaunchScheduledFire(
            "The Lead's host is offline", error_code="host_offline", status="skipped"
        )

    monkeypatch.setattr(fire_mod, "_await_host_reconnect", host_offline)
    observed: list[Any] = []
    delivered, run = await _fire(app, replacement, observed=observed)
    assert delivered == [] and run.status == "skipped"
    monkeypatch.setattr(fire_mod, "_await_host_reconnect", reconnect)
    await _fire(app, replacement, observed=observed)
    statuses = [run.status for run in app.state.scheduled_task_store.list_runs(replacement.id)[0]]
    assert sorted(statuses) == ["skipped", "succeeded"]
    assert observed == [checked]
    await _fire(app, replacement, observed=observed)
    assert observed == [checked, None]


@pytest.mark.asyncio
async def test_a_failed_lazy_attach_leaves_the_working_watcher_and_no_replacement(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attach that fails after the session exists discards the session and the replacement."""
    from omnigent.factory.beta import slack_manager
    from omnigent.factory.slack_trigger import factory_target

    app, client, project, binding, original = await _manager(make)
    _features(app, LAZY_FEATURES)
    attached: list[str] = []
    real_prepare = slack_manager._prepare_manager_session

    def prepare_then_record(factory: Any, task: Any, target: Any) -> Any:
        prepared = real_prepare(factory, task, target)
        attached.append(prepared.session_id)
        return prepared

    def attach_fails(factory: Any, project_id: str, binding_id: str, operation: Any) -> None:
        raise OmnigentError("The Lead's host went away", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(slack_manager, "_prepare_manager_session", prepare_then_record)
    monkeypatch.setattr(slack_manager, "_require_repair_operation", attach_fails)
    result = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert result.status_code != 200, result.text
    tasks = app.state.scheduled_task_store
    assert tasks.get(original.id).state == "active"
    stored = _stored_binding(app, project, binding["id"])
    assert stored["manager_task_id"] == original.id
    assert stored.get("manager_candidate_task_id") is None
    managers = [
        task
        for task in tasks.list(owner_user_id=ALICE)
        if factory_target(task.prompt) == (project, binding["id"])
    ]
    assert [task.id for task in managers] == [original.id]
    assert [app.state.factory.conversation_store.get_conversation(sid) for sid in attached] == [
        None
    ]


@pytest.mark.asyncio
async def test_pause_during_a_lazy_repair_governs_the_replacement(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Pause accepted while the replacement prepares leaves the swapped-in watcher paused."""
    app, client, project, binding, _original = await _manager(make)
    _features(app, LAZY_FEATURES)
    reached, release = _hold_repair_preparation(monkeypatch)
    path = f"{_links(project)}/{binding['id']}"
    repairing = asyncio.create_task(client.post(path + "/repair"))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        paused = await client.post(path + "/pause")
        assert paused.status_code == 200, paused.text
    finally:
        release.set()
        result = await repairing
    assert result.status_code == 200, result.text
    current = app.state.scheduled_task_store.get(result.json()["manager_task_id"])
    assert current.state == "paused" and result.json()["desired_state"] == "paused"


@pytest.mark.asyncio
async def test_unlink_during_a_lazy_repair_is_refused_and_leaves_no_orphan(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlink cannot take the repair's claim; the swapped-in watcher stays the link's manager."""
    app, client, project, binding, _original = await _manager(make)
    _features(app, LAZY_FEATURES)
    reached, release = _hold_repair_preparation(monkeypatch)
    path = f"{_links(project)}/{binding['id']}"
    repairing = asyncio.create_task(client.post(path + "/repair"))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        removed = await asyncio.wait_for(client.delete(path), 10)
        assert removed.status_code == 409, removed.text
    finally:
        release.set()
        result = await repairing
    assert result.status_code == 200, result.text
    assert (
        _stored_binding(app, project, binding["id"])["manager_task_id"]
        == result.json()["manager_task_id"]
    )


@pytest.mark.asyncio
async def test_flag_off_repair_keeps_the_binding_checkpoint_and_replaces_as_before(
    make: Any,
) -> None:
    """Mixed versions: an eager Repair keeps a checkpoint a newer replica wrote."""
    app, client, project, binding, original = await _manager(make)
    checked = _ago(2)
    _seed_checkpoint(app, original.session_id, checked)
    _features(app, LAZY_FEATURES)
    assert (await client.post(f"{_links(project)}/{binding['id']}/repair")).status_code == 200
    _features(app, "factory")
    result = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert result.status_code == 200, result.text
    assert _stored_binding(app, project, binding["id"])["slack_checked_through"] == checked
    assert "manager_residual" not in result.json()
    assert app.state.scheduled_task_store.get(result.json()["manager_task_id"]).state == "active"


@pytest.mark.parametrize(
    ("claimed", "stored", "expected"),
    [
        ("{one_hour_ago}", None, "{one_hour_ago}"),
        ("{one_hour_ahead}", None, None),
        ("{three_hours_ago}", "{one_hour_ago}", "{one_hour_ago}"),
        ("2026-12-11 10:00:00", None, None),
    ],
)
def test_the_carried_checkpoint_is_bounded_and_strict(
    claimed: str, stored: str | None, expected: str | None
) -> None:
    """The agent wrote the checkpoint, so keep only a strict, not-future, non-regressing value."""
    from omnigent.factory.beta.slack_manager import carried_checkpoint

    now = datetime.now(UTC)
    values = {
        "one_hour_ago": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "one_hour_ahead": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "three_hours_ago": (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    text = f"Done.\n\nCHECKED_THROUGH: {claimed.format(**values)}"
    from omnigent.entities import MessageData

    message = MessageData(
        role="assistant", agent="manager", content=[{"type": "output_text", "text": text}]
    )
    page = SimpleNamespace(data=[SimpleNamespace(data=message)])
    factory = SimpleNamespace(
        conversation_store=SimpleNamespace(list_items=lambda *_a, **_k: page)
    )
    previous = SimpleNamespace(session_id="conv_previous")
    stored_value = stored.format(**values) if stored else None
    expected_value = expected.format(**values) if expected else None
    assert carried_checkpoint(factory, previous, stored_value, now) == expected_value


@pytest.mark.asyncio
async def test_flag_off_a_manager_run_names_no_checkpoint() -> None:
    """With the lazy-start flag off, a run names no checkpoint even if its binding carries one."""
    from omnigent.factory.beta.slack_manager import (
        CHECKPOINT_FIELD,
        CHECKPOINT_TASK_FIELD,
        manager_configuration,
    )
    from omnigent.factory.slack_manager_fire import publish_manager_checkpoint
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.scheduled.source_session import (
        MANAGER_CHECKPOINT,
        MANAGER_CHECKPOINT_CLAIM,
    )

    prompt = manager_configuration("1" * 32, "2" * 32, CHANNEL)["prompt"]
    task = SimpleNamespace(id="task_replacement", prompt=prompt)
    payload = {CHECKPOINT_FIELD: _ago(2), CHECKPOINT_TASK_FIELD: task.id}
    app_state = SimpleNamespace(
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    )
    publish_manager_checkpoint(app_state, task, payload)
    assert MANAGER_CHECKPOINT.get() is None and MANAGER_CHECKPOINT_CLAIM.get() is None


@pytest.mark.asyncio
async def test_unlink_removes_a_replacement_a_crash_left_before_its_swap(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash before the swap leaves a replacement behind; Unlink sweeps it."""
    from omnigent.factory.beta import slack_manager

    app, client, project, binding, original = await _manager(make)
    _features(app, LAZY_FEATURES)
    attached: list[str] = []
    real_prepare = slack_manager._prepare_manager_session

    def prepare_then_record(factory: Any, task: Any, target: Any) -> Any:
        prepared = real_prepare(factory, task, target)
        attached.append(prepared.session_id)
        return prepared

    def crash(factory: Any, project_id: str, binding_id: str, operation: Any) -> None:
        raise OmnigentError("The process stopped", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(slack_manager, "_prepare_manager_session", prepare_then_record)
    monkeypatch.setattr(slack_manager, "_require_repair_operation", crash)
    # A crash runs no cleanup, so the replacement is left behind.
    monkeypatch.setattr(slack_manager, "_discard_candidate", lambda *_args, **_kwargs: None)
    path = f"{_links(project)}/{binding['id']}"
    assert (await client.post(path + "/repair")).status_code != 200
    monkeypatch.undo()
    candidate_id = _stored_binding(app, project, binding["id"])["manager_candidate_task_id"]
    tasks = app.state.scheduled_task_store
    assert candidate_id is not None and tasks.get(candidate_id) is not None
    assert tasks.get(original.id).state == "active"

    removed = await client.delete(path)
    assert removed.status_code == 200, removed.text
    assert tasks.get(candidate_id) is None
    assert app.state.factory.conversation_store.get_conversation(attached[0]) is None
    assert tasks.get(original.id) is None


@pytest.mark.asyncio
async def test_a_failed_candidate_cleanup_is_logged_and_its_pointer_kept(
    make: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed cleanup logs its ids and keeps the pointer, so the next Unlink retries it."""
    from omnigent.factory.beta import slack_manager

    app, client, project, binding, _original = await _manager(make)
    _features(app, LAZY_FEATURES)
    tasks = app.state.scheduled_task_store
    real_delete = tasks.delete

    def crash(factory: Any, project_id: str, binding_id: str, operation: Any) -> None:
        raise OmnigentError("The process stopped", code=ErrorCode.CONFLICT)

    def broken_delete(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("the store is unreachable")

    monkeypatch.setattr(slack_manager, "_require_repair_operation", crash)
    monkeypatch.setattr(tasks, "delete", broken_delete)
    with caplog.at_level("WARNING", logger=slack_manager.__name__):
        result = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert result.status_code != 200
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "could not delete the watcher" in message and binding["id"] in message
        for message in messages
    ), messages
    candidate_id = _stored_binding(app, project, binding["id"])["manager_candidate_task_id"]
    assert candidate_id is not None and tasks.get(candidate_id) is not None

    monkeypatch.setattr(tasks, "delete", real_delete)
    removed = await client.delete(f"{_links(project)}/{binding['id']}")
    assert removed.status_code == 200, removed.text
    assert tasks.get(candidate_id) is None


@pytest.mark.asyncio
async def test_a_replacement_cannot_be_deleted_as_an_ordinary_task_during_its_preparation(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watcher being prepared is changed only by Repair, so the owner's delete is refused."""
    app, client, project, binding, _original = await _manager(make)
    _features(app, LAZY_FEATURES)
    reached, release = _hold_repair_preparation(monkeypatch)
    path = f"{_links(project)}/{binding['id']}"
    repairing = asyncio.create_task(client.post(path + "/repair"))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        candidate_id = _stored_binding(app, project, binding["id"])["manager_candidate_task_id"]
        refused = await client.delete(f"/v1/scheduled-tasks/{candidate_id}")
        assert refused.status_code >= 400, refused.text
    finally:
        release.set()
        result = await repairing
    assert result.status_code == 200, result.text
    assert result.json()["manager_task_id"] == candidate_id
    assert app.state.scheduled_task_store.get(candidate_id) is not None


@pytest.mark.asyncio
async def test_a_replacement_removed_mid_preparation_is_never_swapped_in(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A watcher that vanishes before the swap fails Repair; the link keeps its own watcher."""
    app, client, project, binding, original = await _manager(make)
    _features(app, LAZY_FEATURES)
    reached, release = _hold_repair_preparation(monkeypatch)
    path = f"{_links(project)}/{binding['id']}"
    tasks = app.state.scheduled_task_store
    repairing = asyncio.create_task(client.post(path + "/repair"))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        candidate_id = _stored_binding(app, project, binding["id"])["manager_candidate_task_id"]
        tasks.delete(candidate_id)
    finally:
        release.set()
        result = await repairing
    assert result.status_code != 200, result.text
    stored = _stored_binding(app, project, binding["id"])
    assert stored["manager_task_id"] == original.id
    assert stored.get("manager_candidate_task_id") is None
    assert tasks.get(original.id).state == "active"


@pytest.mark.asyncio
async def test_unlink_leaves_a_leftover_replacement_that_was_repurposed(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leftover that stopped being a replacement is not discarded by Unlink."""
    from omnigent.factory.beta import slack_manager

    app, client, project, binding, _original = await _manager(make)
    _features(app, LAZY_FEATURES)
    attached: list[str] = []
    real_prepare = slack_manager._prepare_manager_session

    def prepare_then_record(factory: Any, task: Any, target: Any) -> Any:
        prepared = real_prepare(factory, task, target)
        attached.append(prepared.session_id)
        return prepared

    def crash(factory: Any, project_id: str, binding_id: str, operation: Any) -> None:
        raise OmnigentError("The process stopped", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(slack_manager, "_prepare_manager_session", prepare_then_record)
    monkeypatch.setattr(slack_manager, "_require_repair_operation", crash)
    monkeypatch.setattr(slack_manager, "_discard_candidate", lambda *_a, **_k: None)
    path = f"{_links(project)}/{binding['id']}"
    assert (await client.post(path + "/repair")).status_code != 200
    monkeypatch.undo()
    candidate_id = _stored_binding(app, project, binding["id"])["manager_candidate_task_id"]
    tasks = app.state.scheduled_task_store
    # An ordinary automation now, e.g. after a replica that predates the guard edited it.
    tasks.update(candidate_id, prompt="Owner's ordinary work")

    removed = await client.delete(path)
    assert removed.status_code == 200, removed.text
    assert tasks.get(candidate_id).prompt == "Owner's ordinary work"
    assert app.state.factory.conversation_store.get_conversation(attached[0]) is not None
