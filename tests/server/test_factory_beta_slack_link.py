"""The Factory beta Slack link: the owner's link routes, the channel claim and the audit."""

from __future__ import annotations

import json
import uuid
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
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import background
from omnigent.factory.beta import kinds, slack_link
from omnigent.factory.beta.slack_link import SlackLinkBody
from omnigent.factory.beta.store import WORKSPACE_SCOPE
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import _docs, seed_legacy_manager_grant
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
            *args: Any, _base: Any = base, lead_started: bool = True, **kwargs: Any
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
    app.state.host_registry = FakeHostRegistry({host_id})
    # Keep the real routing classifier pointed at this test host registry and store.
    app.state.runner_router._host_registry = app.state.host_registry
    app.state.runner_router._host_store = app.state.host_store

    import asyncio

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


@pytest.mark.asyncio
async def test_only_the_owner_reaches_the_link_routes_and_a_manager_is_refused(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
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
    lead_reads: list[str] = []
    live_router = app.state.factory.live_router_session

    def router_once(current: Any) -> Any:
        lead_reads.append(current.id)
        return live_router(current)

    with monkeypatch.context() as checks:
        checks.setattr(app.state.factory, "live_router_session", router_once)
        assert len((await client.get(links)).json()["data"]) == 2
    assert lead_reads == [project]
    # The page asked for doesn't change which links a repeated request finds.
    assert (await _link(client, project, "C0SECOND")).json() == second

    assert (await client.delete(f"{links}/{linked['id']}")).json()["deleted"] is True
    assert [link["id"] for link in (await client.get(links)).json()["data"]] == [second["id"]]
    assert (await client.delete(f"{links}/{linked['id']}")).status_code == 404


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "opted_in"), [("", True), ("factory", False)], ids=["flag-off", "not-opted-in"]
)
async def test_gated_off_link_routes_run_no_beta_statement(
    make: Any, db_uri: str, features: str, opted_in: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import contextlib

    entered = []
    monkeypatch.setattr(background, "_provider", lambda workspace: entered.append(workspace))
    app, client, project, _ = await make(features, opted_in=opted_in, people=True)
    retention = None
    if not features:
        retention = app.state.factory.start_beta_retention(
            enabled=app.state.factory_background_gate
        )
    try:
        with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
            responses = [
                await _link(client, project),
                await client.get(_links(project)),
                await client.delete(f"{_links(project)}/{uuid.uuid4().hex}"),
                await client.get(f"/v1/projects/{project}/slack/audit"),
                await client.post(f"{_links(project)}/{uuid.uuid4().hex}/repair"),
            ]
        assert [response.status_code for response in responses] == [404] * 5
        assert app.state.scheduled_task_store.list(owner_user_id=ALICE) == []
        assert not any("beta_factory_" in statement for statement in statements)
        assert "beta" not in app.state.factory._stores
        assert entered == []

    finally:
        if retention is not None:
            retention.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await retention


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("people", "durable", "local_owner", "later_page"),
    [
        (True, False, False, False),
        (True, True, False, False),
        (False, False, False, False),
        (False, False, True, False),
        (True, False, False, True),
    ],
)
async def test_link_provisions_one_private_continuing_manager(
    make: Any, durable: bool, people: bool, local_owner: bool, later_page: bool
) -> None:
    """Local and authenticated owners must see and control their manager through Automations."""
    from omnigent.factory.beta.slack_forwarding import factory_target, trigger_config
    from omnigent.factory.beta.slack_manager import SLACK_MANAGER_INTERVAL_MINUTES

    app, client, project, _ = await make(
        "factory", opted_in=True, people=people, local_owner=local_owner
    )
    app.state.picker_curation = replace(
        app.state.picker_curation,
        default_agent_name=None if later_page else "slack-default",
        restrict_to_agent_names=("slack-default",),
    )
    if later_page:
        # Eligible agents beyond page one were missed in review; use the real indexed store.
        from omnigent.db.db_models import SqlAgent

        agents = app.state.agent_store
        selected = agents.get_by_name("slack-default")
        for index in range(100):
            agents.create(uuid.uuid4().hex, f"excluded-{index}", selected.bundle_location)
        with agents._engine.begin() as connection:
            connection.execute(sa.update(SqlAgent).values(created_at=1))
            connection.execute(
                sa.update(SqlAgent).where(SqlAgent.id == selected.id).values(created_at=2)
            )
        assert selected.id not in {item.id for item in agents.list(limit=100, order="asc").data}
    scheduled, removed = [], []
    app.state.scheduled_task_dispatch_enabled = durable
    app.state.scheduled_task_store.configure_dispatch(durable)
    app.state.scheduled_task_scheduler = SimpleNamespace(
        update=lambda task: scheduled.append(task.id),
        remove=removed.append,
        next_run_at=lambda _: None,
    )
    first = await _link(client, project)
    assert first.status_code == 200, first.text
    binding = first.json()
    tasks = app.state.scheduled_task_store
    task = tasks.get(binding["manager_task_id"])
    _mount_automations(app)
    listed = await client.get("/v1/scheduled-tasks")
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()["scheduled_tasks"]] == [task.id]
    assert (await client.get(f"/v1/scheduled-tasks/{task.id}")).status_code == 200
    if durable:
        # Cloning and sharing must preserve one private poller per link.
        cloned = await client.post(f"/v1/scheduled-tasks/{task.id}/clone")
        assert cloned.status_code == 400, cloned.text
        enabled = app.state.factory._may_be_enabled
        try:
            for factory_on in (True, False):
                app.state.factory._may_be_enabled = lambda factory_on=factory_on: factory_on
                with recorded_statements(engines=[app.state.factory.beta._engine]) as statements:
                    shared = await client.put(
                        f"/v1/scheduled-tasks/{task.id}/permissions",
                        json={"user_id": BOB, "level": 1},
                    )
                assert shared.status_code == 403 and "must remain private" in shared.text, (
                    shared.text
                )
                assert statements == []
                cloned = await client.post(f"/v1/scheduled-tasks/{task.id}/clone")
                assert cloned.status_code == 400, cloned.text
        finally:
            app.state.factory._may_be_enabled = enabled
        assert app.state.permission_store.list_for_scheduled_task(task.id)[0] == []
        assert app.state.permission_store.get(BOB, task.session_id) is None
    assert task.user_id == (ALICE if people else None) and task.project_id is None
    assert app.state.agent_store.get(task.agent_id).name == "slack-default"
    assert task.session_mode == "continue" and task.session_id is not None
    from omnigent.factory.beta.slack_manager import _usable_manager_session
    from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL

    assert _usable_manager_session(app.state.factory, task) == task.session_id
    source = app.state.factory.conversation_store.get_conversation(task.session_id)
    assert source.labels[MANAGER_TARGET_LABEL] == f"{project}:{binding['id']}"
    assert task.host_id == source.host_id
    if durable:
        from unittest.mock import AsyncMock

        from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler

        tasks.configure_dispatch(True)
        due = tasks.get(task.id)
        owned = AsyncMock(side_effect=lambda keys: [str(task.workspace_id)])
        fire = AsyncMock()
        scheduler = PersistentTaskScheduler(
            tasks, fire, AsyncMock(), owned_hosts=owned, now=lambda: due.next_run_at
        )
        try:
            await scheduler.poll_once()
            if scheduler._recovery is not None:
                await scheduler._recovery
            assert owned.called
            assert any(source.host_id in call.args[0] for call in owned.call_args_list)
            assert tasks.list_runs(task.id)[0] == []
            fire.assert_not_called()
        finally:
            await scheduler.stop()
    assert task.rrule == f"FREQ=MINUTELY;INTERVAL={SLACK_MANAGER_INTERVAL_MINUTES}"
    assert factory_target(task.prompt) == (project, binding["id"])
    config = trigger_config(task.prompt)
    assert config["scope"] == CHANNEL and config["linkBack"] is False
    assert "at most 10 threads" in task.prompt
    assert binding["manager_state"] == "active"
    assert (await _link(client, project)).json() == binding
    assert len(tasks.list(owner_user_id=ALICE if people else None)) == 1
    audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
    assert [row["action"] for row in audit] == ["linked", "manager_created"]

    assert scheduled == ([] if durable else [task.id, task.id])
    if not people:
        task_path = f"/v1/scheduled-tasks/{task.id}"
        assert (await client.patch(task_path, json={"state": "paused"})).status_code == 200
        reset = await client.patch(task_path, json={"session_id": None})
        assert reset.status_code == 200, reset.text
        assert tasks.get(task.id).session_id not in (None, task.session_id)
        repaired = await client.post(f"{_links(project)}/{binding['id']}/repair")
        assert repaired.status_code == 200, repaired.text
        assert repaired.json()["manager_state"] == "paused"
        assert (await client.patch(task_path, json={"state": "active"})).status_code == 200
    assert (await client.delete(f"{_links(project)}/{binding['id']}")).status_code == 200
    assert removed == ([] if durable else [task.id])

    assert (await client.get(f"/v1/scheduled-tasks/{task.id}")).status_code == 404
    assert (await client.get("/v1/scheduled-tasks")).json()["scheduled_tasks"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift",
    [
        "paused",
        "worktree",
        "scope",
        "scope-no-discovery",
        "deleted",
        "deleted-kept-row",
        "deleted-stale-grants",
        "completed",
        "new-mode",
        "missing-session",
        "moved-continuation",
        "wrong-target-label",
        "retargeted-associated",
        "context-full",
        "archived-worktree",
        "offline-host",
        "failed-update",
        "lost-binding",
    ],
)
async def test_manager_drift_is_visible_and_repairable(
    make: Any, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.beta.slack_forwarding import factory_target

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    if drift == "lost-binding":
        tasks.create_run(uuid.uuid4().hex, task_id, "succeeded", 1)
        update = tasks.update
        get_doc = app.state.factory.beta.get_doc
        changed = False

        def update_then_lose(task_id: str, **kwargs: Any) -> Any:
            nonlocal changed
            result = update(task_id, **kwargs)
            if "prompt" in kwargs:
                changed = True
            return result

        def lose_binding(*args: Any, **kwargs: Any) -> Any:
            return None if changed else get_doc(*args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(tasks, "update", update_then_lose)
            fault.setattr(app.state.factory.beta, "get_doc", lose_binding)
            failed = await client.post(f"{_links(project)}/{binding['id']}/repair")
        assert failed.status_code == 409, failed.text
        assert tasks.get(task_id) is not None
        assert tasks.get(task_id).state == "active"
        assert len(tasks.list_runs(task_id)[0]) == 1
        return
    if drift == "retargeted-associated":
        # Repair must not reclaim a task accepted by another link, including its continuation.
        from omnigent.factory.beta.slack_manager import manager_configuration

        _mount_automations(app)
        other = (await _link(client, project, "C0OTHER")).json()
        updated = await client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"prompt": manager_configuration(project, other["id"], "C0OTHER")["prompt"]},
        )
        assert updated.status_code == 200, updated.text
        associated = await client.put(
            f"{_links(project)}/{other['id']}/manager", json={"task_id": task_id}
        )
        assert associated.status_code == 200, associated.text
        accepted_task = tasks.get(task_id)
        accepted_session = app.state.factory.conversation_store.get_conversation(
            accepted_task.session_id
        )
    elif drift == "wrong-target-label":
        # A conflicting trusted label refuses forwarding even if the task otherwise matches.
        from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL

        labelled = tasks.get(task_id)
        app.state.factory.conversation_store.set_labels(
            labelled.session_id, {MANAGER_TARGET_LABEL: f"{project}:{uuid.uuid4().hex}"}
        )
    elif drift == "deleted-stale-grants":
        from omnigent.server.auth import LEVEL_READ

        _mount_automations(app)
        # Real deletion can purge the task before best-effort grant cleanup runs.
        seed_legacy_manager_grant(app.state.permission_store, task_id, BOB, LEVEL_READ)
        tasks.delete(task_id)
        assert tasks.get(task_id) is None
        assert app.state.permission_store.list_for_scheduled_task(task_id)[0]
        assert (
            await client.get(f"/v1/scheduled-tasks/{task_id}", headers=BOB_HEADERS)
        ).status_code == 404
    elif drift in ("deleted", "deleted-kept-row"):
        if drift == "deleted-kept-row":
            # A bounded history purge can leave a real deleted row for Repair to replace.
            tasks.create_run(uuid.uuid4().hex, task_id, "succeeded", 1)
        tasks.delete(task_id, drain_history=drift == "deleted")
        if drift == "deleted-kept-row":
            assert tasks.get(task_id).state == "deleted"
    elif drift == "completed":
        tasks.update(task_id, rrule="FREQ=HOURLY;UNTIL=20000101T000000Z")
        assert tasks.complete_schedule(tasks.get(task_id))
        assert tasks.get(task_id).state == "completed"
    elif drift in ("scope", "scope-no-discovery"):
        task = tasks.get(task_id)
        tasks.update(task_id, prompt=task.prompt.replace(CHANNEL, "C0OTHER"))
        if drift == "scope-no-discovery":
            # Picker changes must not block repair of a usable continuation.
            kept_agent, kept_session = task.agent_id, task.session_id
            app.state.picker_curation = replace(
                app.state.picker_curation,
                default_agent_name=None,
                restrict_to_agent_names=("no-installed-agent",),
            )
    elif drift == "new-mode":
        tasks.update(task_id, session_mode="new")
    elif drift == "moved-continuation":
        before_move = tasks.get(task_id)
        app.state.factory.conversation_store.set_host_id(
            before_move.session_id, uuid.uuid4().hex, workspace="/moved/workspace"
        )
    elif drift == "archived-worktree":
        # Repairing session health must retain the owner's repository on the same host.
        from omnigent.server.routes import _host_worktree

        before_repair = tasks.update(task_id, workspace="/repo", base_branch="HEAD")
        app.state.factory.conversation_store.update_conversation(
            before_repair.session_id, archived=True
        )

        async def host_worktree(**_fields: Any) -> Any:
            return _host_worktree.CreatedWorktree("/repo-worktrees/repaired", "repaired")

        monkeypatch.setattr(_host_worktree, "create_worktree_on_host", host_worktree)
    elif drift == "context-full":
        # Durable failure labels must agree with manager health; dispatch already refuses them.
        exhausted = tasks.get(task_id)
        app.state.factory.conversation_store.set_labels(
            exhausted.session_id,
            {
                "omnigent.last_task_error_code": "context_length_exceeded",
                "omnigent.last_task_error_message": "Context limit reached",
            },
        )
    elif drift == "worktree":
        from omnigent.server.routes._host_worktree import (
            WORKTREE_ROOT_LABEL_KEY,
            worktree_root_fingerprint,
        )
        from omnigent.stores.conversation_store import SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY

        original = tasks.get(task_id)
        source_id, kept_host = original.session_id, original.host_id
        conversations = app.state.factory.conversation_store
        conversations.set_host_id(
            source_id, kept_host, workspace="/repo-worktrees/kept", git_branch="kept"
        )
        conversations.set_labels(
            source_id,
            {
                WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint("/repo-worktrees/kept"),
                SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint("/repo"),
            },
        )
        tasks.update(task_id, state="paused", workspace="/repo", base_branch="HEAD")
    elif drift in (
        "missing-session",
        "offline-host",
        "failed-update",
    ):
        tasks.update(task_id, session_id=uuid.uuid4().hex)
        if drift == "offline-host":
            offline_host = uuid.uuid4().hex
            online_host = app.state.host_store.list_hosts(ALICE)[0].host_id
            tasks.update(task_id, host_id=offline_host, workspace="/old/home", base_branch="HEAD")
    else:
        from omnigent.server.auth import LEVEL_OWNER
        from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

        source_id = app.state.factory.conversation_store.create_conversation(
            agent_id=tasks.get(task_id).agent_id,
            labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id},
        ).id
        app.state.permission_store.grant(ALICE, source_id, LEVEL_OWNER)
        from tests.server.integration.test_scheduled_tasks_routes import _register_host

        kept_host = uuid.uuid4().hex
        _register_host(app, kept_host, ALICE)
        app.state.host_registry.online.add(kept_host)
        app.state.factory.conversation_store.set_host_id(
            source_id, kept_host, workspace="/kept/home"
        )
        tasks.update(
            task_id,
            state="paused",
            session_id=source_id,
            host_id=kept_host,
            workspace="/kept/home",
        )
    if drift in ("paused", "worktree"):
        original_agent_id = tasks.get(task_id).agent_id
        original_agent = app.state.agent_store.get(original_agent_id)
        app.state.agent_store.create(
            uuid.uuid4().hex, "changed-default", original_agent.bundle_location
        )
        app.state.picker_curation = replace(
            app.state.picker_curation, default_agent_name="changed-default"
        )
    visible = next(
        row
        for row in (await client.get(_links(project))).json()["data"]
        if row["id"] == binding["id"]
    )
    assert visible["manager_state"] == (
        "paused" if drift in ("paused", "worktree") else "needs_repair"
    )
    if drift == "failed-update":
        update = tasks.update

        def refuse_configuration(task_id: str, **kwargs: Any) -> Any:
            if "prompt" in kwargs:
                raise OmnigentError("Configuration failed", code=ErrorCode.CONFLICT)
            return update(task_id, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(tasks, "update", refuse_configuration)
            failed = await client.post(f"{_links(project)}/{binding['id']}/repair")
        assert failed.status_code == 409, failed.text
        assert tasks.get(task_id).state == "active"
        assert (await client.get(_links(project))).json()["data"][0][
            "manager_state"
        ] == "needs_repair"
    repaired = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["manager_state"] == (
        "paused" if drift in ("paused", "worktree") else "active"
    )
    task = tasks.get(repaired.json()["manager_task_id"])
    if drift == "retargeted-associated":
        from omnigent.factory.beta.slack_forwarding import forwarding_destination

        assert task.id != accepted_task.id
        assert tasks.get(accepted_task.id) == accepted_task
        assert (
            app.state.factory.conversation_store.get_conversation(accepted_session.id)
            == accepted_session
        )
        for manager, channel in ((task, CHANNEL), (accepted_task, "C0OTHER")):
            source = app.state.factory.conversation_store.get_conversation(manager.session_id)
            destination = forwarding_destination(app.state.factory, tasks, source)
            assert destination is not None and destination.session_id
            assert channel in destination.context
    if drift == "wrong-target-label":
        assert task.session_id != labelled.session_id
    if drift == "deleted-stale-grants":
        for suffix in ("", "/runs"):
            denied = await client.get(
                f"/v1/scheduled-tasks/{task.id}{suffix}", headers=BOB_HEADERS
            )
            assert denied.status_code == 404, denied.text
        assert task.id != task_id
    if drift == "deleted-kept-row":
        assert task.id != task_id
    assert task.state == ("paused" if drift in ("paused", "worktree") else "active")
    assert task.session_mode == "continue"
    if drift in ("paused", "worktree"):
        assert task.session_id == source_id
        assert task.agent_id == original_agent_id
        assert (task.host_id, task.workspace) == (
            kept_host,
            "/repo" if drift == "worktree" else "/kept/home",
        )
    assert factory_target(task.prompt) == (project, binding["id"])
    assert CHANNEL in task.prompt
    if drift == "scope-no-discovery":
        assert (task.agent_id, task.session_id) == (kept_agent, kept_session)
    if drift == "moved-continuation":
        assert task.session_id != before_move.session_id
        assert task.host_id == before_move.host_id
    if drift == "archived-worktree":
        assert (task.host_id, task.workspace, task.base_branch) == (
            before_repair.host_id,
            "/repo",
            "HEAD",
        )
        assert task.session_id not in (None, before_repair.session_id)
        continued = app.state.factory.conversation_store.get_conversation(task.session_id)
        assert continued.workspace == "/repo-worktrees/repaired"
    if drift == "context-full":
        assert task.id == exhausted.id and task.state == exhausted.state
        assert task.session_id != exhausted.session_id
    if drift == "completed":
        assert task.rrule == "FREQ=MINUTELY;INTERVAL=60"
    if drift == "offline-host":
        from omnigent.server.scheduled import fire
        from tests.server.scheduled.test_fire import (
            FakeAgentStore,
            FakeHostRegistry,
            FakeHostStore,
            FakeScheduledTaskStore,
            _deps,
            _drain,
            _FakeAgent,
            _FakeHost,
        )

        prepared_source = app.state.factory.conversation_store.get_conversation(task.session_id)
        assert task.host_id == prepared_source.host_id
        assert (task.workspace, task.base_branch) == (None, None)
        fired = FakeScheduledTaskStore(rows={task.id: task})
        launched: list[Any] = []

        async def home(deps: Any, host_id: str) -> str:
            assert host_id == online_host
            return "/home/owner"

        async def launch(conv: Any, effective: Any) -> None:
            launched.append((conv, effective))

        monkeypatch.setattr(fire, "_resolve_default_workspace", home)
        deps = _deps(
            fired,
            conversation_store=app.state.factory.conversation_store,
            permission_store=app.state.permission_store,
            agent_store=FakeAgentStore({task.agent_id: _FakeAgent(task.agent_id)}),
            host_store=FakeHostStore(
                {
                    offline_host: _FakeHost(offline_host, ALICE),
                    online_host: _FakeHost(online_host, ALICE),
                }
            ),
            host_registry=FakeHostRegistry({online_host}),
        )
        await fire.build_on_fire(deps, launch_dispatch=launch)(task.workspace_id, task.id)
        await _drain()
        assert len(launched) == 1
        assert launched[0][0].host_id == online_host
        assert launched[0][0].workspace == "/home/owner"
        assert fired.runs[0]["status"] == "succeeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["damaged", "hold", "binding", "delete", "grants", "none"])
async def test_unlink_stops_before_removing_and_failed_stop_keeps_both(
    make: Any,
    monkeypatch: pytest.MonkeyPatch,
    db_uri: str,
    failure: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.server.auth import LEVEL_READ

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    path = f"{_links(project)}/{binding['id']}"
    if failure == "damaged":
        from tests.factory._beta_helpers import _damage

        _damage(db_uri, project, slack_link.BINDING_KIND)
        assert (await client.delete(path, headers=BOB_HEADERS)).status_code == 404
        assert (await client.delete(path)).status_code == 200
        assert _docs(db_uri, project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code) == {}
        audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
        assert (audit[-1]["action"], audit[-1]["actor"], audit[-1]["binding_id"]) == (
            "unlinked",
            ALICE,
            binding["id"],
        )
        return
    tasks.create_run(uuid.uuid4().hex, task_id, "succeeded", 1)
    permissions = app.state.permission_store
    seed_legacy_manager_grant(permissions, task_id, BOB, LEVEL_READ)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OmnigentError("Operation failed", code=ErrorCode.CONFLICT)

    with monkeypatch.context() as fault:
        if failure == "hold":
            fault.setattr(app.state.factory.beta, "cleanup_claim_metadata", refuse)
        elif failure == "binding":
            fault.setattr(app.state.factory.beta, "delete_with_claim", refuse)
        elif failure == "delete":
            fault.setattr(tasks, "delete", refuse)
        elif failure == "grants":
            fault.setattr(permissions, "delete_for_scheduled_task", refuse)
        response = await client.delete(path)
    if failure in ("hold", "binding", "delete"):
        assert response.status_code == 409, response.text
        if failure == "binding":
            # Retirement committed first; the kept reference still makes unlink retryable.
            assert tasks.get(task_id) is None
        else:
            assert tasks.get(task_id).state == "active"
            assert len(tasks.list_runs(task_id)[0]) == 1
        kept = (await client.get(_links(project))).json()["data"][0]
        assert kept["id"] == binding["id"] and kept["manager_task_id"] == task_id
        if failure == "delete":
            failed_audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
            assert failed_audit[-1]["action"] == "manager_removal_failed"
        assert (await client.delete(path)).status_code == 200
    else:
        assert response.status_code == 200, response.text
        assert tasks.get(task_id) is None
        assert bool(permissions.list_for_scheduled_task(task_id)[0]) == (failure == "grants")
        if failure == "grants":
            assert "grant cleanup" in caplog.text
    audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
    expected = "manager_removed_grant_cleanup_failed" if failure == "grants" else "manager_removed"
    assert [row["action"] for row in audit if row.get("manager_task_id") == task_id][
        -1
    ] == expected
    assert (await client.get(_links(project))).json()["data"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition", ["readable", "shared", "damaged", "unsupported", "cipher-outage", "two-pages"]
)
async def test_deleted_project_sweep_stops_manager_before_discarding_link(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    from omnigent.factory.beta.slack_manager import stop_deleted_project_managers
    from omnigent.factory.beta.workers import Pacing, run_sweep

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    if condition == "two-pages":
        # A second binding page must make progress without losing unprocessed authority.
        second = (await _link(client, project, "C0SECOND")).json()
        # Keep the real cursor query, with one binding per page.
        read_page = app.state.factory.beta.list_docs_after_gate

        def one_binding(*args: Any, **kwargs: Any) -> Any:
            return read_page(*args, **{**kwargs, "limit": 1})

        monkeypatch.setattr(app.state.factory.beta, "list_docs_after_gate", one_binding)
        assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=ALICE)
        clock = [0.0]

        def prepare_page(project_id: str) -> None:
            try:
                stop_deleted_project_managers(app.state.factory, project_id)
            finally:
                clock[0] += 1

        for sweep in range(4):
            run_sweep(
                app.state.factory.beta,
                holder="paged-slack-manager",
                before_delete=prepare_page,
                pacing=Pacing(budget_seconds=0.5, pause_seconds=0, slow_batch_seconds=10),
                monotonic=lambda: clock[0],
                sleep=lambda _seconds: None,
            )
            remaining = [tasks.get(key) for key in (task_id, second["manager_task_id"])]
            if sweep == 0:
                assert sum(task is None for task in remaining) == 1
                assert (
                    len(_docs(db_uri, project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code)) == 2
                )
            else:
                assert remaining == [None, None]
            if not _docs(db_uri, project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code):
                break
        assert not _docs(db_uri, project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code)
        return
    if condition in ("damaged", "unsupported"):
        from tests.factory._beta_helpers import _damage

        payload = app.state.factory.beta.get_doc(
            project, slack_link.BINDING_KIND, binding["id"]
        ).payload
        _damage(
            db_uri,
            project,
            slack_link.BINDING_KIND,
            {**payload, "v": 2} if condition == "unsupported" else None,
        )
        assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=ALICE)
        for _ in range(2):
            run_sweep(
                app.state.factory.beta,
                holder="damaged-slack-manager",
                before_delete=lambda project_id: stop_deleted_project_managers(
                    app.state.factory, project_id
                ),
            )
        with get_or_create_engine(db_uri).connect() as connection:
            assert (
                connection.scalar(
                    sa.select(sa.func.count())
                    .select_from(SqlBetaFactoryDoc)
                    .where(SqlBetaFactoryDoc.project_id == project)
                )
                == 0
            )
        assert (
            tasks.get(task_id).state == "active"
        )  # Never interpret an unknown payload's task fields.
        return
    if condition == "shared":
        from omnigent.factory.beta import slack_manager
        from omnigent.server.auth import LEVEL_READ

        monkeypatch.setattr(slack_manager, "MANAGER_GRANT_PAGE_SIZE", 2, raising=False)
        for index in range(9):
            grantee = f"viewer{index}@example.com"
            app.state.permission_store.ensure_user(grantee)
            seed_legacy_manager_grant(app.state.permission_store, task_id, grantee, LEVEL_READ)
        original_stop = slack_manager.stop_manager

        def bounded_stop(*args: Any, **kwargs: Any) -> Any:
            before = len(app.state.permission_store.list_for_scheduled_task(task_id)[0])
            try:
                return original_stop(*args, **kwargs)
            finally:
                after = len(app.state.permission_store.list_for_scheduled_task(task_id)[0])
                assert 0 <= before - after <= 2
                if tasks.get(task_id) is None and after:
                    assert (
                        app.state.factory.beta.get_doc_after_gate(
                            project, slack_link.BINDING_KIND, binding["id"]
                        )
                        is not None
                    )

        monkeypatch.setattr(slack_manager, "stop_manager", bounded_stop)
    monkeypatch.setattr(tasks, "_cleanup_batch_size", 2)
    # No persistent scheduler participates: repeated retention passes must finish cleanup.
    app.state.scheduled_task_dispatch_enabled = False
    for scheduled_at in range(5):
        tasks.create_run(uuid.uuid4().hex, task_id, "succeeded", scheduled_at)
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=ALICE)
    if condition == "cipher-outage":
        healthy = (await client.post("/v1/projects", json={"name": "Other project"})).json()["id"]
        SqlAlchemyFactorySettingsStore(db_uri).update(
            healthy, actor_user_id=ALICE, changes={"enabled": True}
        )
        from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
        from tests.server.helpers import create_test_session

        healthy_lead = (await create_test_session(client))["id"]
        conversations = app.state.factory.conversation_store
        conversations.set_conversation_project(healthy_lead, healthy)
        conversations.set_host_id(
            healthy_lead, tasks.get(task_id).host_id, workspace="/home/owner"
        )
        conversations.set_labels(healthy_lead, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
        assert app.state.factory.identities.set_active_session(
            healthy, LEAD_IDENTITY_UUID, healthy_lead
        )
        healthy_binding = (await _link(client, healthy, "C0HEALTHY")).json()
        assert SqlAlchemyProjectStore(db_uri).delete(healthy, user_id=ALICE)
        read_bindings = app.state.factory.beta.list_docs_after_gate

        def cipher_outage(project_id: str, *args: Any, **kwargs: Any) -> Any:
            if project_id == project:
                raise envelope.EnvelopeCipherUnavailableError("private cipher details")
            return read_bindings(project_id, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(app.state.factory.beta, "list_docs_after_gate", cipher_outage)
            run_sweep(
                app.state.factory.beta,
                holder="cipher-slack-manager",
                before_delete=lambda project_id: stop_deleted_project_managers(
                    app.state.factory, project_id
                ),
            )
        assert _docs(db_uri, project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code)
        assert tasks.get(task_id).state == "active"
        assert len(tasks.list_runs(task_id)[0]) == 5
        assert not _docs(db_uri, healthy, kinds.DOC_KINDS[slack_link.BINDING_KIND].code)
        assert tasks.get(healthy_binding["manager_task_id"]) is None
    delete = tasks.delete
    stopped: list[str] = []

    def stop_while_bound(task_id: str, **kwargs: Any) -> bool:
        assert (
            app.state.factory.beta.get_doc_after_gate(
                project, slack_link.BINDING_KIND, binding["id"]
            )
            is not None
        )
        stopped.append(task_id)
        before = len(tasks.list_runs(task_id)[0])
        removed = delete(task_id, **kwargs)
        assert len(tasks.list_runs(task_id)[0]) == max(0, before - 2)
        return removed

    monkeypatch.setattr(tasks, "delete", stop_while_bound)
    for sweep in range(10 if condition == "shared" else 4):
        run_sweep(
            app.state.factory.beta,
            holder="slack-manager-test",
            before_delete=lambda project_id: stop_deleted_project_managers(
                app.state.factory, project_id
            ),
        )
        if sweep == 0:
            assert tasks.list_runs(task_id)[0]  # The doc and event walks may each visit it once.
        task = tasks.get(task_id)
        if task is not None:
            assert task.state == "deleted" and task.next_run_at is None
            assert (
                app.state.factory.beta.get_doc_after_gate(
                    project, slack_link.BINDING_KIND, binding["id"]
                )
                is not None
            )
    assert stopped == [task_id] * (5 if condition == "shared" else 4)
    assert app.state.permission_store.list_for_scheduled_task(task_id)[0] == []
    assert tasks.get(task_id) is None
    assert (
        app.state.factory.beta.list_docs_after_gate(project, slack_link.BINDING_KIND).items == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", ["beta", "owner", "agent", "missing-default"])
async def test_manager_setup_gate_refuses_before_creating_tasks(make: Any, closed: str) -> None:
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    if closed == "missing-default":
        app.state.picker_curation = replace(
            app.state.picker_curation, default_agent_name="missing"
        )
    if closed == "beta":
        app.state.factory._beta_ready = lambda: False
    if closed == "owner":
        app.state.factory._enabled_for = lambda _owner: False
    headers = {ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex} if closed == "agent" else {}
    paths = [_links(project), f"{_links(project)}/{uuid.uuid4().hex}/repair"]
    for path in paths:
        response = await client.post(
            path, json={"channel_id": CHANNEL} if path == paths[0] else {}, headers=headers
        )
        assert response.status_code == (
            403
            if closed == "agent"
            else 400
            if closed == "missing-default" and path == paths[0]
            else 404
        ), response.text
    assert app.state.scheduled_task_store.list(owner_user_id=ALICE) == []
    assert _claim(app) is None


@pytest.mark.asyncio
async def test_manager_reservation_cannot_overwrite_a_changed_association(make: Any) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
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
    assert (
        store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload["manager_task_id"]
        == binding["manager_task_id"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "rollback-pause",
        "retargeted",
        "retargeted-associate",
        "retirement-takeover",
        "edit-before-retire",
        "preflight",
        "bookkeeping-auto",
        "bookkeeping-manual",
    ],
)
async def test_unlink_preserves_accepted_manager_changes(
    make: Any, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlink must not reactivate, delete or retire configuration accepted from the owner."""
    import asyncio
    import threading

    from omnigent.factory.beta.slack_manager import manager_configuration

    app, client, project, _ = await make("factory", opted_in=True, people=True)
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
        updated = await client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"prompt": manager_configuration(project, other["id"], "C0OTHER")["prompt"]},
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
            edited = await client.patch(
                f"/v1/scheduled-tasks/{replacement_id}",
                json={"prompt": manager_configuration(project, binding["id"], CHANNEL)["prompt"]},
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
                monkeypatch.setattr(store, "_clock", lambda: started + 10 * 60 + 1)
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
            edited = await client.patch(f"/v1/scheduled-tasks/{task_id}", json=patch)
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
@pytest.mark.parametrize("operation", ["unlink", "repair"])
async def test_unlink_recovers_an_abandoned_manager_operation_after_ten_minutes(
    make: Any, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()
    store, tasks = app.state.factory.beta, app.state.scheduled_task_store
    started = int(store.now())
    marker = {"token": uuid.uuid4().hex, "started_at": started}
    assert store.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {"manager_operation": marker},
        claim_kind=slack_link.CLAIM_KIND,
    )
    path = f"{_links(project)}/{binding['id']}"

    async def changing() -> httpx.Response:
        return await (
            client.delete(path) if operation == "unlink" else client.post(f"{path}/repair")
        )

    assert (await changing()).status_code == 409
    held = (await client.get(_links(project))).json()["data"][0]
    assert held["manager_state"] == "needs_repair" and "held" in held["manager_reason"]
    assert tasks.get(binding["manager_task_id"]).state == "active"
    assert (
        store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload["manager_operation"]
        == marker
    )
    monkeypatch.setattr(store, "_clock", lambda: started + 10 * 60 + 1)
    stale = (await client.get(_links(project))).json()["data"][0]
    assert "previous repair did not finish" in stale["manager_reason"].lower()
    from omnigent.factory.beta.slack_manager import pause_unbound_manager

    before = tasks.get(binding["manager_task_id"])
    assert "held" in pause_unbound_manager(
        app.state.factory, tasks, before, (project, binding["id"])
    )
    assert tasks.get(before.id) == before
    removed = await changing()
    assert removed.status_code == 200, removed.text
    if operation == "repair":
        current = store.get_doc(project, slack_link.BINDING_KIND, binding["id"])
        assert current.payload["manager_operation"] is None
        assert tasks.get(current.payload["manager_task_id"]).state == "active"
        return
    assert store.get_doc(project, slack_link.BINDING_KIND, binding["id"]) is None
    task = tasks.get(binding["manager_task_id"])
    assert task is None or task.state == "deleted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,operation_fails",
    [
        ("quota", False),
        ("quota", True),
        ("storage", False),
        ("storage", True),
        ("unlink-quota", False),
    ],
)
async def test_manager_operation_release_preserves_the_result(
    make: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    operation_fails: bool,
) -> None:
    from omnigent.factory.beta.store import BetaRateLimitError

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()
    store = app.state.factory.beta
    primary = OmnigentError("Original operation failed", code=ErrorCode.CONFLICT)

    def exhausted(*args: Any, **kwargs: Any) -> Any:
        raise BetaRateLimitError("Write quota exhausted", retry_after_seconds=1)

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise sa.exc.OperationalError("private database detail", {}, Exception())

    def operate() -> None:
        with slack_link.manager_operation(store, project, binding["id"]):
            fault.setattr(store, "_take_write", exhausted)
            if failure == "storage":
                fault.setattr(store, "_write", unavailable)
            if operation_fails:
                raise primary

    with monkeypatch.context() as fault:
        if failure == "unlink-quota":
            # Deletion must remain available even when new metadata writes are rate limited.
            fault.setattr(store, "_take_write", exhausted)
            response = await client.delete(f"{_links(project)}/{binding['id']}")
            assert response.status_code == 200, response.text
            assert store.get_doc(project, slack_link.BINDING_KIND, binding["id"]) is None
            assert app.state.scheduled_task_store.get(binding["manager_task_id"]) is None
            return
        if operation_fails:
            with pytest.raises(OmnigentError) as raised:
                operate()
            assert raised.value is primary
        else:
            operate()
    if failure == "quota":
        assert (
            store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload[
                "manager_operation"
            ]
            is None
        )
        with slack_link.manager_operation(store, project, binding["id"]):
            pass
    else:
        assert "Could not release the Slack manager operation" in caplog.text
        assert "private database detail" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("creation", ["refused", "committed", "consumed-absent", "legacy-absent"])
async def test_link_retries_a_failed_initial_manager_creation(
    make: Any, monkeypatch: pytest.MonkeyPatch, creation: str
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    tasks = app.state.scheduled_task_store
    create = tasks.create
    attempted: list[str] = []
    creation_args = []

    def fail_once(task_id: str, *args: Any, **kwargs: Any) -> Any:
        attempted.append(task_id)
        creation_args.append((args, kwargs))
        if len(attempted) == 1:
            raise OmnigentError("Try linking again", code=ErrorCode.CONFLICT)
        return create(task_id, *args, **kwargs)

    monkeypatch.setattr(tasks, "create", fail_once)
    first = await _link(client, project)
    assert first.status_code == 200, first.text
    assert first.json()["manager_state"] == "needs_repair"
    assert first.json()["manager_reason"] == "Try linking again"
    if creation != "refused":
        if creation == "committed":
            # A lost response can leave the consumed reservation's task durably created.
            args, fields = creation_args[0]
            create(attempted[0], *args, **fields)
        assert app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            first.json()["id"],
            {"manager_creation_pending": None if creation == "legacy-absent" else False},
            claim_kind=slack_link.CLAIM_KIND,
        )
    retried = (
        await client.post(f"{_links(project)}/{first.json()['id']}/repair")
        if creation == "committed"
        else await _link(client, project)
    )
    assert retried.status_code == 200, retried.text
    if creation in ("refused", "committed"):
        assert attempted == [retried.json()["manager_task_id"]] * (
            1 if creation == "committed" else 2
        )
    else:
        assert attempted[0] != attempted[1] == retried.json()["manager_task_id"]
    # Adoption keeps the task's intended state; the marker held polling until attachment.
    assert retried.json()["manager_state"] == "active"
    assert tasks.get(retried.json()["manager_task_id"]).session_id is not None
    assert len(tasks.list(owner_user_id=ALICE)) == 1
    assert len((await client.get(_links(project))).json()["data"]) == 1


def test_server_manager_prompt_matches_editor_fixture() -> None:
    from omnigent.factory.beta.slack_manager import manager_configuration

    configuration = manager_configuration("1" * 32, "2" * 32, "C0FACTORY")
    fixture = (
        Path(__file__).resolve().parents[2]
        / "web/src/components/scheduled/__fixtures__/factorySlackManager.json"
    )
    assert configuration == json.loads(fixture.read_text())
    header, body = configuration["prompt"].split("\n", 1)
    assert body.startswith("This automation watches Slack and starts one Omnigent session")
    assert (
        len(
            json.loads(header.removeprefix("<!-- omnigent-trigger v1 ").removesuffix(" -->"))[
                "fingerprint"
            ]
        )
        == 14
    )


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
    import asyncio

    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.server.routes import _workspace_validation

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    original = tasks.get(binding["manager_task_id"])
    app.state.factory.conversation_store.update_conversation(original.session_id, archived=True)
    if owner_action.startswith("attach-"):
        # A stalled final beta validation must not hold a core task lock.
        import threading

        reached, release = threading.Event(), threading.Event()
        armed, blocked = False, False
        locked_threads: set[int] = set()
        stat = _workspace_validation._ask_host_stat

        async def arm_after_host(**fields: Any) -> Any:
            nonlocal armed
            result = await stat(**fields)
            armed = True
            return result

        def core_lock(
            _conn: Any, _cursor: Any, sql: str, _params: Any, context: Any, *_args: Any
        ) -> None:
            if not threading.current_thread().name.startswith("factory-slack-manager"):
                return
            statement = context.compiled.statement if context.compiled is not None else None
            if sql.strip().upper() == "BEGIN IMMEDIATE" or (
                "scheduled_tasks" in sql
                and getattr(statement, "_for_update_arg", None) is not None
            ):
                locked_threads.add(threading.get_ident())

        def core_finished(_conn: Any) -> None:
            locked_threads.discard(threading.get_ident())

        def stall_validation(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            nonlocal blocked
            assert threading.get_ident() not in locked_threads, "Beta I/O held a core task lock"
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
        core = tasks._engine
        sa.event.listen(core, "before_cursor_execute", core_lock)
        sa.event.listen(core, "commit", core_finished)
        sa.event.listen(core, "rollback", core_finished)
        sa.event.listen(engine, "before_cursor_execute", stall_validation)
        repairing = asyncio.create_task(client.post(f"{_links(project)}/{binding['id']}/repair"))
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
                sa.event.remove(core, "before_cursor_execute", core_lock)
                sa.event.remove(core, "commit", core_finished)
                sa.event.remove(core, "rollback", core_finished)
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
        from omnigent.server.auth import LEVEL_READ

        seed_legacy_manager_grant(app.state.permission_store, original.id, BOB, LEVEL_READ)
    other = None
    if owner_action in ("replacement-retarget-expired", "new-retarget"):
        other = (await _link(client, project, "C0OTHER")).json()
    before_grants = {
        grant.conversation_id for grant in app.state.permission_store.list_for_user(ALICE)
    }
    conversations = app.state.factory.conversation_store
    before_sessions = {row.id for row in conversations.list_conversations(limit=100).data}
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

    import threading

    release_database = threading.Event()
    beta_engine = app.state.factory.beta._engine
    loop = asyncio.get_running_loop()

    def hold_lease_checkout(*_args: Any) -> None:
        nonlocal blocked
        if not blocked and threading.current_thread().name.startswith("factory-slack-manager"):
            blocked = True
            loop.call_soon_threadsafe(reached.set)
            assert release_database.wait(30)

    expired = False
    clock = app.state.factory.beta._clock

    def expire_during_rollback(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal expired
        if "beta_factory_docs" not in sql or not sql.lstrip().upper().startswith("SELECT"):
            return
        # Expire after rollback's binding snapshot, before its destructive cleanup check.
        import inspect

        frame = inspect.currentframe()
        while frame is not None:
            if frame.f_code.co_name == "_require_repair_operation":
                return
            if frame.f_code.co_name == "_rollback_repair":
                expired = True
                return
            frame = frame.f_back

    if owner_action == "replacement-retarget-expired":
        monkeypatch.setattr(
            app.state.factory.beta, "_clock", lambda: clock() + (601 if expired else 0)
        )
        sa.event.listen(beta_engine, "after_cursor_execute", expire_during_rollback)
    before_lease = owner_action in ("move-before-lease", "fire-before-lease")
    if before_lease:
        # The pool boundary holds Repair after placement, without holding a database lock.
        sa.event.listen(beta_engine, "checkout", hold_lease_checkout)
    else:
        monkeypatch.setattr(_workspace_validation, "_ask_host_stat", slow_host)
    repairing = asyncio.create_task(client.post(f"{_links(project)}/{binding['id']}/repair"))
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
                changed = await client.patch(
                    f"/v1/scheduled-tasks/{selected}",
                    json=(
                        {
                            "prompt": manager_configuration(project, other["id"], "C0OTHER")[
                                "prompt"
                            ]
                        }
                        if owner_action in ("replacement-retarget-expired", "new-retarget")
                        else move
                        if move is not None
                        else {"name": "Owner's replacement name"}
                        if owner_action == "replacement-name"
                        else {"state": "paused"}
                        if owner_action == "pause" or "pause" in owner_action
                        else {"session_id": None}
                        if owner_action == "reset"
                        else {
                            "prompt": original.prompt + "\nThe owner changed these instructions."
                        }
                    ),
                )
        finally:
            if owner_action == "shared-pause-intent-failure":
                sa.event.remove(engine, "before_cursor_execute", refuse_intent)
        if owner_action != "fire-before-lease":
            assert changed is not None
            assert changed.status_code == 200, changed.text
        winner = tasks.get(original.id)
        replacement_winner = tasks.get(selected) if selected != original.id else None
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
            sa.event.remove(beta_engine, "after_cursor_execute", expire_during_rollback)
    saved = tasks.get(original.id)
    if owner_action == "shared-pause-beta-down":
        assert all(row.state != "active" for row in tasks.list(owner_user_id=ALICE))
        held = (await client.get(_links(project))).json()["data"][0]
        assert held["manager_state"] == "needs_repair" and "held" in held["manager_reason"]
        return
    assert result is not None
    if owner_action == "new-retarget":
        assert result.status_code == 409, result.text
        assert tasks.get(replacement_winner.id) == replacement_winner
        assert replacement_winner.state == "active"
        restored = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
        assert restored.payload["manager_task_id"] is None
        assert restored.payload["created_manager_task_id"] is None
        assert restored.payload["manager_creation_pending"] is False
        audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
        assert any(
            row["action"] == "manager_reference_cleared"
            and row.get("manager_task_id") == replacement_winner.id
            for row in audit
        )
    elif owner_action == "replacement-retarget-expired":
        assert expired
        assert result.status_code == 409, result.text
        assert tasks.get(replacement_winner.id) == replacement_winner
        assert tasks.get(replacement_winner.id).state == "active"
        restored = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
        assert restored.payload["manager_task_id"] == original.id
        assert restored.payload["created_manager_task_id"] == original.id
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
        after = {row.id for row in conversations.list_conversations(limit=100).data}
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
@pytest.mark.parametrize("action", ["pause", "resume", "host-edit"])
async def test_manager_pause_ignores_unavailable_beta(
    make: Any, monkeypatch: pytest.MonkeyPatch, db_uri: str, action: str
) -> None:
    """Beta outages cannot prevent core edits; session replacement falls back to paused."""
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    task_id = binding["manager_task_id"]
    tasks = app.state.scheduled_task_store
    change: dict[str, Any] = {"state": "paused"}
    if action == "resume":
        tasks.update(task_id, state="paused")
        change = {"state": "active"}
    elif action == "host-edit":
        change = {"host_id": _connect_manager_host(app, db_uri, monkeypatch)}
    engine = app.state.factory.beta._engine

    def refuse_binding(_connection: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "beta_factory_docs" in sql:
            raise sa.exc.SQLAlchemyError("The binding is unavailable")

    sa.event.listen(engine, "before_cursor_execute", refuse_binding)
    try:
        with recorded_statements(engines=[engine]) as statements:
            paused = await client.patch(f"/v1/scheduled-tasks/{task_id}", json=change)
    finally:
        sa.event.remove(engine, "before_cursor_execute", refuse_binding)
    assert paused.status_code == 200, paused.text
    saved = tasks.get(task_id)
    assert saved.state == ("active" if action == "resume" else "paused")
    if action == "host-edit":
        assert saved.host_id == change["host_id"] and saved.session_id is None
    if action == "pause":
        assert statements == []


@pytest.mark.asyncio
async def test_privacy_repair_keeps_paused_until_owner_resumes(make: Any) -> None:
    from omnigent.factory.beta.slack_manager import _usable_manager_session, pause_unbound_manager
    from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task = tasks.get(binding["manager_task_id"])
    assert task.session_id is not None
    app.state.permission_store.ensure_user(RESERVED_USER_PUBLIC)
    app.state.permission_store.grant(RESERVED_USER_PUBLIC, task.session_id, LEVEL_READ)
    reason = pause_unbound_manager(app.state.factory, tasks, task, (project, binding["id"]))
    assert "Repair, then Resume" in reason
    assert (await client.get(_links(project))).json()["data"][0]["manager_state"] == "needs_repair"
    refused = await client.patch(f"/v1/scheduled-tasks/{task.id}", json={"state": "active"})
    assert refused.status_code == 409 and "Repair, then Resume" in refused.text, refused.text
    assert tasks.get(task.id).state == "paused"
    repaired = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert repaired.status_code == 200, repaired.text
    saved = tasks.get(repaired.json()["manager_task_id"])
    assert saved.state == "paused"
    assert saved.session_id != task.session_id
    assert _usable_manager_session(app.state.factory, saved) == saved.session_id
    # Missing preparation must refuse Resume, even after the private session is repaired.
    resume_problem = app.state.factory.slack_manager_resume_problem
    app.state.factory.slack_manager_resume_problem = None
    try:
        refused = await client.patch(f"/v1/scheduled-tasks/{saved.id}", json={"state": "active"})
        assert refused.status_code == 409 and "unavailable" in refused.text, refused.text
        assert tasks.get(saved.id) == saved
    finally:
        app.state.factory.slack_manager_resume_problem = resume_problem
    resumed = await client.patch(f"/v1/scheduled-tasks/{saved.id}", json={"state": "active"})
    assert resumed.status_code == 200, resumed.text
    assert tasks.get(saved.id).state == "active"
    assert _usable_manager_session(app.state.factory, tasks.get(saved.id)) == saved.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "activation", ["sessionless-resume", "explicit-reset", "share-conversion", "conversion-share"]
)
async def test_shared_automation_cannot_resume_as_manager(
    make: Any, monkeypatch: pytest.MonkeyPatch, activation: str
) -> None:
    """Shared managers cannot prepare private continuations through Reset or Resume."""
    from omnigent.server.auth import LEVEL_READ

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    manager = tasks.get(binding["manager_task_id"])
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
        import asyncio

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
            client.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"prompt": manager.prompt, "session_id": None, "state": "active"},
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
        import asyncio
        import threading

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
            converted = await client.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"prompt": manager.prompt, "session_id": None, "state": "active"},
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
    conversations = app.state.factory.conversation_store
    sessions = {row.id for row in conversations.list_conversations(limit=100).data}
    change: dict[str, Any] = {"prompt": manager.prompt, "state": "active"}
    if activation == "explicit-reset":
        change["session_id"] = None
    refused = await client.patch(f"/v1/scheduled-tasks/{task_id}", json=change)
    assert refused.status_code == 409 and "remove sharing before resuming" in refused.text, (
        refused.text
    )
    assert tasks.get(task_id) == before
    assert permissions.list_for_scheduled_task(task_id) == grants
    assert {row.id for row in conversations.list_conversations(limit=100).data} == sessions
    assert permissions.revoke_for_scheduled_task(BOB, task_id)
    resumed = await client.patch(f"/v1/scheduled-tasks/{task_id}", json=change)
    assert resumed.status_code == 200, resumed.text
    saved = tasks.get(task_id)
    assert saved.state == "active" and saved.session_id is not None
    assert {row.id for row in conversations.list_conversations(limit=100).data} - sessions == {
        saved.session_id
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["none", "pause", "failure"])
async def test_automation_reset_prepares_private_session_before_swap(
    make: Any, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    from omnigent.factory.beta.slack_manager import _usable_manager_session

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    app.state.default_public_sessions = lambda: "all"
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    original = tasks.get(binding["manager_task_id"])
    assert original.session_id is not None
    # A row saved before host pinning must gain the pin in the same session swap.
    tasks.update(original.id, host_id=None)
    original = tasks.get(original.id)
    update = tasks.update
    writes = []

    def old_executor_can_claim(key: str, **fields: Any) -> Any:
        if "session_id" in fields:
            # An old executor may read immediately before or after this atomic write.
            before = tasks.get(key)
            assert _usable_manager_session(app.state.factory, before) == before.session_id
            assert fields["session_id"] is not None
            prepared = app.state.factory.conversation_store.get_conversation(fields["session_id"])
            assert fields["host_id"] == prepared.host_id
            writes.append(fields["session_id"])
            if race == "pause":
                update(key, state="paused")
            elif race == "failure":
                raise OmnigentError("Reset failed", code=ErrorCode.CONFLICT)
        result = update(key, **fields)
        if "session_id" in fields:
            assert _usable_manager_session(app.state.factory, result) == result.session_id
        return result

    monkeypatch.setattr(tasks, "update", old_executor_can_claim)
    response = await client.patch(
        f"/v1/scheduled-tasks/{original.id}", json={"session_id": None, "prompt": None}
    )
    current = tasks.get(original.id)
    if race != "none":
        assert response.status_code == 409, response.text
        assert current.state == ("paused" if race == "pause" else "active")
        assert current.session_id == original.session_id
        assert len(writes) == 1
        assert app.state.factory.conversation_store.get_conversation(writes[0]) is None
        assert app.state.permission_store.list_direct_for_session(writes[0], limit=2)[0] == []
    else:
        assert response.status_code == 200, response.text
        assert current.state == "active"
        assert writes == [current.session_id]
        assert current.session_id != original.session_id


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
    conversations = app.state.factory.conversation_store
    before = {row.id for row in conversations.list_conversations(limit=100).data}
    registry = app.state.host_registry
    connection = SimpleNamespace(
        host_id=original.host_id,
        registered_with_managed_token=False,
        hello=SimpleNamespace(capabilities=[]),
        pending_create_worktrees={},
    )
    monkeypatch.setattr(
        registry, "get", lambda host: connection if host == original.host_id else None
    )

    def host_reply(conn: Any, frame: str) -> None:
        request = json.loads(frame)
        assert request["kind"] == "host.create_worktree"
        assert request["base_branch"] == "missing-ref"
        future = conn.pending_create_worktrees[request["request_id"]]
        if case == "reset-host-unavailable":
            future.set_exception(ConnectionError("Host disconnected"))
        else:
            future.set_result({"status": "error", "error": "Unknown base ref: missing-ref"})

    monkeypatch.setattr(registry, "send_text", host_reply, raising=False)
    # Keep the HTTP boundary so an untyped launch exception is observed as a 500.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-Forwarded-Email": ALICE},
    ) as requests:
        if case.startswith("reset"):
            response = await requests.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"session_id": None, "workspace": "/repo", "base_branch": "missing-ref"},
            )
        else:
            response = await requests.post(f"{_links(project)}/{binding['id']}/repair")
    assert response.status_code == (409 if case == "reset-host-unavailable" else 400), (
        response.text
    )
    error = response.json()["error"]
    assert error["code"] == ("conflict" if case == "reset-host-unavailable" else "invalid_input")
    assert ("Connect a host" if case == "reset-host-unavailable" else "missing-ref") in error[
        "message"
    ]
    assert tasks.get(task_id) == original
    assert {row.id for row in conversations.list_conversations(limit=100).data} == before
    assert connection.pending_create_worktrees == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "create",
        "reset",
        "repair",
        "deployment-off-reset",
        "owner-off-reset",
        "resume",
        "deployment-off-resume",
        "owner-off-resume",
    ],
)
async def test_old_executor_reuses_provisioned_private_manager(
    make: Any, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from omnigent.factory.beta.slack_manager import _usable_manager_session
    from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC
    from omnigent.server.scheduled import fire
    from tests.server.scheduled.test_fire import _deps, _drain

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    app.state.default_public_sessions = lambda: "all"
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    if operation == "reset":
        response = await client.patch(f"/v1/scheduled-tasks/{task_id}", json={"session_id": None})
        assert response.status_code == 200, response.text
    elif operation == "repair":
        tasks.update(task_id, session_id=uuid.uuid4().hex)
        response = await client.post(f"{_links(project)}/{binding['id']}/repair")
        assert response.status_code == 200, response.text
    if "resume" in operation:
        tasks.update(task_id, state="paused", session_id=None)
    if "-off-" in operation:
        gate = "_may_be_enabled" if operation.startswith("deployment") else "_enabled_for"
        setattr(app.state.factory, gate, lambda *args: False)
        response = await client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"state": "active"} if "resume" in operation else {"session_id": None},
        )
        assert response.status_code == 200, response.text
    elif "resume" in operation:
        response = await client.patch(f"/v1/scheduled-tasks/{task_id}", json={"state": "active"})
        assert response.status_code == 200, response.text
    task = tasks.get(task_id)
    launched, made_public = [], []

    async def old_public_grant(deps: Any, current: Any, conversation_id: str) -> None:
        # An older executor grants default-public access even to Factory targets.
        made_public.append(conversation_id)
        deps.permission_store.ensure_user(RESERVED_USER_PUBLIC)
        deps.permission_store.grant(RESERVED_USER_PUBLIC, conversation_id, LEVEL_READ)

    async def launch(conv: Any, current: Any) -> None:
        launched.append(conv.id)

    deps = _deps(
        tasks,
        agent_store=app.state.agent_store,
        agent_cache=app.state.factory.agent_cache,
        conversation_store=app.state.factory.conversation_store,
        permission_store=app.state.permission_store,
        host_store=app.state.host_store,
        host_registry=app.state.host_registry,
    )
    # Old executors have neither the Factory preflight nor its default-public exemption.
    deps.app_state = SimpleNamespace(default_public_sessions=lambda: "all")
    monkeypatch.setattr(fire, "_grant_default_public", old_public_grant)
    await fire.build_on_fire(deps, launch_dispatch=launch)(task.workspace_id, task.id)
    await _drain()
    assert made_public == []
    saved = tasks.get(task_id)
    if "-off-" in operation:
        assert not getattr(app.state.factory, gate)(ALICE)
        assert saved.state == "paused" and saved.session_id is None
        assert launched == []
    else:
        assert task.session_id is not None
        assert launched == [task.session_id]
        assert _usable_manager_session(app.state.factory, saved) == task.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["grant", "attach"])
async def test_failed_manager_preparation_leaves_paused_task_and_no_session(
    make: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    conversations = app.state.factory.conversation_store
    created = []
    create = conversations.create_conversation
    update = app.state.scheduled_task_store.update
    grant = app.state.permission_store.grant

    def remember(**fields: Any) -> Any:
        conv = create(**fields)
        created.append(conv.id)
        return conv

    def refuse_grant(*args: Any, **fields: Any) -> Any:
        if args[1] in created:
            raise OmnigentError("Grant failed", code=ErrorCode.CONFLICT)
        return grant(*args, **fields)

    def refuse_attachment(*args: Any, **fields: Any) -> Any:
        if fields.get("session_id") in created:
            raise OmnigentError("Attachment failed", code=ErrorCode.CONFLICT)
        return update(*args, **fields)

    monkeypatch.setattr(conversations, "create_conversation", remember)
    if failure == "grant":
        monkeypatch.setattr(app.state.permission_store, "grant", refuse_grant)
    else:
        monkeypatch.setattr(app.state.scheduled_task_store, "update", refuse_attachment)
    result = await _link(client, project)
    assert result.status_code == 200, result.text
    assert result.json()["manager_state"] == "needs_repair"
    assert result.json()["manager_reason"] == (
        "Grant failed" if failure == "grant" else "Attachment failed"
    )
    assert len((await client.get(_links(project))).json()["data"]) == 1
    tasks = app.state.scheduled_task_store.list(owner_user_id=ALICE)
    assert len(tasks) == 1
    assert tasks[0].state == "paused" and tasks[0].session_id is None
    assert len(created) == 1
    assert conversations.get_conversation(created[0]) is None
    assert app.state.permission_store.list_direct_for_session(created[0], limit=2)[0] == []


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
async def test_automation_reset_skips_manager_hook_without_beta_reads(
    make: Any, db_uri: str, bypass: str, marked: bool, reset: dict[str, Any]
) -> None:
    """A flag-off PATCH must keep old executors from launching a public manager."""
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
        app.state.factory._may_be_enabled = lambda: False
    elif bypass == "owner-off":
        app.state.factory._enabled_for = lambda *args: False

    def unexpected(*args: Any) -> None:
        pytest.fail("Manager preparation must not run")

    async def unexpected_host_check(*args: Any) -> None:
        pytest.fail("Manager routing must not run")

    app.state.factory.slack_manager_prepare_reset = unexpected
    app.state.factory.slack_manager_check_host = unexpected_host_check
    before = tasks.get(task_id)
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        response = await client.patch(f"/v1/scheduled-tasks/{task_id}", json=reset)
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
    assert not [statement for statement in statements if "factory_" in statement]


@pytest.mark.asyncio
@pytest.mark.parametrize("row_kind", ["ordinary", "sandbox", "deleted"])
async def test_manager_discovery_counts_only_eligible_hosts(
    make: Any, db_uri: str, row_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    live_host = next(iter(app.state.host_registry.online))
    for number in range(50 if row_kind == "ordinary" else 51):
        host_id = uuid.uuid4().hex
        name = f"a-ineligible-{number:02d}"
        if row_kind == "sandbox":
            app.state.host_store.register_managed_host(
                host_id=host_id,
                name=name,
                user_id=ALICE,
                token=uuid.uuid4().hex,
                provider="modal",
                sandbox_id=uuid.uuid4().hex,
                token_expires_at=now_epoch() + 3600,
            )
        else:
            app.state.host_store.upsert_on_connect(host_id, name, ALICE)
            if row_kind == "deleted":
                with get_or_create_engine(db_uri).begin() as conn:
                    conn.execute(
                        sa.update(SqlHost)
                        .where(SqlHost.host_id == host_id)
                        .values(deleted_at=now_epoch())
                    )

    def unexpected_listing(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Manager placement must use the Lead's host, never list owner hosts")

    monkeypatch.setattr(app.state.host_store, "list_hosts", unexpected_listing)
    monkeypatch.setattr(
        app.state.host_store, "list_owner_hosts", unexpected_listing, raising=False
    )
    check = app.state.factory.slack_manager_check_host
    placement_reads: list[str] = []

    async def measured_check(*args: Any) -> Any:
        with recorded_statements(engines=[get_or_create_engine(db_uri)]) as queries:
            result = await check(*args)
        placement_reads.extend(queries)
        return result

    app.state.factory.slack_manager_check_host = measured_check
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        response = await _link(client, project)
    assert response.status_code == 200, response.text
    task = app.state.scheduled_task_store.get(response.json()["manager_task_id"])
    assert task.host_id == live_host and task.session_id is not None
    assert task.state == "active"
    host_reads = [sql for sql in statements if "FROM hosts" in sql]
    assert host_reads and all("host_id =" in sql and "ORDER BY" not in sql for sql in host_reads)
    for table, key in (
        ("hosts", "host_id"),
        ("project_identities", "id"),
        ("conversations", "id"),
    ):
        reads = [sql for sql in placement_reads if f"FROM {table}" in sql]
        assert len(reads) == 1, placement_reads
        assert f"{table}.{key} =" in reads[0] and "ORDER BY" not in reads[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "placement"),
    [
        (op, place)
        for op in ("link", "repair", "reset")
        for place in ("local", "remote", "offline", "sandbox", "not-started")
    ]
    + [("link", "foreign")],
)
async def test_manager_placement_follows_the_lead(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, operation: str, placement: str
) -> None:
    """Old clients need saved links; setup failures must preserve the saved resources."""
    from omnigent.factory.beta.slack_manager import _usable_manager_session
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.server.routes import _host_launch
    from tests.server.integration.test_scheduled_tasks_routes import (
        _register_host,
        _sandbox_deployment,
    )

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    conversations = app.state.factory.conversation_store
    lead = app.state.factory.identities.get_identity(project, LEAD_IDENTITY_UUID)
    host_id = next(iter(app.state.host_registry.online))
    tasks = app.state.scheduled_task_store
    binding = None
    if operation == "repair":
        conversations.update_conversation(lead.active_session_id, archived=True)
        deferred = await _link(client, project)
        assert (
            deferred.status_code == 200 and deferred.json()["manager_state"] == "lead_not_started"
        )
        binding = deferred.json()
        conversations.update_conversation(lead.active_session_id, archived=False)
    elif operation == "reset":
        linked = await _link(client, project)
        assert linked.status_code == 200, linked.text
        binding = linked.json()
    if placement == "local":
        other = uuid.uuid4().hex
        app.state.host_store.upsert_on_connect(other, "another-host", ALICE)
        app.state.host_registry.online.add(other)
    elif placement in ("remote", "offline"):
        monkeypatch.setattr(_host_launch, "_host_sharded", True)
        app.state.host_registry.online.clear()
        if placement == "offline":
            app.state.host_store.set_offline(host_id)
    elif placement == "sandbox":
        sandbox_host = uuid.uuid4().hex
        app.state.host_store.register_managed_host(
            host_id=sandbox_host,
            name="lead-sandbox",
            user_id=ALICE,
            token=uuid.uuid4().hex,
            provider="modal",
            sandbox_id=uuid.uuid4().hex,
            token_expires_at=now_epoch() + 3600,
        )
        conversations.set_host_id(lead.active_session_id, sandbox_host)
        app.state.sandbox_config = _sandbox_deployment()
    elif placement == "not-started":
        conversations.update_conversation(lead.active_session_id, archived=True)
    else:
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(sa.update(SqlHost).where(SqlHost.host_id == host_id).values(user_id=BOB))
    before_tasks = tasks.list(owner_user_id=ALICE)
    before_links = (await client.get(_links(project))).json()["data"]
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        if operation == "link":
            # This is the old request shape, with no slice key or retry transport.
            response = await client.post(_links(project), json={"channel_id": CHANNEL})
        elif operation == "repair":
            response = await client.post(f"{_links(project)}/{binding['id']}/repair")
        else:
            response = await client.patch(
                f"/v1/scheduled-tasks/{binding['manager_task_id']}", json={"session_id": None}
            )
    strict_failure = operation != "link" and placement in ("remote", "offline", "sandbox")
    if strict_failure:
        assert response.status_code == (400 if placement == "remote" else 409), response.text
        if placement == "remote":
            assert response.json()["error"]["code"] == "wrong_replica"
            assert response.json()["error"]["slice_key"] == host_id
        else:
            assert ("offline" if placement == "offline" else "managed sandbox") in response.text
        assert not [
            sql
            for sql in statements
            if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        assert tasks.list(owner_user_id=ALICE) == before_tasks
        assert (await client.get(_links(project))).json()["data"] == before_links
        return
    assert response.status_code == 200, response.text
    links = (await client.get(_links(project))).json()["data"]
    assert len(links) == 1
    deferred = (operation == "link" and placement != "local") or (
        operation == "repair" and placement == "not-started"
    )
    if deferred:
        assert tasks.list(owner_user_id=ALICE) == []
        assert "manager_task_id" not in links[0]
        assert response.json()["manager_state"] == (
            "lead_not_started" if placement == "not-started" else "needs_repair"
        )
        reason = response.json().get("manager_reason", "")
        assert {
            "remote": "replica",
            "offline": "offline",
            "sandbox": "managed sandbox",
            "not-started": "Lead",
            "foreign": "don't own",
        }[placement] in reason
        if operation == "link" and placement in ("remote", "offline", "not-started"):
            app.state.host_registry.online.add(host_id)
            _register_host(app, host_id, ALICE)
            conversations.update_conversation(lead.active_session_id, archived=False)
            repaired = await client.post(f"{_links(project)}/{links[0]['id']}/repair")
            assert repaired.status_code == 200, repaired.text
            task = tasks.get(repaired.json()["manager_task_id"])
            assert task.state == "active" and task.host_id == host_id
            assert _usable_manager_session(app.state.factory, task) == task.session_id
    else:
        task = tasks.list(owner_user_id=ALICE)[0]
        assert task.host_id == host_id and task.state == "active"
        assert _usable_manager_session(app.state.factory, task) == task.session_id
        if operation == "reset":
            assert task.session_id != before_tasks[0].session_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "pin_state", "stale_workspace"),
    [
        (operation, pin_state, False)
        for operation in ("repair", "reset")
        for pin_state in ("valid", "deleted", "foreign", "sandbox", "revoked")
    ]
    + [("reset", "deleted", True)]
    + [("patch", pin, False) for pin in ("missing", "foreign", "revoked", "sandbox")],
)
async def test_manager_keeps_a_valid_pin_when_the_lead_moves(
    make: Any,
    operation: str,
    pin_state: str,
    stale_workspace: bool,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.factory.beta.slack_manager import _usable_manager_session
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.server.auth import LEVEL_READ

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    previous = tasks.get(binding["manager_task_id"])
    other_host = uuid.uuid4().hex
    app.state.host_store.upsert_on_connect(other_host, "another-host", ALICE)
    app.state.host_registry.online.add(other_host)
    lead = app.state.factory.identities.get_identity(project, LEAD_IDENTITY_UUID)
    app.state.factory.conversation_store.set_host_id(lead.active_session_id, other_host)
    if operation == "patch":
        from omnigent.server.routes import _workspace_validation

        requested = uuid.uuid4().hex
        if pin_state != "missing":
            app.state.host_store.upsert_on_connect(requested, "requested-host", ALICE)
            app.state.host_registry.online.add(requested)
            changes = {
                "foreign": {"user_id": BOB},
                "sandbox": {"sandbox_provider": "modal", "sandbox_id": uuid.uuid4().hex},
                "revoked": {"account_generation": uuid.uuid4().hex},
            }[pin_state]
            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    sa.update(SqlHost).where(SqlHost.host_id == requested).values(**changes)
                )
        ordinary_id = uuid.uuid4().hex
        tasks.create(
            ordinary_id,
            "Ordinary task",
            "An ordinary prompt",
            "FREQ=HOURLY",
            ALICE,
            previous.agent_id,
            "UTC",
            host_id=previous.host_id,
        )
        calls = []
        stat = _workspace_validation._ask_host_stat

        async def observed_stat(**fields: Any) -> Any:
            calls.append(fields)
            return await stat(**fields)

        monkeypatch.setattr(_workspace_validation, "_ask_host_stat", observed_stat)
        body = {"host_id": requested, "workspace": "/owner-chosen"}
        baseline = await client.patch(f"/v1/scheduled-tasks/{ordinary_id}", json=body)
        # Ordinary host validation checks ownership; manager placement also checks
        # the registration generation.
        assert (
            baseline.status_code == 200
            if pin_state == "revoked"
            else baseline.status_code in (400, 403, 404)
        ), baseline.text
        calls.clear()
        conversations = app.state.factory.conversation_store
        before = {row.id for row in conversations.list_conversations(limit=100).data}
        response = await client.patch(f"/v1/scheduled-tasks/{previous.id}", json=body)
        assert response.status_code == (403 if pin_state == "revoked" else baseline.status_code), (
            response.text
        )
        assert tasks.get(previous.id) == previous
        assert {row.id for row in conversations.list_conversations(limit=100).data} == before
        assert calls == []
        if pin_state == "revoked":
            # Re-sending the same revoked pin must refuse even without preparing a new session.
            pinned = tasks.update(previous.id, host_id=requested)
            response = await client.patch(
                f"/v1/scheduled-tasks/{previous.id}", json={"host_id": requested}
            )
            assert response.status_code == 403, response.text
            assert tasks.get(previous.id) == pinned
            assert calls == []
        return
    if stale_workspace:
        # A host move must discard host-local paths; permissive filesystem fakes hide this.
        from omnigent.server.routes import _workspace_validation

        previous = tasks.update(previous.id, workspace="/old-host-only", base_branch="main")
        stat = _workspace_validation._ask_host_stat

        async def destination_stat(**fields: Any) -> dict[str, Any]:
            if fields["path"] == previous.workspace:
                return {"exists": False}
            return await stat(**fields)

        monkeypatch.setattr(_workspace_validation, "_ask_host_stat", destination_stat)
    if pin_state != "valid":
        changes = {
            "deleted": {"deleted_at": now_epoch()},
            "foreign": {"user_id": BOB},
            "sandbox": {"sandbox_provider": "modal", "sandbox_id": uuid.uuid4().hex},
            "revoked": {"account_generation": uuid.uuid4().hex},
        }[pin_state]
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                sa.update(SqlHost).where(SqlHost.host_id == previous.host_id).values(**changes)
            )
    if operation == "repair":
        app.state.permission_store.grant(BOB, previous.session_id, LEVEL_READ)
        tasks.update(previous.id, state="paused")
        response = await client.post(f"{_links(project)}/{binding['id']}/repair")
    else:
        response = await client.patch(
            f"/v1/scheduled-tasks/{previous.id}", json={"session_id": None}
        )
    assert response.status_code == 200, response.text
    saved = tasks.get(previous.id)
    assert saved.host_id == (previous.host_id if pin_state == "valid" else other_host)
    assert saved.session_id != previous.session_id
    assert saved.state == ("paused" if operation == "repair" else "active")
    assert _usable_manager_session(app.state.factory, saved) == saved.session_id
    if stale_workspace:
        assert saved.workspace is None and saved.base_branch is None
        continuation = app.state.factory.conversation_store.get_conversation(saved.session_id)
        assert continuation.host_id == other_host


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["archived", "expired"])
async def test_manager_placement_does_not_settle_pending_lead(
    make: Any, db_uri: str, condition: str
) -> None:
    from omnigent.db.db_models import SqlConversation
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_PENDING_LABEL_KEY

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    identity = app.state.factory.identities.get_identity(project, LEAD_IDENTITY_UUID)
    conversations = app.state.factory.conversation_store
    conversations.set_labels(identity.active_session_id, {PROJECT_IDENTITY_PENDING_LABEL_KEY: "1"})
    if condition == "archived":
        conversations.update_conversation(identity.active_session_id, archived=True)
    else:
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                sa.update(SqlConversation)
                .where(SqlConversation.id == identity.active_session_id)
                .values(created_at=0)
            )
    before = conversations.get_conversation(identity.active_session_id)
    assert before.archived or before.created_at == 0
    response = await _link(client, project)
    assert response.status_code == 200, response.text
    assert response.json()["manager_state"] == "lead_not_started"
    assert "manager_task_id" not in response.json()
    after = conversations.get_conversation(identity.active_session_id)
    assert after.archived == before.archived
    assert after.labels[PROJECT_IDENTITY_PENDING_LABEL_KEY] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["offline", "another-replica"])
async def test_reset_without_host_preserves_the_private_continuation(
    make: Any, location: str, monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    from omnigent.server.routes import _host_launch

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    previous = tasks.get(binding["manager_task_id"])
    app.state.host_registry.online.clear()
    if location == "offline":
        app.state.host_store.set_offline(
            next(iter(app.state.host_store.list_hosts(ALICE))).host_id
        )

    def unexpected_listing(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Pinned manager routing must use a point lookup, not list hosts")

    monkeypatch.setattr(app.state.host_store, "list_hosts", unexpected_listing)
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        response = await client.patch(
            f"/v1/scheduled-tasks/{previous.id}", json={"session_id": None}
        )
    assert not [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    if location == "another-replica":
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "wrong_replica"
        assert response.json()["error"]["slice_key"] == previous.host_id
        assert response.json()["error"]["replay_safe"] is True
    else:
        assert response.status_code == 409, response.text
        assert "The Lead's host is offline" in response.text
    assert tasks.get(previous.id) == previous
    host_reads = [
        sql
        for sql in statements
        if "hosts" in sql.lower() and sql.lstrip().upper().startswith("SELECT")
    ]
    assert len(host_reads) == 1
    assert all("host_id =" in sql for sql in host_reads)

    # This release also refuses activation of an older paused, sessionless row.
    paused = tasks.update(previous.id, state="paused", session_id=None)
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        resumed = await client.patch(
            f"/v1/scheduled-tasks/{previous.id}", json={"state": "active"}
        )
    assert resumed.status_code == response.status_code, resumed.text
    assert resumed.json()["error"]["code"] == response.json()["error"]["code"]
    assert not [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert tasks.get(previous.id) == paused


@pytest.mark.asyncio
async def test_manager_link_does_not_exhaust_a_one_worker_default_pool(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from tests.budgets import budget

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    loop = asyncio.get_running_loop()
    previous = loop._default_executor
    assert previous is not None
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="manager-default-test")
    loop.set_default_executor(pool)
    try:
        response = await asyncio.wait_for(_link(client, project), timeout=budget(10))
        assert response.status_code == 200, response.text
        task = app.state.scheduled_task_store.get(response.json()["manager_task_id"])
        assert task.state == "active" and task.session_id is not None
        path = f"/v1/scheduled-tasks/{task.id}"
        tasks = app.state.scheduled_task_store
        tasks.update(task.id, session_id=uuid.uuid4().hex)
        repaired = await asyncio.wait_for(
            client.post(f"{_links(project)}/{response.json()['id']}/repair"), timeout=budget(10)
        )
        assert repaired.status_code == 200, repaired.text
        reset = await asyncio.wait_for(client.patch(path, json={"session_id": None}), budget(10))
        assert reset.status_code == 200, reset.text
        kept_session = tasks.get(task.id).session_id
        update = tasks.update

        def refuse_swap(key: str, **fields: Any) -> Any:
            if fields.get("session_id") is not None:
                raise OmnigentError("Reset failed", code=ErrorCode.CONFLICT)
            return update(key, **fields)

        with monkeypatch.context() as fault:
            fault.setattr(tasks, "update", refuse_swap)
            failed = await asyncio.wait_for(
                client.patch(path, json={"session_id": None}), budget(10)
            )
        assert failed.status_code == 409, failed.text
        assert tasks.get(task.id).session_id == kept_session

        import threading

        prepared_ready, release = asyncio.Event(), threading.Event()
        create = app.state.factory.slack_manager_create_session
        unused = []

        def prepare_then_wait(*args: Any) -> Any:
            prepared = create(*args)
            unused.append(prepared.session_id)
            loop.call_soon_threadsafe(prepared_ready.set)
            assert release.wait(budget(10))
            return prepared

        with monkeypatch.context() as fault:
            fault.setattr(app.state.factory, "slack_manager_create_session", prepare_then_wait)
            resetting = asyncio.create_task(client.patch(path, json={"session_id": None}))
            try:
                await asyncio.wait_for(prepared_ready.wait(), budget(10))
                resetting.cancel()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(resetting, budget(10))
        assert tasks.get(task.id).session_id == kept_session
        assert len(unused) == 1
        assert app.state.factory.conversation_store.get_conversation(unused[0]) is None
        assert app.state.permission_store.list_direct_for_session(unused[0], limit=2)[0] == []
    finally:
        loop.set_default_executor(previous)
        # A failing control must release the blocked bridge and its queued store
        # call, so the test reports a timeout instead of hanging during teardown.
        pool._max_workers = 2
        pool.submit(lambda: None)
        await asyncio.to_thread(pool.shutdown, wait=True)
    bridge_pool = app.state.factory.slack_manager_executor._executor
    assert bridge_pool is not None
    app.state.factory.close()
    assert bridge_pool._shutdown
    assert app.state.factory.slack_manager_executor._executor is None
