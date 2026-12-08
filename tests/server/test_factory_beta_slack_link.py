"""The Factory beta Slack link: the owner's link routes, the channel claim and the audit."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import SqlHost
from omnigent.db.utils import now_epoch
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import kinds, slack_link
from omnigent.factory.beta.slack_link import SlackLinkBody
from omnigent.factory.beta.store import WORKSPACE_SCOPE, SqlAlchemyBetaFactoryStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import seed_legacy_manager_grant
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


def _worktree_reply(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, host_id: str, reply: Any
) -> Any:
    connection = SimpleNamespace(
        host_id=host_id,
        registered_with_managed_token=False,
        hello=SimpleNamespace(capabilities=[]),
        pending_create_worktrees={},
    )
    registry = app.state.host_registry
    monkeypatch.setattr(registry, "get", lambda host: connection if host == host_id else None)

    def send(conn: Any, frame: str) -> None:
        request = json.loads(frame)
        assert request["kind"] == "host.create_worktree"
        future = conn.pending_create_worktrees[request["request_id"]]
        result = reply(request)
        if isinstance(result, Exception):
            future.set_exception(result)
        else:
            future.set_result(result)

    monkeypatch.setattr(registry, "send_text", send, raising=False)
    return connection


async def _edit(client: httpx.AsyncClient, task_id: str, fields: dict[str, Any]) -> httpx.Response:
    return await client.patch(f"/v1/scheduled-tasks/{task_id}", json=fields)


async def _repair(client: httpx.AsyncClient, project: str, binding_id: str) -> httpx.Response:
    return await client.post(f"{_links(project)}/{binding_id}/repair")


def _owner_session_grants(app: FastAPI) -> set[str]:
    return {grant.conversation_id for grant in app.state.permission_store.list_for_user(ALICE)}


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


def _session_ids(runtime: Any) -> set[str]:
    return {row.id for row in runtime.conversation_store.list_conversations(limit=100).data}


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
    "change",
    [
        "rollback-pause",
        "retargeted",
        "retargeted-associate",
        "retirement-takeover",
        "delete-takeover",
        "edit-before-retire",
        "preflight",
        "bookkeeping-auto",
        "bookkeeping-manual",
    ],
)
async def test_unlink_preserves_accepted_manager_changes(make: Any, change: str) -> None:
    """Unlink must not reactivate, delete or retire configuration accepted from the owner."""

    from omnigent.factory.beta.slack_manager import manager_configuration

    clock = [float(now_epoch())]
    app, client, project, _ = await make("factory", opted_in=True, people=True, clock=clock)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    path = f"{_links(project)}/{binding['id']}"
    if change == "bookkeeping-manual":
        assert app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"created_manager_task_id": None},
            claim_kind=slack_link.CLAIM_KIND,
        )
    if change in ("retargeted", "retargeted-associate"):
        other = (await client.post(_links(project), json={"channel_id": "C0OTHER"})).json()
        updated = await _edit(
            client,
            task_id,
            {"prompt": manager_configuration(project, other["id"], "C0OTHER")["prompt"]},
        )
        assert updated.status_code == 200, updated.text
        associated = await client.put(
            f"{_links(project)}/{other['id']}/manager", json={"task_id": task_id}
        )
        assert associated.status_code == 200, associated.text
        winner = tasks.get(task_id)
        if change == "retargeted-associate":
            candidate = (await _link(client, project, "C0THIRD")).json()
            replacement_id = candidate["manager_task_id"]
            edited = await _edit(
                client,
                replacement_id,
                {"prompt": manager_configuration(project, binding["id"], CHANNEL)["prompt"]},
            )
            assert edited.status_code == 200, edited.text
        # Real legacy scheduling must survive cleanup of a stale reference to another link.
        from omnigent.server.scheduled.scheduler import ScheduledTaskScheduler

        async def poll(_workspace: int, _task_id: str) -> bool:
            return True

        scheduler = ScheduledTaskScheduler(tasks, poll)
        app.state.scheduled_task_scheduler = scheduler
        app.state.scheduled_task_dispatch_enabled = False
        scheduler.update(winner)
        try:
            result = await (
                client.delete(path)
                if change == "retargeted"
                else client.put(f"{path}/manager", json={"task_id": replacement_id})
            )
            assert result.status_code == 200, result.text
            assert tasks.get(task_id) == winner
            assert await scheduler.fire(task_id)
            assert scheduler.next_run_at(task_id) is not None
        finally:
            scheduler.stop()
        return

    if change == "delete-takeover":
        # The final read cannot protect a later delete from an expired lease takeover.
        from omnigent.db.query_context import current_query_name

        reached, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        store = app.state.factory.beta
        started = int(store.now())
        blocked = False

        def before_delete(*_args: Any) -> None:
            nonlocal blocked
            if (
                blocked
                or current_query_name() != "omnigent.factory.beta.store.delete_doc_with_claim"
            ):
                return
            blocked = True
            loop.call_soon_threadsafe(reached.set)
            assert release.wait(30)

        with _sql_hook(store._engine, before_delete):
            removing = asyncio.create_task(client.delete(path))
            try:
                await asyncio.wait_for(reached.wait(), 30)
                clock[0] = started + 601
                repaired = await client.post(f"{path}/repair")
                assert repaired.status_code == 200, repaired.text
                winner = tasks.get(repaired.json()["manager_task_id"])
                assert winner.id != task_id
            finally:
                release.set()
                removed = await removing
        assert removed.status_code == 409, removed.text
        assert (
            store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload[
                "manager_task_id"
            ]
            == winner.id
        )
        assert tasks.get(winner.id) == winner
        assert _claim(app) is not None
        return

    if change in ("preflight", "retirement-takeover"):
        # Interleave after a committed delete, before Unlink can continue releasing the link.
        from omnigent.factory.beta.slack_manager import pause_unbound_manager

        released, proceed = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        store = app.state.factory.beta
        started = int(store.now())
        engine = store._engine if change == "preflight" else tasks._engine
        deletion = "BETA_FACTORY_DOCS" if change == "preflight" else "SCHEDULED_TASKS"
        deleted = False
        blocked = False

        def after_delete(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            nonlocal deleted
            if sql.lstrip().upper().startswith(f"DELETE FROM {deletion}"):
                deleted = True

        def after_commit(_connection: Any, _record: Any) -> None:
            nonlocal deleted, blocked
            if deleted and not blocked:
                deleted = False
                blocked = True
                loop.call_soon_threadsafe(released.set)
                assert proceed.wait(30)

        sa.event.listen(engine, "after_cursor_execute", after_delete)
        sa.event.listen(engine, "checkin", after_commit)
        removing = asyncio.create_task(client.delete(path))
        try:
            await asyncio.wait_for(released.wait(), 30)
            if change == "retirement-takeover":
                # A slow retirement must not unlink a replacement accepted after lease takeover.
                clock[0] = started + 601
                repaired = await client.post(f"{path}/repair")
                assert repaired.status_code == 200, repaired.text
                replacement = tasks.get(repaired.json()["manager_task_id"])
                assert replacement.id != task_id
            else:
                current = tasks.get(task_id)
                if current is not None:
                    pause_unbound_manager(
                        app.state.factory, tasks, current, (project, binding["id"])
                    )
        finally:
            proceed.set()
            removed = await removing
            sa.event.remove(engine, "checkin", after_commit)
            sa.event.remove(engine, "after_cursor_execute", after_delete)
        if change == "retirement-takeover":
            assert removed.status_code == 409, removed.text
            assert (
                store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload[
                    "manager_task_id"
                ]
                == replacement.id
            )
            assert tasks.get(replacement.id) == replacement
        else:
            assert removed.status_code == 200, removed.text
            assert tasks.get(task_id) is None
        return

    reached, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    blocked = False
    marked = False
    engine = app.state.factory.beta._engine

    def after_marker(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal marked
        if sql.lstrip().upper().startswith("UPDATE BETA_FACTORY_DOCS"):
            marked = True

    def before_unlink(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal blocked
        begins_removal = (
            sql.strip().upper() == "BEGIN IMMEDIATE" and marked
            if engine.dialect.name == "sqlite"
            else "FROM SCHEDULED_TASKS" in sql.upper() and "FOR UPDATE" in sql.upper()
        )
        if not blocked and begins_removal:
            blocked = True
            loop.call_soon_threadsafe(reached.set)
            assert release.wait(30)
            if change == "rollback-pause":
                raise sa.exc.SQLAlchemyError("The manager retirement failed")

    sa.event.listen(engine, "after_cursor_execute", after_marker)
    sa.event.listen(tasks._engine, "before_cursor_execute", before_unlink)
    removing = asyncio.create_task(client.delete(path))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        assert (await client.post(f"{path}/repair")).status_code == 409
        if change.startswith("bookkeeping-"):
            # Bookkeeping-only races escaped review; retirement must still delete or pause.
            from omnigent.db.db_models import SqlScheduledTask

            with tasks._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlScheduledTask)
                    .where(SqlScheduledTask.id == task_id)
                    .values(next_run_at=now_epoch() + 120, last_run_at=now_epoch(), updated_at=1)
                )
        else:
            patch = {"state": "paused"} if change == "rollback-pause" else {"name": "Owner edit"}
            edited = await _edit(client, task_id, patch)
            assert edited.status_code == 200, edited.text
        winner = tasks.get(task_id)
    finally:
        release.set()
        removed = await removing
        sa.event.remove(tasks._engine, "before_cursor_execute", before_unlink)
        sa.event.remove(engine, "after_cursor_execute", after_marker)
    assert removed is not None
    assert removed.status_code == (
        409 if change in ("rollback-pause", "edit-before-retire") else 200
    ), removed.text
    if removed.status_code == 409:
        assert any(
            row["id"] == binding["id"]
            for row in (await client.get(_links(project))).json()["data"]
        )
    if change == "bookkeeping-auto":
        assert tasks.get(task_id) is None
    elif change == "bookkeeping-manual":
        assert tasks.get(task_id) == replace(
            winner, state="paused", next_run_at=None, updated_at=tasks.get(task_id).updated_at
        )
    else:
        assert tasks.get(task_id) == winner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner_action",
    [
        "pause",
        "reset",
        "edit",
        "shared-edit",
        "shared-pause",
        "replacement-pause",
        "replacement-edit",
        "replacement-name",
        "replacement-retarget-expired",
        "new-retarget",
        "shared-pause-intent-failure",
        "shared-pause-beta-down",
        "manual-pause",
        "move-before-lease",
        "fire-before-lease",
        "attach-pause",
        "attach-edit",
        "attach-delete",
    ],
)
async def test_owner_pause_wins_during_repair(
    make: Any, monkeypatch: pytest.MonkeyPatch, owner_action: str
) -> None:
    """Owner changes survive Repair, including retirement of a shared automatic task."""

    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.server.routes import _workspace_validation

    # Lease expiry must not move the audit event into tomorrow's UTC bucket.
    test_clock = [float((now_epoch() // 86_400) * 86_400)]
    app, client, project, binding, original = await _manager(make, clock=test_clock)
    tasks = app.state.scheduled_task_store
    app.state.factory.conversation_store.update_conversation(original.session_id, archived=True)
    if owner_action.startswith("attach-"):
        # A stalled final beta validation must not hold a core task lock.

        reached, release = threading.Event(), threading.Event()
        armed, blocked = False, False
        stat = _workspace_validation._ask_host_stat

        async def arm_after_host(**fields: Any) -> Any:
            nonlocal armed
            result = await stat(**fields)
            armed = True
            return result

        def stall_validation(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            nonlocal blocked
            if (
                armed
                and not blocked
                and sql.lstrip().upper().startswith("SELECT")
                and "beta_factory_docs" in sql
            ):
                blocked = True
                reached.set()
                assert release.wait(30)

        monkeypatch.setattr(_workspace_validation, "_ask_host_stat", arm_after_host)
        engine = app.state.factory.beta._engine
        sa.event.listen(engine, "before_cursor_execute", stall_validation)
        repairing = asyncio.create_task(_repair(client, project, binding["id"]))
        try:
            assert await asyncio.to_thread(reached.wait, 30)
            path = f"/v1/scheduled-tasks/{original.id}"
            action = (
                client.delete(path)
                if owner_action == "attach-delete"
                else client.patch(path, json={"state": "paused"})
                if owner_action == "attach-pause"
                else client.patch(path, json={"name": "Owner edit during beta stall"})
            )
            changed = await asyncio.wait_for(action, 5)
            assert changed.status_code == 200, changed.text
            winner = tasks.get(original.id)
        finally:
            release.set()
            try:
                result = await repairing
            finally:
                sa.event.remove(engine, "before_cursor_execute", stall_validation)
        saved = tasks.get(original.id)
        if owner_action == "attach-pause":
            assert saved.state == "paused"
        else:
            assert result.status_code == 409, result.text
            assert saved == winner
        return
    if owner_action == "new-retarget":
        tasks.delete(original.id)
    if owner_action == "manual-pause":
        assert app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"created_manager_task_id": None},
            claim_kind=slack_link.CLAIM_KIND,
        )
    if owner_action.startswith(("shared-", "replacement-")):
        seed_legacy_manager_grant(app.state.permission_store, original.id, BOB, LEVEL_READ)
    other = None
    if owner_action in ("replacement-retarget-expired", "new-retarget"):
        other = (await _link(client, project, "C0OTHER")).json()
    before_grants = {
        grant.conversation_id for grant in app.state.permission_store.list_for_user(ALICE)
    }
    conversations = app.state.factory.conversation_store
    before_sessions = _session_ids(app.state.factory)
    reached, release = asyncio.Event(), asyncio.Event()
    original_stat = _workspace_validation._ask_host_stat
    blocked = False

    async def slow_host(**fields: Any) -> Any:
        nonlocal blocked
        if not blocked:
            blocked = True
            reached.set()
            await asyncio.wait_for(release.wait(), 30)
        return await original_stat(**fields)

    release_database = threading.Event()
    beta_engine = app.state.factory.beta._engine
    loop = asyncio.get_running_loop()

    def hold_lease_checkout(*_args: Any) -> None:
        nonlocal blocked
        if not blocked and threading.current_thread().name.startswith("factory-slack-manager"):
            blocked = True
            loop.call_soon_threadsafe(reached.set)
            assert release_database.wait(30)

    expired, attachment_checked, core_conflict, owner_change_done = False, False, False, False
    rollback_binding_reads = 0

    def attachment_read(
        _conn: Any, _cursor: Any, sql: str, _params: Any, context: Any, *_args: Any
    ) -> None:
        nonlocal attachment_checked
        statement = context.compiled.statement if context.compiled is not None else None
        if (
            owner_change_done
            and "FROM scheduled_tasks" in sql
            and getattr(statement, "_for_update_arg", None) is not None
        ):
            attachment_checked = True

    def core_rolled_back(_conn: Any) -> None:
        nonlocal core_conflict
        if attachment_checked:
            core_conflict = True

    def expire_during_rollback(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal expired, rollback_binding_reads
        if (
            core_conflict
            and not expired
            and "beta_factory_docs" in sql
            and sql.lstrip().upper().startswith("SELECT")
        ):
            rollback_binding_reads += 1
            # Rollback checks its live lease, then reads the binding snapshot to restore.
            if rollback_binding_reads == 2:
                expired = True
                test_clock[0] += 601

    if owner_action == "replacement-retarget-expired":
        sa.event.listen(tasks._engine, "after_cursor_execute", attachment_read)
        sa.event.listen(tasks._engine, "rollback", core_rolled_back)
        sa.event.listen(beta_engine, "after_cursor_execute", expire_during_rollback)
    before_lease = owner_action in ("move-before-lease", "fire-before-lease")
    if before_lease:
        # The pool boundary holds Repair after placement, without holding a database lock.
        sa.event.listen(beta_engine, "checkout", hold_lease_checkout)
    else:
        monkeypatch.setattr(_workspace_validation, "_ask_host_stat", slow_host)
    repairing = asyncio.create_task(_repair(client, project, binding["id"]))
    winner = None
    try:
        await asyncio.wait_for(reached.wait(), 30)
        selected = original.id
        move = None
        if owner_action == "move-before-lease":
            host_b = uuid.uuid4().hex
            app.state.host_store.upsert_on_connect(host_b, "owner-second-host", ALICE)
            app.state.host_registry.online.add(host_b)
            move = {"host_id": host_b, "workspace": "/owner-moved"}
        if owner_action.startswith("replacement-") or owner_action == "new-retarget":
            selected = app.state.factory.beta.get_doc(
                project, slack_link.BINDING_KIND, binding["id"]
            ).payload["manager_task_id"]
            assert selected != original.id

        def refuse_intent(_connection: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            if sql.lstrip().upper().startswith("UPDATE BETA_FACTORY_DOCS") or (
                owner_action == "shared-pause-beta-down" and "beta_factory_docs" in sql
            ):
                from sqlalchemy.exc import SQLAlchemyError

                raise SQLAlchemyError("The database cannot save this intent")

        engine = app.state.factory.beta._engine
        if owner_action in ("shared-pause-intent-failure", "shared-pause-beta-down"):
            sa.event.listen(engine, "before_cursor_execute", refuse_intent)
        try:
            changed = None
            if owner_action == "fire-before-lease":
                tasks.update(selected, last_run_at=now_epoch())
            else:
                patch: dict[str, Any] = {
                    "prompt": original.prompt + "\nThe owner changed these instructions."
                }
                if owner_action in ("replacement-retarget-expired", "new-retarget"):
                    patch = {
                        "prompt": manager_configuration(project, other["id"], "C0OTHER")["prompt"]
                    }
                elif move is not None:
                    patch = move
                elif owner_action == "replacement-name":
                    patch = {"name": "Owner's replacement name"}
                elif owner_action == "pause" or "pause" in owner_action:
                    patch = {"state": "paused"}
                elif owner_action == "reset":
                    patch = {"session_id": None}
                changed = await _edit(client, selected, patch)
        finally:
            if owner_action == "shared-pause-intent-failure":
                sa.event.remove(engine, "before_cursor_execute", refuse_intent)
        if owner_action != "fire-before-lease":
            assert changed is not None
            assert changed.status_code == 200, changed.text
        winner = tasks.get(original.id)
        replacement_winner = tasks.get(selected) if selected != original.id else None
        owner_change_done = True
    finally:
        release.set()
        release_database.set()
        try:
            result = await repairing
        except sa.exc.SQLAlchemyError:
            assert owner_action == "shared-pause-beta-down"
            result = None
        finally:
            if owner_action == "shared-pause-beta-down":
                sa.event.remove(engine, "before_cursor_execute", refuse_intent)
        if before_lease:
            sa.event.remove(beta_engine, "checkout", hold_lease_checkout)
        if owner_action == "replacement-retarget-expired":
            sa.event.remove(tasks._engine, "after_cursor_execute", attachment_read)
            sa.event.remove(tasks._engine, "rollback", core_rolled_back)
            sa.event.remove(beta_engine, "after_cursor_execute", expire_during_rollback)
    saved = tasks.get(original.id)
    if owner_action == "shared-pause-beta-down":
        assert all(row.state != "active" for row in tasks.list(owner_user_id=ALICE))
        held = (await client.get(_links(project))).json()["data"][0]
        assert held["manager_state"] == "needs_repair" and "held" in held["manager_reason"]
        return
    assert result is not None
    if owner_action in ("new-retarget", "replacement-retarget-expired"):
        assert result.status_code == 409, result.text
        assert tasks.get(replacement_winner.id) == replacement_winner
        assert replacement_winner.state == "active"
        restored = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
        expected_reference = (
            original.id if owner_action == "replacement-retarget-expired" else None
        )
        assert restored.payload["manager_task_id"] == expected_reference
        assert restored.payload["created_manager_task_id"] == expected_reference
        if expected_reference is None:
            assert restored.payload["manager_creation_pending"] is False
        else:
            assert expired
        audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
        assert any(
            row["action"] == "manager_reference_cleared"
            and row.get("manager_task_id") == replacement_winner.id
            for row in audit
        )
    elif owner_action == "fire-before-lease":
        assert result.status_code == 200, result.text
        assert saved.last_run_at == winner.last_run_at
        assert saved.session_id not in (None, original.session_id)
        assert saved.host_id == winner.host_id and saved.state == "active"
    elif owner_action == "move-before-lease":
        assert result.status_code == 409, result.text
        assert saved == winner
        assert saved.host_id == host_b and saved.workspace == "/owner-moved"
        after = _session_ids(app.state.factory)
        assert after - before_sessions == {winner.session_id}
    elif owner_action == "shared-pause-intent-failure":
        assert result.status_code == 409, result.text
        assert all(row.state != "active" for row in tasks.list(owner_user_id=ALICE))
    elif owner_action in ("replacement-edit", "replacement-pause", "replacement-name"):
        assert result.status_code == 409, result.text
        assert replacement_winner is not None
        retained = tasks.get(replacement_winner.id)
        assert retained is not None and retained.prompt == replacement_winner.prompt
        assert retained.name == replacement_winner.name
        assert retained.state == "paused"
        assert tasks.get(original.id).state == "paused"
        current = (await client.get(_links(project))).json()["data"][0]
        assert current["manager_task_id"] == retained.id
        assert "review" in current["manager_reason"].lower()
        audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
        conflict = next(row for row in audit if row["action"] == "manager_repair_conflict")
        assert conflict["original_task_id"] == original.id
        assert conflict["manager_task_id"] == retained.id
    elif owner_action in ("pause", "shared-pause", "replacement-pause", "manual-pause"):
        assert result.status_code in (200, 409), result.text
        current = (await client.get(_links(project))).json()["data"][0]
        assert tasks.get(current["manager_task_id"]).state == "paused"
        if owner_action != "pause":
            assert result.status_code == 409
            assert current["manager_task_id"] == original.id
            assert {
                row.id for row in conversations.list_conversations(limit=100).data
            } == before_sessions
            assert [row.id for row in tasks.list(owner_user_id=ALICE)] == [original.id]
    else:
        assert result.status_code == 409, result.text
        assert "The automation changed while it was being repaired; try again" in result.text
        assert saved == winner
        after_grants = {
            grant.conversation_id for grant in app.state.permission_store.list_for_user(ALICE)
        }
        assert after_grants - before_grants == (
            {winner.session_id} if owner_action == "reset" else set()
        )
        if owner_action == "shared-edit":
            assert {
                row.id for row in conversations.list_conversations(limit=100).data
            } == before_sessions
            assert [row.id for row in tasks.list(owner_user_id=ALICE)] == [original.id]
            links = (await client.get(_links(project))).json()["data"]
            assert links[0]["manager_task_id"] == original.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "activation",
    [
        "sessionless-resume",
        "explicit-reset",
        "share-conversion",
        "conversion-share",
        "foreign-project-reset",
    ],
)
async def test_shared_automation_cannot_resume_as_manager(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, activation: str
) -> None:
    """Shared managers cannot prepare private continuations through Reset or Resume."""
    from omnigent.server.auth import LEVEL_READ

    app, client, project, binding, manager = await _manager(make)
    tasks = app.state.scheduled_task_store
    if activation == "foreign-project-reset":
        # Opt-in on a project the owner cannot access must not change the complete response.
        import time

        foreign = (
            await client.post(
                "/v1/projects", json={"name": "Private project"}, headers=BOB_HEADERS
            )
        ).json()["id"]
        SqlAlchemyFactorySettingsStore(db_uri).update(
            foreign, actor_user_id=BOB, changes={"enabled": True}
        )
        tasks.update(manager.id, prompt=manager.prompt.replace(project, foreign))
        replies = []
        fixed_time = time.time()
        # Freeze only the external clock so ordinary response timestamps remain comparable.
        with monkeypatch.context() as clock:
            clock.setattr(time, "time", lambda: fixed_time)
            for opted_in in (False, True):
                SqlAlchemyFactorySettingsStore(db_uri).update(
                    foreign, actor_user_id=BOB, changes={"enabled": opted_in}
                )
                response = await _edit(client, manager.id, {"session_id": None})
                replies.append((response.status_code, response.json()))
        assert replies[0] == replies[1]
        assert replies[0][0] == 200
        return
    response = await client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "Shared ordinary automation",
            "prompt": "Summarize the daily notes.",
            "agent_id": manager.agent_id,
            "rrule": "FREQ=HOURLY",
            "timezone": "UTC",
            "session_mode": "continue",
        },
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["id"]
    tasks.update(task_id, state="paused" if activation == "sessionless-resume" else "active")
    permissions = app.state.permission_store
    if activation == "conversion-share":
        # A share committed during preparation must also prevent manager conversion.

        from omnigent.server.routes import _workspace_validation

        reached, release = asyncio.Event(), asyncio.Event()
        stat = _workspace_validation._ask_host_stat

        async def hold_preparation(**fields: Any) -> Any:
            reached.set()
            await asyncio.wait_for(release.wait(), 30)
            return await stat(**fields)

        monkeypatch.setattr(_workspace_validation, "_ask_host_stat", hold_preparation)
        before = tasks.get(task_id)
        converting = asyncio.create_task(
            _edit(
                client, task_id, {"prompt": manager.prompt, "session_id": None, "state": "active"}
            )
        )
        try:
            await asyncio.wait_for(reached.wait(), 30)
            shared = await client.put(
                f"/v1/scheduled-tasks/{task_id}/permissions",
                json={"user_id": BOB, "level": LEVEL_READ},
            )
            assert shared.status_code == 200, shared.text
        finally:
            release.set()
            converted = await converting
        assert converted.status_code == 409, converted.text
        assert tasks.get(task_id) == before
        assert [grant.user_id for grant in permissions.list_for_scheduled_task(task_id)[0]] == [
            BOB
        ]
        return
    if activation == "share-conversion":
        # Grant admission must see conversion after the share's early task read.

        reached, release = threading.Event(), threading.Event()
        blocked = False

        def before_grantee(
            _conn: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any
        ) -> None:
            nonlocal blocked
            if not blocked and "FROM users" in sql and BOB in str(parameters):
                blocked = True
                reached.set()
                assert release.wait(30)

        sa.event.listen(permissions._engine, "before_cursor_execute", before_grantee)
        sharing = asyncio.create_task(
            client.put(
                f"/v1/scheduled-tasks/{task_id}/permissions",
                json={"user_id": BOB, "level": LEVEL_READ},
            )
        )
        try:
            assert await asyncio.to_thread(reached.wait, 30)
            converted = await _edit(
                client, task_id, {"prompt": manager.prompt, "session_id": None, "state": "active"}
            )
            assert converted.status_code == 200, converted.text
            associated = await client.put(
                f"{_links(project)}/{binding['id']}/manager", json={"task_id": task_id}
            )
            assert associated.status_code == 200, associated.text
        finally:
            release.set()
            shared = await sharing
            sa.event.remove(permissions._engine, "before_cursor_execute", before_grantee)
        assert shared.status_code == 403, shared.text
        assert permissions.list_for_scheduled_task(task_id) == ([], None)
        saved = tasks.get(task_id)
        assert permissions.get_permission_level(BOB, saved.session_id) is None
        return
    permissions.grant_for_scheduled_task(BOB, task_id, LEVEL_READ)
    before = tasks.get(task_id)
    grants = permissions.list_for_scheduled_task(task_id)
    sessions = _session_ids(app.state.factory)
    change: dict[str, Any] = {"prompt": manager.prompt, "state": "active"}
    if activation == "explicit-reset":
        change["session_id"] = None
    refused = await _edit(client, task_id, change)
    assert refused.status_code == 409 and "remove sharing before resuming" in refused.text, (
        refused.text
    )
    assert tasks.get(task_id) == before
    assert permissions.list_for_scheduled_task(task_id) == grants
    assert _session_ids(app.state.factory) == sessions
    assert permissions.revoke_for_scheduled_task(BOB, task_id)
    resumed = await _edit(client, task_id, change)
    assert resumed.status_code == 200, resumed.text
    saved = tasks.get(task_id)
    assert saved.state == "active" and saved.session_id is not None
    assert _session_ids(app.state.factory) - sessions == {saved.session_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["reset-bad-ref", "reset-host-unavailable", "repair-bad-ref"])
async def test_manager_preparation_worktree_failure_is_a_client_error(
    make: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Host refusals after validation must preserve the task without leaking a continuation."""
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    if case == "repair-bad-ref":
        tasks.update(task_id, session_id=None, workspace="/repo", base_branch="missing-ref")
    original = tasks.get(task_id)
    before = _session_ids(app.state.factory)

    def reply(request: dict[str, Any]) -> Any:
        assert request["base_branch"] == "missing-ref"
        return (
            ConnectionError("Host disconnected")
            if case == "reset-host-unavailable"
            else {"status": "error", "error": "Unknown base ref: missing-ref"}
        )

    connection = _worktree_reply(app, monkeypatch, original.host_id, reply)
    # Keep the HTTP boundary so an untyped launch exception is observed as a 500.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-Forwarded-Email": ALICE},
    ) as requests:
        if case.startswith("reset"):
            response = await _edit(
                requests,
                task_id,
                {"session_id": None, "workspace": "/repo", "base_branch": "missing-ref"},
            )
        else:
            response = await _repair(requests, project, binding["id"])
    assert response.status_code == (409 if case == "reset-host-unavailable" else 400), (
        response.text
    )
    error = response.json()["error"]
    assert error["code"] == ("conflict" if case == "reset-host-unavailable" else "invalid_input")
    assert ("Connect a host" if case == "reset-host-unavailable" else "missing-ref") in error[
        "message"
    ]
    assert tasks.get(task_id) == original
    assert _session_ids(app.state.factory) == before
    assert connection.pending_create_worktrees == {}


def test_server_manager_prompt_matches_editor_fixture() -> None:
    # This cross-language contract prevents the editor from creating a different manager.
    from omnigent.factory.beta.slack_manager import manager_configuration

    fixture = (
        Path(__file__).resolve().parents[2]
        / "web/src/components/scheduled/__fixtures__/factorySlackManager.json"
    )
    assert manager_configuration("1" * 32, "2" * 32, CHANNEL) == json.loads(fixture.read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "people,local_owner,later_page",
    [(True, False, False), (False, False, False), (False, True, False), (True, False, True)],
)
async def test_private_manager_lifecycle(
    make: Any, people: bool, local_owner: bool, later_page: bool
) -> None:
    # Real ownership and pagination differ between authenticated and local deployments.
    app, client, project, _ = await make(
        "factory", opted_in=True, people=people, local_owner=local_owner
    )
    _mount_automations(app)
    if later_page:
        from omnigent.db.db_models import SqlAgent

        agents = app.state.agent_store
        selected = agents.get_by_name("slack-default")
        for index in range(100):
            agents.create(uuid.uuid4().hex, f"excluded-{index}", selected.bundle_location)
        with agents._engine.begin() as conn:
            conn.execute(sa.update(SqlAgent).values(created_at=1))
            conn.execute(
                sa.update(SqlAgent).where(SqlAgent.id == selected.id).values(created_at=2)
            )
        app.state.picker_curation = replace(
            app.state.picker_curation,
            default_agent_name=None,
            restrict_to_agent_names=("slack-default",),
        )
    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    binding = linked.json()
    tasks, runtime = app.state.scheduled_task_store, app.state.factory
    task = tasks.get(binding["manager_task_id"])
    assert task.user_id == (ALICE if people else None) and task.project_id is None
    assert task.session_mode == "continue" and task.session_id is not None
    assert app.state.agent_store.get(task.agent_id).name == "slack-default"
    assert (await _link(client, project)).json() == binding
    assert [
        row["id"] for row in (await client.get("/v1/scheduled-tasks")).json()["scheduled_tasks"]
    ] == [task.id]
    if people:
        for features in ("factory,automations_v2", "-factory,automations_v2"):
            _features(app, features)
            assert (
                await client.put(
                    f"/v1/scheduled-tasks/{task.id}/permissions",
                    json={"user_id": BOB, "level": LEVEL_READ},
                )
            ).status_code == 403
            assert (
                await client.post(f"/v1/scheduled-tasks/{task.id}/clone", json={})
            ).status_code == 400
    _features(app, "factory,automations_v2")
    path = f"/v1/scheduled-tasks/{task.id}"
    assert (await client.patch(path, json={"state": "paused"})).status_code == 200
    assert (await client.patch(path, json={"session_id": None})).status_code == 200
    current = tasks.get(task.id)
    assert current.state == "paused" and current.session_id not in (None, task.session_id)
    assert (await _repair(client, project, binding["id"])).json()["manager_state"] == "paused"
    assert (await client.patch(path, json={"state": "active"})).status_code == 200
    if people:
        assert app.state.permission_store.list_for_scheduled_task(task.id) == ([], None)
    assert (
        runtime.conversation_store.get_conversation(current.session_id).host_id == current.host_id
    )
    assert (await client.delete(f"{_links(project)}/{binding['id']}")).status_code == 200
    assert tasks.get(task.id) is None and _claim(app) is None


def _features(app: FastAPI, features: str) -> None:
    from omnigent.server.feature_flags import resolve_feature_flags

    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift",
    [
        "paused",
        "worktree",
        "scope",
        "deleted",
        "deleted-kept-row",
        "deleted-stale-grants",
        "completed",
        "new-mode",
        "missing-session",
        "moved-continuation",
        "wrong-target-label",
        "context-full",
        "archived",
        "archived-worktree",
        "archived-customized",
        "archived-missing-agent",
        "scope-editor",
        "scope-editor-name",
        "scope-editor-many",
        "retargeted-ordinary",
        "private-customized",
        "offline-host",
        "private",
        "retargeted-associated",
    ],
)
async def test_manager_health_repair_and_private_resume(
    make: Any, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Legacy grants and corruption must not make Repair grant access or resume polling.
    from omnigent.factory.beta.slack_manager import _usable_manager_session, pause_unbound_manager
    from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL
    from omnigent.server.auth import RESERVED_USER_PUBLIC

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks, runtime, permissions = (
        app.state.scheduled_task_store,
        app.state.factory,
        app.state.permission_store,
    )
    original = tasks.get(binding["manager_task_id"])
    accepted = None
    customized = None
    unrelated = None
    if drift in ("archived-customized", "private-customized", "archived-missing-agent"):
        # Repair must preserve accepted edits even when it replaces the task or continuation.
        from omnigent.factory.slack_trigger import trigger_config

        agent = app.state.agent_store.get(original.agent_id)
        selected = app.state.agent_store.create(
            uuid.uuid4().hex, "owner-selected", agent.bundle_location
        )
        config = trigger_config(original.prompt)
        assert config is not None
        config.update(
            instructions="Only forward urgent requests.",
            conditions=[{"field": "text", "operator": "contains", "value": "urgent"}],
            linkBack=True,
        )
        prompt = (
            "<!-- omnigent-trigger v1 "
            + json.dumps(config)
            + " -->\nOwner's saved polling instructions."
        )
        customized = tasks.update(
            original.id,
            prompt=prompt,
            agent_id=selected.id,
            name="Owner's manager",
            timezone="America/New_York",
            notifications=False,
            max_retries=2,
            overlap_mode="skip",
        )
        if drift == "archived-missing-agent":
            customized = tasks.update(
                original.id,
                agent_id=uuid.uuid4().hex,
                model_override="old-harness-model",
                reasoning_effort="high",
                permission_mode="old-harness-mode",
                mcp_services=("missing-service",),
            )
        runtime.conversation_store.update_conversation(original.session_id, archived=True)
        if drift == "private-customized":
            seed_legacy_manager_grant(permissions, original.id, BOB, LEVEL_READ)
    if drift == "retargeted-ordinary":
        unrelated = tasks.update(
            original.id,
            prompt="Run my unrelated report.",
            name="Owner's unrelated report",
            session_mode="new",
            notifications=False,
        )
    if drift.startswith("scope-editor"):
        from omnigent.factory.slack_trigger import trigger_config

        config = trigger_config(original.prompt)
        assert config is not None
        old_scope, rendered_scope = {
            "scope-editor": ("C0OTHER", "C0OTHER"),
            "scope-editor-name": ("other-channel", "#other-channel"),
            "scope-editor-many": ("other-channel, bugs", "#other-channel, #bugs"),
        }[drift]
        config["scope"] = old_scope
        # These are the editor renderer's channel-bearing watch and search paragraphs.
        body = (
            "This automation watches Slack and starts one Omnigent session, its "
            "continuing manager, which forwards matching requests to the project's "
            "existing Factory router. Every run continues this same private manager.\n\n"
            'Watch: new Slack messages in C0OTHER whose text contains "urgent", '
            "then new replies in their threads\n\n"
            f"This manager belongs to project {project}, binding {binding['id']}. "
            f"The server validates this association.\n\n"
            "3. Then use your Slack tools to read the top-level messages posted in "
            "C0OTHER since that time, oldest first. Only forward urgent requests."
        )
        body = body.replace("C0OTHER", rendered_scope)
        tasks.update(
            original.id, prompt="<!-- omnigent-trigger v1 " + json.dumps(config) + " -->\n" + body
        )
    if drift == "retargeted-associated":
        from omnigent.factory.beta.slack_manager import manager_configuration

        other = (await _link(client, project, "C0OTHER")).json()
        changed = await _edit(
            client,
            original.id,
            {"prompt": manager_configuration(project, other["id"], "C0OTHER")["prompt"]},
        )
        assert changed.status_code == 200, changed.text
        assert (
            await client.put(
                f"{_links(project)}/{other['id']}/manager", json={"task_id": original.id}
            )
        ).status_code == 200
        accepted = tasks.get(original.id)
    if drift in ("deleted-kept-row", "deleted-stale-grants"):
        tasks.create_run(uuid.uuid4().hex, original.id, "succeeded", 1)
    if drift == "deleted-stale-grants":
        seed_legacy_manager_grant(permissions, original.id, BOB, LEVEL_READ)
    if drift.startswith("deleted"):
        tasks.delete(original.id, drain_history=drift != "deleted-kept-row")
    elif drift == "completed":
        tasks.update(original.id, rrule="FREQ=HOURLY;UNTIL=20000101T000000Z")
        assert tasks.complete_schedule(tasks.get(original.id))
    elif drift in ("paused", "worktree"):
        if drift == "paused":
            from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

            source = runtime.conversation_store.create_conversation(
                agent_id=original.agent_id, labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: original.id}
            )
            permissions.grant(ALICE, source.id, LEVEL_OWNER)
            runtime.conversation_store.set_host_id(
                source.id, original.host_id, workspace="/kept/home"
            )
            original = tasks.update(original.id, session_id=source.id, workspace="/kept/home")
        tasks.update(original.id, state="paused")
        app.state.picker_curation = replace(
            app.state.picker_curation, default_agent_name="missing"
        )
        if drift == "worktree":
            from omnigent.server.routes._host_worktree import (
                WORKTREE_ROOT_LABEL_KEY,
                worktree_root_fingerprint,
            )
            from omnigent.stores.conversation_store import SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY

            runtime.conversation_store.set_host_id(
                original.session_id,
                original.host_id,
                workspace="/repo-worktrees/kept",
                git_branch="kept",
            )
            runtime.conversation_store.set_labels(
                original.session_id,
                {
                    WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint("/repo-worktrees/kept"),
                    SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint("/repo"),
                },
            )
            tasks.update(original.id, workspace="/repo", base_branch="HEAD")
    elif drift == "scope":
        tasks.update(original.id, prompt=original.prompt.replace(CHANNEL, "C0OTHER"))
        app.state.picker_curation = replace(
            app.state.picker_curation,
            default_agent_name=None,
            restrict_to_agent_names=("missing",),
        )
    elif drift == "new-mode":
        tasks.update(original.id, session_mode="new")
    elif drift in ("missing-session", "offline-host"):
        tasks.update(original.id, session_id=uuid.uuid4().hex)
        if drift == "offline-host":
            tasks.update(
                original.id, host_id=uuid.uuid4().hex, workspace="/old/home", base_branch="HEAD"
            )
    elif drift == "moved-continuation":
        runtime.conversation_store.set_host_id(
            original.session_id, uuid.uuid4().hex, workspace="/moved"
        )
    elif drift == "wrong-target-label":
        runtime.conversation_store.set_labels(
            original.session_id, {MANAGER_TARGET_LABEL: f"{project}:{uuid.uuid4().hex}"}
        )
    elif drift == "context-full":
        runtime.conversation_store.set_labels(
            original.session_id,
            {
                "omnigent.last_task_error_code": "context_length_exceeded",
                "omnigent.last_task_error_message": "Context limit reached",
            },
        )
    elif drift in ("archived", "archived-worktree"):
        runtime.conversation_store.update_conversation(original.session_id, archived=True)
        if drift == "archived-worktree":
            original = tasks.update(original.id, workspace="/repo", base_branch="HEAD")
            _worktree_reply(
                app,
                monkeypatch,
                original.host_id,
                lambda _request: {
                    "status": "ok",
                    "worktree_path": "/repo-worktrees/repaired",
                    "branch": "repaired",
                },
            )
    elif drift == "private":
        permissions.ensure_user(RESERVED_USER_PUBLIC)
        permissions.grant(RESERVED_USER_PUBLIC, original.session_id, LEVEL_READ)
        assert "Repair, then Resume" in pause_unbound_manager(
            runtime, tasks, original, (project, binding["id"])
        )
        assert (await _edit(client, original.id, {"state": "active"})).status_code == 409
    repaired = await _repair(client, project, binding["id"])
    assert repaired.status_code == 200, repaired.text
    current = tasks.get(repaired.json()["manager_task_id"])
    assert current.state == ("paused" if drift in ("paused", "worktree", "private") else "active")
    if accepted is not None:
        assert current.id != accepted.id and tasks.get(accepted.id) == accepted
        delivered, run = await _fire(app, accepted)
        assert delivered == [(accepted.session_id, accepted.prompt)] and run.status == "succeeded"
    if customized is not None:
        assert (
            current.prompt,
            current.name,
            current.timezone,
            current.notifications,
            current.max_retries,
            current.overlap_mode,
        ) == (
            customized.prompt,
            customized.name,
            customized.timezone,
            customized.notifications,
            customized.max_retries,
            customized.overlap_mode,
        )
        if drift == "archived-missing-agent":
            assert current.agent_id != customized.agent_id
            assert (
                current.model_override,
                current.reasoning_effort,
                current.permission_mode,
                current.mcp_services,
            ) == (None, None, None, ())
        else:
            assert current.agent_id == customized.agent_id
    if unrelated is not None:
        assert tasks.get(original.id) == unrelated
        assert current.prompt == original.prompt and current.name != unrelated.name
        assert current.source_session_id is None and current.notifications
    if drift.startswith("scope-editor"):
        assert rendered_scope not in current.prompt.split(" -->\n", 1)[1]
        assert (
            f"messages in {CHANNEL}" in current.prompt
            and f"messages posted in {CHANNEL}" in current.prompt
        )
        assert "Only forward urgent requests." in current.prompt
        from omnigent.factory.slack_trigger import trigger_config

        repaired_config = trigger_config(current.prompt)
        assert repaired_config is not None and "fingerprint" not in repaired_config
    assert _usable_manager_session(runtime, current) == current.session_id
    source = runtime.conversation_store.get_conversation(current.session_id)
    assert source.labels.get(MANAGER_TARGET_LABEL) == (
        None if drift == "paused" else f"{project}:{binding['id']}"
    )
    if drift in (
        "moved-continuation",
        "wrong-target-label",
        "context-full",
        "archived",
        "archived-worktree",
    ):
        assert current.session_id != original.session_id and current.host_id == original.host_id
    if drift == "offline-host":
        assert current.workspace is None and current.base_branch is None
    if drift == "archived-worktree":
        assert (current.workspace, current.base_branch, source.workspace) == (
            "/repo",
            "HEAD",
            "/repo-worktrees/repaired",
        )
    if drift == "scope":
        # Firing strips the header, so the generated body must use the repaired channel too.
        assert f"manager for channel {CHANNEL}" in current.prompt.split(" -->\n", 1)[1]
        assert "C0OTHER" not in current.prompt
    if drift in ("paused", "worktree", "scope"):
        assert (current.agent_id, current.session_id, current.host_id) == (
            original.agent_id,
            original.session_id,
            original.host_id,
        )
    if drift in ("deleted-kept-row", "deleted-stale-grants"):
        assert current.id != original.id
    for suffix in ("", "/runs"):
        assert (
            await client.get(f"/v1/scheduled-tasks/{current.id}{suffix}", headers=BOB_HEADERS)
        ).status_code == 404
    if drift == "private":
        assert (await _edit(client, current.id, {"state": "active"})).status_code == 200
    if tasks.get(current.id).state == "active":
        delivered, run = await _fire(app, tasks.get(current.id))
        assert delivered == [(current.session_id, current.prompt)] and run.status == "succeeded", (
            run.error
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "retire",
        "binding",
        "hold",
        "grant",
        "attach",
        "initial-grant",
        "initial-attach",
        "cleanup-grants",
        "outage-pause",
        "outage-resume",
        "outage-host-edit",
    ],
)
async def test_database_failure_preserves_retryable_link_and_private_resources(
    make: Any, failure: str
) -> None:
    # Database failures between independently committed stores expose rollback and orphan leaks.
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    tasks, runtime = app.state.scheduled_task_store, app.state.factory
    if failure.startswith("initial-"):
        before = _session_ids(runtime)

        def fail_preparation(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            upper = sql.upper()
            if (
                failure == "initial-grant" and upper.startswith("INSERT INTO SESSION_PERMISSIONS")
            ) or (
                failure == "initial-attach"
                and upper.startswith("UPDATE SCHEDULED_TASKS SET")
                and "SESSION_ID=" in upper
            ):
                raise OmnigentError("Preparation failed", code=ErrorCode.CONFLICT)

        with _sql_hook(tasks._engine, fail_preparation):
            response = await _link(client, project)
        assert response.status_code == 200 and response.json()["manager_state"] == "needs_repair"
        rows = tasks.list(owner_user_id=ALICE)
        assert len(rows) == 1 and rows[0].state == "paused" and rows[0].session_id is None
        assert _session_ids(runtime) == before
        return
    binding = (await _link(client, project)).json()
    task = tasks.get(binding["manager_task_id"])
    path = f"{_links(project)}/{binding['id']}"
    if failure.startswith("outage-"):
        change: dict[str, Any] = {"state": "paused"}
        if failure == "outage-resume":
            tasks.update(task.id, state="paused")
            change = {"state": "active"}
        elif failure == "outage-host-edit":
            host = uuid.uuid4().hex
            app.state.host_store.upsert_on_connect(host, "outage-edit-host", ALICE)
            app.state.host_registry.online.add(host)
            change = {"host_id": host}
        with (
            _sql_failure(runtime.beta._engine, "FROM beta_factory_docs"),
            recorded_statements(engines=[runtime.beta._engine]) as statements,
        ):
            response = await _edit(client, task.id, change)
        assert response.status_code == 200, response.text
        saved = tasks.get(task.id)
        assert saved.state == ("active" if failure == "outage-resume" else "paused")
        if failure == "outage-host-edit":
            assert saved.host_id == host and saved.session_id is None
        elif failure == "outage-pause":
            assert statements == []
        return
    before = _session_ids(runtime)
    if failure == "cleanup-grants":
        seed_legacy_manager_grant(app.state.permission_store, task.id, BOB, LEVEL_READ)
        with _sql_failure(tasks._engine, "DELETE FROM scheduled_task_shares"):
            response = await client.delete(path)
        assert response.status_code == 200 and tasks.get(task.id) is None
        assert app.state.permission_store.list_for_scheduled_task(task.id)[0]
        audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
        assert any(row["action"] == "manager_removed_grant_cleanup_failed" for row in audit)
    elif failure in ("retire", "binding", "hold"):
        tasks.create_run(uuid.uuid4().hex, task.id, "succeeded", 1)
        engine, fragment = (
            (tasks._engine, "UPDATE scheduled_tasks SET")
            if failure == "retire"
            else (
                runtime.beta._engine,
                "UPDATE beta_factory_docs"
                if failure == "hold"
                else "DELETE FROM beta_factory_docs",
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            headers={"X-Forwarded-Email": ALICE},
        ) as requests:
            with _sql_failure(engine, fragment):
                response = await requests.delete(path)
        assert response.status_code in (409, 500), response.text
        assert runtime.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]) is not None
        if failure in ("retire", "hold"):
            assert tasks.get(task.id) == task and len(tasks.list_runs(task.id)[0]) == 1
        assert (await client.delete(path)).status_code == 200
        assert tasks.get(task.id) is None and _claim(app) is None
    else:
        engine, fragment = (
            (app.state.permission_store._engine, "INSERT INTO session_permissions")
            if failure == "grant"
            else (tasks._engine, "UPDATE scheduled_tasks SET")
        )
        with _sql_failure(
            engine, fragment, error=OmnigentError("Preparation failed", code=ErrorCode.CONFLICT)
        ):
            response = await _edit(client, task.id, {"session_id": None})
        assert response.status_code == 409, response.text
        assert tasks.get(task.id) == task
        assert {
            row.id for row in runtime.conversation_store.list_conversations(limit=100).data
        } == before
        assert {
            grant.conversation_id for grant in app.state.permission_store.list_for_user(ALICE)
        } <= before


@pytest.mark.asyncio
async def test_link_retention_keeps_authority_until_bounded_cleanup_finishes(
    make: Any, db_uri: str
) -> None:
    # Link retirement must preserve paging authority while unrelated deleted projects progress.
    from omnigent.factory.beta.slack_manager import stop_deleted_project_managers

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    bindings = [
        (await _link(client, project, channel)).json() for channel in (CHANNEL, "C0SECOND")
    ]
    tasks, runtime = app.state.scheduled_task_store, app.state.factory
    # Historical rows can exceed today's cap of 50; retention must still page all of them.
    with runtime.beta._engine.begin() as conn:
        conn.execute(
            sa.insert(SqlBetaFactoryDoc),
            [
                {
                    "workspace_id": 0,
                    "project_id": project,
                    "kind": kinds.DOC_KINDS[slack_link.BINDING_KIND].code,
                    "doc_key": uuid.uuid4().hex.encode(),
                    "payload": {"v": 1, "channel_id": f"C0PAGE{index:03}"},
                    "updated_at": now_epoch(),
                    "expires_day": None,
                }
                for index in range(99)
            ],
        )
    for binding in bindings:
        for index in range(101):
            tasks.create_run(uuid.uuid4().hex, binding["manager_task_id"], "succeeded", index)
    for index in range(101):
        grantee = f"reader{index}@example.com"
        app.state.permission_store.ensure_user(grantee)
        seed_legacy_manager_grant(
            app.state.permission_store, bindings[0]["manager_task_id"], grantee, LEVEL_READ
        )
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests.server.helpers import create_test_session

    other_project = await _project(client, db_uri)
    other_lead = (await create_test_session(client))["id"]
    runtime.conversation_store.set_conversation_project(other_lead, other_project)
    runtime.conversation_store.set_host_id(
        other_lead, next(iter(app.state.host_registry.online)), workspace="/home/owner"
    )
    runtime.conversation_store.set_labels(
        other_lead, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    assert runtime.identities.set_active_session(other_project, LEAD_IDENTITY_UUID, other_lead)
    other = (await _link(client, other_project, "C0HEALTHY")).json()
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=ALICE)
    assert SqlAlchemyProjectStore(db_uri).delete(other_project, user_id=ALICE)

    def unreadable(
        _conn: Any, _cursor: Any, sql: str, _params: Any, context: Any, *_args: Any
    ) -> None:
        # Compiled parameters precede driver-specific positional and mapping adaptation.
        if "FROM beta_factory_docs" in sql and any(
            value == project for row in context.compiled_parameters for value in row.values()
        ):
            raise envelope.EnvelopeCipherUnavailableError("private cipher detail")

    with _sql_hook(runtime.beta._engine, unreadable):
        with pytest.raises(envelope.EnvelopeCipherUnavailableError):
            stop_deleted_project_managers(runtime, project)
        stop_deleted_project_managers(runtime, other_project)
    assert tasks.get(other["manager_task_id"]) is None
    assert all(tasks.get(binding["manager_task_id"]).state == "active" for binding in bindings)
    for step in range(8):
        before = {
            binding["manager_task_id"]: len(tasks.list_runs(binding["manager_task_id"])[0])
            for binding in bindings
        }
        try:
            stop_deleted_project_managers(runtime, project)
        except OmnigentError as error:
            assert error.code == ErrorCode.CONFLICT
            assert runtime.beta.list_docs_after_gate(project, slack_link.BINDING_KIND).items
        pending = [tasks.get(binding["manager_task_id"]) for binding in bindings]
        for binding in bindings:
            key = binding["manager_task_id"]
            assert 0 <= before[key] - len(tasks.list_runs(key)[0]) <= 100
        if step == 0:
            assert any(task is not None for task in pending)
        if all(task is None for task in pending):
            break
    assert pending == [None, None]
    assert all(
        app.state.permission_store.list_for_scheduled_task(binding["manager_task_id"])
        == ([], None)
        for binding in bindings
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["unlink", "repair"])
async def test_manager_lease_and_reservation_contract(make: Any, operation: str) -> None:
    # Real CAS and lease expiry prevent stale reservations from stealing a live association.
    clock = [float(now_epoch())]
    app, client, project, _ = await make("factory", opted_in=True, people=True, clock=clock)
    binding = (await _link(client, project)).json()
    store = app.state.factory.beta
    assert not store.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {"manager_task_id": uuid.uuid4().hex},
        claim_kind=slack_link.CLAIM_KIND,
        expected_metadata={"manager_task_id": None},
    )
    marker = {"token": uuid.uuid4().hex, "started_at": int(clock[0])}
    assert store.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {"manager_operation": marker},
        claim_kind=slack_link.CLAIM_KIND,
    )
    path = f"{_links(project)}/{binding['id']}"

    async def change() -> Any:
        return await (
            client.delete(path) if operation == "unlink" else client.post(f"{path}/repair")
        )

    assert (await change()).status_code == 409
    from omnigent.factory.beta.slack_manager import pause_unbound_manager

    task = app.state.scheduled_task_store.get(binding["manager_task_id"])
    assert "held" in pause_unbound_manager(
        app.state.factory, app.state.scheduled_task_store, task, (project, binding["id"])
    )
    delivered, run = await _fire(app, task)
    assert delivered == [] and run.status == "skipped"
    assert app.state.scheduled_task_store.get(task.id).state == "active"
    clock[0] += 601
    assert "held" in pause_unbound_manager(
        app.state.factory, app.state.scheduled_task_store, task, (project, binding["id"])
    )
    assert (await change()).status_code == 200
    current = store.get_doc(project, slack_link.BINDING_KIND, binding["id"])
    assert (
        current is None if operation == "unlink" else current.payload["manager_operation"] is None
    )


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
@pytest.mark.parametrize("plane", ["all", "session"])
@pytest.mark.parametrize("mode", ["off", "not-opted-in", "opted-in"])
@pytest.mark.parametrize("marked", [False, True], ids=["plain", "marked"])
async def test_plane_factory_grid_preserves_core_automation_contract(
    make: Any, db_uri: str, plane: str, mode: str, marked: bool
) -> None:
    # Plane/gate journeys catch wiring leaks that isolated route and store tests miss.
    from tests.server.helpers import create_test_session

    app, client, project, _ = await make(
        "factory,automations_v2" if marked or mode != "off" else "-factory,automations_v2",
        opted_in=marked or mode == "opted-in",
        people=True,
        plane=plane,
    )
    _mount_automations(app)
    runtime, tasks = app.state.factory, app.state.scheduled_task_store
    app.state.default_public_sessions = lambda: "all"
    if marked:
        binding = (await _link(client, project)).json()
        task = tasks.get(binding["manager_task_id"])
        source = runtime.conversation_store.get_conversation(task.session_id)
        if mode == "not-opted-in":
            SqlAlchemyFactorySettingsStore(db_uri).update(
                project, actor_user_id=ALICE, changes={"enabled": False}
            )
    else:
        source = runtime.conversation_store.get_conversation(
            (await create_test_session(client))["id"]
        )
        runtime.conversation_store.set_host_id(
            source.id, app.state.host_store.list_hosts(ALICE)[0].host_id, workspace="/home/owner"
        )
        source = runtime.conversation_store.get_conversation(source.id)
    if mode == "off":
        _features(app, "-factory,automations_v2")
    with recorded_statements(engines=[sa.Engine]) as statements:
        if not marked:
            response = await client.post(
                "/v1/scheduled-tasks",
                json={
                    "name": "Plane isolation",
                    "prompt": "Report synthetic status",
                    "rrule": "FREQ=HOURLY",
                    "agent_id": source.agent_id,
                    "timezone": "UTC",
                    "session_id": source.id,
                    "session_mode": "continue",
                    "kind": "automation",
                    "host_id": source.host_id,
                    "workspace": source.workspace,
                },
            )
            assert response.status_code == 200, response.text
            task = tasks.get(response.json()["id"])
            assert (task.state, task.session_id, task.prompt) == (
                "active",
                source.id,
                "Report synthetic status",
            )
        path = f"/v1/scheduled-tasks/{task.id}"
        assert task.id in {
            row["id"]
            for row in (await client.get("/v1/scheduled-tasks")).json()["scheduled_tasks"]
        }
        assert (await client.get(f"{path}/permissions")).status_code == 200
        assert (await client.get(path, headers=BOB_HEADERS)).status_code == 404
        shared = await client.put(
            f"{path}/permissions", json={"user_id": BOB, "level": LEVEL_READ}
        )
        assert shared.status_code == (403 if marked else 200), shared.text
        if marked:
            assert (await client.post(f"{path}/clone", json={})).status_code == 400
        else:
            assert (await client.get(path, headers=BOB_HEADERS)).status_code == 200
        delivered, run = await _fire(app, task)
        held = marked and mode != "opted-in"
        assert run.status == ("skipped" if held else "succeeded"), run.error
        assert delivered == ([] if held else [(source.id, task.prompt)])
        # These are the ordinary mainline edit semantics; Factory must not change them.
        for patch in (
            {"name": "Owner edit"},
            {"state": "paused"},
            {"session_id": None},
            {"state": "active"},
        ):
            response = await client.patch(path, json=patch)
            assert response.status_code == 200, response.text
            current = tasks.get(task.id)
            if "name" in patch:
                assert current.name == patch["name"] and current.session_id == source.id
            elif patch == {"state": "paused"}:
                assert current.state == "paused" and current.session_id == source.id
            elif "session_id" in patch:
                assert current.state == "paused"
                assert (
                    (current.session_id not in (None, source.id))
                    if marked and not held
                    else current.session_id is None
                )
            else:
                assert current.state == ("paused" if held else "active")
        if marked and not held:
            # Reset and Resume must prepare a private continuation before dispatch can reuse it.
            from omnigent.server.auth import RESERVED_USER_PUBLIC

            resumed = tasks.get(task.id)
            delivered, run = await _fire(app, resumed)
            assert (
                delivered == [(resumed.session_id, resumed.prompt)] and run.status == "succeeded"
            )
            assert app.state.permission_store.get(RESERVED_USER_PUBLIC, resumed.session_id) is None
    tables = _factory_tables(statements)
    if not marked or mode == "off":
        assert tables == set(), tables
    elif mode == "not-opted-in":
        assert not any(table.startswith("beta_factory_") for table in tables), tables
    else:
        assert "beta_factory_docs" in tables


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
@pytest.mark.parametrize(
    "pin", ["valid", "deleted", "foreign", "sandbox", "revoked", "stale-workspace"]
)
@pytest.mark.parametrize("operation", ["repair", "reset"])
async def test_placement_keeps_valid_pin_and_discards_invalid_host_paths(
    make: Any, db_uri: str, pin: str, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Registration changes and host-local paths can invalidate an otherwise healthy continuation.
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.server.routes import _workspace_validation

    app, client, project, binding, original = await _manager(make)
    tasks, runtime = app.state.scheduled_task_store, app.state.factory
    new_host = uuid.uuid4().hex
    app.state.host_store.upsert_on_connect(new_host, "another-host", ALICE)
    app.state.host_registry.online.add(new_host)
    lead = runtime.identities.get_identity(project, LEAD_IDENTITY_UUID)
    runtime.conversation_store.set_host_id(lead.active_session_id, new_host)
    if pin != "valid":
        changes = {
            "deleted": {"deleted_at": now_epoch()},
            "foreign": {"user_id": BOB},
            "sandbox": {"sandbox_provider": "modal", "sandbox_id": uuid.uuid4().hex},
            "revoked": {"account_generation": uuid.uuid4().hex},
            "stale-workspace": {"deleted_at": now_epoch()},
        }[pin]
        with tasks._engine.begin() as conn:
            conn.execute(
                sa.update(SqlHost).where(SqlHost.host_id == original.host_id).values(**changes)
            )
    if pin == "stale-workspace":
        original = tasks.update(original.id, workspace="/old-host-only", base_branch="main")
        stat = _workspace_validation._ask_host_stat

        async def destination_stat(**fields: Any) -> Any:
            return (
                {"exists": False} if fields["path"] == original.workspace else await stat(**fields)
            )

        monkeypatch.setattr(_workspace_validation, "_ask_host_stat", destination_stat)
    if operation == "repair":
        app.state.permission_store.grant(BOB, original.session_id, LEVEL_READ)
        tasks.update(original.id, state="paused")
        response = await _repair(client, project, binding["id"])
    else:
        response = await _edit(client, original.id, {"session_id": None})
    assert response.status_code == 200, response.text
    saved = tasks.get(original.id)
    assert saved.host_id == (original.host_id if pin == "valid" else new_host)
    assert saved.session_id not in (None, original.session_id)
    assert saved.state == ("paused" if operation == "repair" else "active")
    assert app.state.permission_store.get(BOB, saved.session_id) is None
    if pin == "stale-workspace":
        assert saved.workspace is None and saved.base_branch is None


@pytest.mark.asyncio
async def test_manager_host_point_lookup_budget(make: Any, db_uri: str) -> None:
    # Many unrelated hosts must not change placement or turn point reads into discovery scans.
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    expected = next(iter(app.state.host_registry.online))
    for index in range(55):
        app.state.host_store.upsert_on_connect(uuid.uuid4().hex, f"unrelated-{index}", ALICE)
    with recorded_statements(engines=[sa.Engine]) as statements:
        response = await _link(client, project)
    assert response.status_code == 200, response.text
    assert (
        app.state.scheduled_task_store.get(response.json()["manager_task_id"]).host_id == expected
    )
    reads = [sql for sql in statements if "FROM hosts" in sql]
    assert 1 <= len(reads) <= 8
    assert all("host_id =" in sql and "ORDER BY" not in sql for sql in reads)


@pytest.mark.asyncio
async def test_one_worker_pool_completion_and_cancelled_preparation_cleanup(make: Any) -> None:
    # One default worker exposes executor cycles; cancellation must discard prepared sessions.
    from concurrent.futures import ThreadPoolExecutor

    from tests.budgets import budget

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    loop = asyncio.get_running_loop()
    previous = loop._default_executor
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="manager-default-test")
    loop.set_default_executor(pool)
    try:
        response = await asyncio.wait_for(_link(client, project), budget(10))
        assert response.status_code == 200, response.text
        tasks, runtime = app.state.scheduled_task_store, app.state.factory
        task = tasks.get(response.json()["manager_task_id"])
        tasks.update(task.id, session_id=uuid.uuid4().hex)
        response = await asyncio.wait_for(
            _repair(client, project, response.json()["id"]), budget(10)
        )
        assert response.status_code == 200, response.text
        path = f"/v1/scheduled-tasks/{task.id}"
        assert (
            await asyncio.wait_for(client.patch(path, json={"session_id": None}), budget(10))
        ).status_code == 200
        kept = tasks.get(task.id)
        before = _session_ids(runtime)
        ready, release = asyncio.Event(), threading.Event()
        prepared = False

        # Grant commit is the last outside database boundary before returning the prepared session.
        def granted(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            nonlocal prepared
            if sql.lstrip().upper().startswith("INSERT INTO SESSION_PERMISSIONS"):
                prepared = True

        def hold_committed(_conn: Any, _record: Any) -> None:
            if prepared and not ready.is_set():
                loop.call_soon_threadsafe(ready.set)
                assert release.wait(budget(10))

        engine = app.state.permission_store._engine
        with (
            _sql_hook(engine, granted, "after_cursor_execute"),
            _sql_hook(engine, hold_committed, "checkin"),
        ):
            resetting = asyncio.create_task(client.patch(path, json={"session_id": None}))
            try:
                await asyncio.wait_for(ready.wait(), budget(10))
                resetting.cancel()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(resetting, budget(10))
        assert tasks.get(task.id) == kept
        assert {
            row.id for row in runtime.conversation_store.list_conversations(limit=100).data
        } == before
        assert {
            grant.conversation_id for grant in app.state.permission_store.list_for_user(ALICE)
        } <= before
    finally:
        loop.set_default_executor(previous)
        pool._max_workers = 2
        pool.submit(lambda: None)
        await asyncio.to_thread(pool.shutdown, wait=True)
    runtime.close()
    assert runtime.slack_manager_executor._executor is None


@pytest.mark.asyncio
@pytest.mark.parametrize("creation", ["refused", "committed", "consumed-absent", "legacy-absent"])
async def test_creation_reservation_recovery_uses_durable_state(make: Any, creation: str) -> None:
    # A lost create response differs from a consumed reservation with no remaining task.
    from omnigent.factory.beta.slack_manager import manager_configuration

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    tasks, store = app.state.scheduled_task_store, app.state.factory.beta
    with _sql_failure(
        tasks._engine,
        "INSERT INTO scheduled_tasks",
        error=OmnigentError("Creation refused", code=ErrorCode.CONFLICT),
    ):
        response = await _link(client, project)
    assert response.status_code == 200 and response.json()["manager_state"] == "needs_repair"
    binding = response.json()
    reserved = store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload[
        "manager_task_id"
    ]
    if creation != "refused":
        store.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"manager_creation_pending": None if creation == "legacy-absent" else False},
            claim_kind=slack_link.CLAIM_KIND,
        )
    if creation == "committed":
        configuration = manager_configuration(project, binding["id"], CHANNEL)
        tasks.create(
            reserved,
            "Recovered manager",
            configuration["prompt"],
            configuration["rrule"],
            ALICE,
            app.state.agent_store.get_by_name("slack-default").id,
            "UTC",
            session_mode="continue",
            kind="automation",
            host_id=next(iter(app.state.host_registry.online)),
        )
    response = await _repair(client, project, binding["id"])
    assert response.status_code == 200, response.text
    current = tasks.get(response.json()["manager_task_id"])
    assert (current.id == reserved) == (creation in ("refused", "committed"))
    assert current.state == "active" and current.session_id is not None
    assert [row.id for row in tasks.list(owner_user_id=ALICE)] == [current.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,primary_fails",
    [
        ("quota", False),
        ("quota", True),
        ("storage", False),
        ("storage", True),
        ("unlink-quota", False),
    ],
)
async def test_lease_release_does_not_mask_primary_result(
    make: Any, failure: str, primary_fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    # Cleanup must survive exhausted quotas and preserve the primary result during storage failure.
    from omnigent.factory.beta.store import BetaRateLimitError

    clock = [float(now_epoch())]
    app, client, project, _ = await make("factory", opted_in=True, people=True, clock=clock)
    binding = (await _link(client, project)).json()
    store = app.state.factory.beta
    primary = OmnigentError("Original operation failed", code=ErrorCode.CONFLICT)

    def exhaust() -> None:
        with pytest.raises(BetaRateLimitError):
            for _ in range(1000):
                store.update_claim_metadata(
                    project,
                    slack_link.BINDING_KIND,
                    binding["id"],
                    {"quota_probe": True},
                    claim_kind=slack_link.CLAIM_KIND,
                )

    if failure == "unlink-quota":
        exhaust()
        assert (await client.delete(f"{_links(project)}/{binding['id']}")).status_code == 200
        assert app.state.scheduled_task_store.get(binding["manager_task_id"]) is None
        return
    with ExitStack() as faults:
        try:
            with slack_link.manager_operation(store, project, binding["id"]):
                if failure == "storage":
                    faults.enter_context(
                        _sql_failure(
                            store._engine,
                            "UPDATE beta_factory_docs",
                            error=sa.exc.OperationalError(
                                "private database detail", {}, Exception()
                            ),
                        )
                    )
                else:
                    exhaust()
                if primary_fails:
                    raise primary
        except OmnigentError as error:
            assert primary_fails and error is primary
    if failure == "storage":
        assert "Could not release the Slack manager operation" in caplog.text
        assert "private database detail" not in caplog.text
    else:
        assert (
            store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload[
                "manager_operation"
            ]
            is None
        )
        clock[0] += 601
        with slack_link.manager_operation(store, project, binding["id"]):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,placement",
    [
        (op, place)
        for op in ("link", "repair", "reset")
        for place in ("local", "remote", "offline", "sandbox", "not-started")
    ]
    + [("link", "foreign"), ("link", "pending-archived"), ("link", "pending-expired")],
)
async def test_lead_placement_refusals_preserve_saved_resources(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, operation: str, placement: str
) -> None:
    # Cross-plane placement failures must preserve old clients' saved links and private sessions.
    from omnigent.db.db_models import SqlConversation
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.server.routes import _host_launch
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_PENDING_LABEL_KEY

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    runtime, tasks = app.state.factory, app.state.scheduled_task_store
    lead = runtime.identities.get_identity(project, LEAD_IDENTITY_UUID)
    host = runtime.conversation_store.get_conversation(lead.active_session_id).host_id
    binding = None if operation == "link" else (await _link(client, project)).json()
    if placement in ("remote", "offline"):
        monkeypatch.setattr(_host_launch, "_host_sharded", True)
        app.state.host_registry.online.clear()
        if placement == "offline":
            app.state.host_store.set_offline(host)
    elif placement in ("sandbox", "foreign"):
        changes = (
            {"sandbox_provider": "modal", "sandbox_id": uuid.uuid4().hex}
            if placement == "sandbox"
            else {"user_id": BOB}
        )
        with tasks._engine.begin() as conn:
            conn.execute(sa.update(SqlHost).where(SqlHost.host_id == host).values(**changes))
    elif placement in ("not-started", "pending-archived", "pending-expired"):
        runtime.conversation_store.update_conversation(
            lead.active_session_id, archived=placement != "pending-expired"
        )
        if placement.startswith("pending"):
            runtime.conversation_store.set_labels(
                lead.active_session_id, {PROJECT_IDENTITY_PENDING_LABEL_KEY: "1"}
            )
            if placement == "pending-expired":
                with tasks._engine.begin() as conn:
                    conn.execute(
                        sa.update(SqlConversation)
                        .where(SqlConversation.id == lead.active_session_id)
                        .values(created_at=0)
                    )
    before = tasks.list(owner_user_id=ALICE)
    source = runtime.conversation_store.get_conversation(lead.active_session_id)
    with recorded_statements(engines=[sa.Engine]) as statements:
        if operation == "link":
            response = await _link(client, project)
        elif operation == "repair":
            response = await _repair(client, project, binding["id"])
        else:
            response = await _edit(client, binding["manager_task_id"], {"session_id": None})
    if operation != "link" and placement in ("remote", "offline", "sandbox"):
        assert response.status_code == (400 if placement == "remote" else 409), response.text
        assert tasks.list(owner_user_id=ALICE) == before
        assert not any(
            sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
        )
        if placement == "remote":
            assert response.json()["error"]["code"] == "wrong_replica"
            assert response.json()["error"]["slice_key"] == host
            if operation == "reset":
                assert response.json()["error"]["replay_safe"] is True
        if operation == "reset":
            paused = tasks.update(binding["manager_task_id"], state="paused", session_id=None)
            with recorded_statements(engines=[sa.Engine]) as resume_sql:
                resumed = await _edit(client, paused.id, {"state": "active"})
            assert resumed.status_code == response.status_code, resumed.text
            assert tasks.get(paused.id) == paused
            assert not any(
                sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                for sql in resume_sql
            )
        return
    assert response.status_code == 200, response.text
    if operation == "link" and placement != "local":
        assert tasks.list(owner_user_id=ALICE) == []
        assert "manager_task_id" not in response.json()
        if placement.startswith("pending"):
            assert runtime.conversation_store.get_conversation(source.id) == source
        if placement in ("remote", "offline", "not-started"):
            app.state.host_registry.online.add(host)
            app.state.host_store.upsert_on_connect(host, "restored-host", ALICE)
            runtime.conversation_store.update_conversation(source.id, archived=False)
            repaired = await _repair(client, project, response.json()["id"])
            assert repaired.status_code == 200 and repaired.json()["manager_state"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("host_state", ["missing", "foreign", "sandbox", "revoked"])
async def test_explicit_manager_host_rejection_is_atomic(make: Any, host_state: str) -> None:
    # Explicit host changes must validate ownership and registration, including unchanged pins.
    app, client, _project_id, _binding, original = await _manager(make)
    tasks = app.state.scheduled_task_store
    requested = uuid.uuid4().hex
    if host_state != "missing":
        app.state.host_store.upsert_on_connect(requested, "requested-host", ALICE)
        changes = {
            "foreign": {"user_id": BOB},
            "sandbox": {"sandbox_provider": "modal", "sandbox_id": uuid.uuid4().hex},
            "revoked": {"account_generation": uuid.uuid4().hex},
        }[host_state]
        with tasks._engine.begin() as conn:
            conn.execute(sa.update(SqlHost).where(SqlHost.host_id == requested).values(**changes))
    path = f"/v1/scheduled-tasks/{original.id}"
    response = await client.patch(path, json={"host_id": requested, "workspace": "/chosen"})
    assert response.status_code in (400, 403, 404), response.text
    assert tasks.get(original.id) == original
    if host_state == "revoked":
        pinned = tasks.update(original.id, host_id=requested)
        assert (await client.patch(path, json={"host_id": requested})).status_code == 403
        assert tasks.get(original.id) == pinned


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bypass", "marked"),
    [
        ("flag-off", False),
        ("flag-off", True),
        ("owner-off", False),
        ("owner-off", True),
        ("factory-on", False),
    ],
)
@pytest.mark.parametrize(
    "reset",
    [
        {"session_id": None},
        {"session_mode": "new"},
        {"workspace": "/new-home"},
        {"state": "active"},
        {"state": "paused"},
        {"prompt": None},
        {"prompt": None, "session_id": None},
        {"name": "Owner edit"},
        {"rrule": "FREQ=HOURLY;INTERVAL=2"},
        {"name": "Completed task edit"},
        {"prompt": "__add_factory_marker__"},
    ],
)
async def test_flagged_edits_preserve_mainline_states_without_beta_reads(
    make: Any, db_uri: str, bypass: str, marked: bool, reset: dict[str, Any]
) -> None:
    # Null edits and completed schedules can otherwise reactivate a sessionless marked task.
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    manager_prompt = tasks.get(task_id).prompt
    adds_marker = reset.get("prompt") == "__add_factory_marker__"
    completed = "rrule" in reset or reset.get("name") == "Completed task edit" or adds_marker
    if "state" in reset:
        tasks.update(task_id, state="paused", session_id=None)
    if "name" in reset:
        tasks.update(task_id, session_id=None)
    if not marked or adds_marker:
        tasks.update(task_id, prompt="An ordinary task")
    if completed:
        tasks.update(task_id, session_id=None, rrule="FREQ=HOURLY;UNTIL=20000101T000000Z")
        assert tasks.complete_schedule(tasks.get(task_id))
    if adds_marker:
        # Trigger changes refresh completed schedules in the real store too.
        tasks.configure_trigger_polling(120)
        reset = {"prompt": manager_prompt if marked else "An ordinary edited task"}
    if bypass == "flag-off":
        _features(app, "-factory,automations_v2")
    elif bypass == "owner-off":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=ALICE, changes={"enabled": False}
        )

    before = tasks.get(task_id)
    with recorded_statements(engines=[sa.Engine]) as statements:
        response = await _edit(client, task_id, reset)
    assert response.status_code == 200, response.text
    current = tasks.get(task_id)
    expected_session = before.session_id if reset == {"prompt": None} else None
    assert current.session_id == expected_session
    ordinary_state = reset.get("state") or (
        "completed" if completed and "rrule" not in reset else "active"
    )
    assert current.state == ("paused" if marked and expected_session is None else ordinary_state)
    assert response.json()["state"] == current.state
    assert not marked or current.state != "active" or current.session_id is not None
    for field, value in reset.items():
        if field == "state":
            continue
        assert getattr(current, field) == (
            before.prompt if field == "prompt" and value is None else value
        )
    assert not any(table.startswith("beta_factory_") for table in _factory_tables(statements))
    if not marked or bypass == "flag-off":
        assert _factory_tables(statements) == set()


@pytest.mark.asyncio
async def test_repair_losing_its_binding_keeps_the_committed_manager(make: Any) -> None:
    # Losing beta authority after a core commit must not roll back accepted task history or state.
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()
    runtime, tasks = app.state.factory, app.state.scheduled_task_store
    task = tasks.get(binding["manager_task_id"])
    tasks.update(task.id, prompt=task.prompt.replace(CHANNEL, "C0OTHER"))
    tasks.create_run(uuid.uuid4().hex, task.id, "succeeded", 1)
    committed = False

    def updated(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal committed
        committed = committed or sql.upper().startswith("UPDATE SCHEDULED_TASKS SET")

    def lose_binding(_conn: Any, _record: Any) -> None:
        nonlocal committed
        if committed:
            committed = False
            runtime.beta.delete_with_claim(
                project, slack_link.BINDING_KIND, binding["id"], claim_kind=slack_link.CLAIM_KIND
            )

    with (
        _sql_hook(tasks._engine, updated, "after_cursor_execute"),
        _sql_hook(tasks._engine, lose_binding, "checkin"),
    ):
        response = await _repair(client, project, binding["id"])
    assert response.status_code == 409, response.text
    assert tasks.get(task.id).state == "active" and len(tasks.list_runs(task.id)[0]) == 1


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
async def test_owner_pause_wins_during_reset(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # Reset must preserve a concurrently accepted pause and discard its unused private session.
    from omnigent.server.routes import _workspace_validation

    app, client, _project_id, _binding, task = await _manager(make)
    runtime, tasks = app.state.factory, app.state.scheduled_task_store
    before, grants = _session_ids(runtime), _owner_session_grants(app)
    reached, release = asyncio.Event(), asyncio.Event()
    stat = _workspace_validation._ask_host_stat

    async def hold_preparation(**fields: Any) -> Any:
        reached.set()
        await asyncio.wait_for(release.wait(), 30)
        return await stat(**fields)

    monkeypatch.setattr(_workspace_validation, "_ask_host_stat", hold_preparation)
    resetting = asyncio.create_task(_edit(client, task.id, {"session_id": None, "prompt": None}))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        assert (await _edit(client, task.id, {"state": "paused"})).status_code == 200
        winner = tasks.get(task.id)
    finally:
        release.set()
        response = await resetting
    assert response.status_code == 409, response.text
    assert tasks.get(task.id) == winner and winner.session_id == task.session_id
    assert _session_ids(runtime) == before and _owner_session_grants(app) == grants
