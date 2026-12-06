"""The Factory beta Slack link: the owner's link routes, the channel claim and the audit."""

from __future__ import annotations

import json
import logging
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
from omnigent.db.db_models import SqlHost, current_workspace_id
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
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import _cipher_down, _docs, _statements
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


def test_link_lookup_budget_covers_the_binding_quota() -> None:
    assert kinds.DOC_KINDS[slack_link.BINDING_KIND].cap <= slack_link.LINK_LOOKUP_LIMIT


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
async def test_a_same_project_link_conflict_returns_the_existing_link(
    make: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _client, project, _ = await make("factory", opted_in=True, people=True)
    store = app.state.factory.beta
    existing = slack_link.link(
        store, project, CHANNEL, team_id=None, channel_name="ops", actor=ALICE
    )
    before = {
        scope: _docs(db_uri, scope, code)
        for scope, code in (
            (project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code),
            (WORKSPACE_SCOPE, kinds.DOC_KINDS[slack_link.CLAIM_KIND].code),
        )
    }
    lookup = slack_link._link_for
    calls = []

    def missed_once(*args: Any) -> Any:
        calls.append(args)
        return None if len(calls) == 1 else lookup(*args)

    monkeypatch.setattr(slack_link, "_link_for", missed_once)
    with _statements([store._engine]) as statements:
        assert (
            slack_link.link(
                store, project, CHANNEL, team_id=None, channel_name="changed", actor=ALICE
            )
            == existing
        )
    assert len(calls) == 2
    pages = [
        statement for statement in statements if "ORDER BY beta_factory_docs.doc_key" in statement
    ]
    assert len(pages) == 1
    assert {
        scope: _docs(db_uri, scope, code)
        for scope, code in (
            (project, kinds.DOC_KINDS[slack_link.BINDING_KIND].code),
            (WORKSPACE_SCOPE, kinds.DOC_KINDS[slack_link.CLAIM_KIND].code),
        )
    } == before


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["first", "last", "missing"])
async def test_channel_lookup_refuses_overflow_after_one_page_without_writes(
    make: Any, db_uri: str, position: str
) -> None:
    app, _client, project, _ = await make("factory", opted_in=True, people=True)
    store = app.state.factory.beta
    workspace = current_workspace_id()
    kind = kinds.DOC_KINDS[slack_link.BINDING_KIND].code
    target = {"first": 0, "last": slack_link.PAGE_MAX, "missing": None}[position]
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.insert(SqlBetaFactoryDoc),
            [
                {
                    "workspace_id": workspace,
                    "project_id": project,
                    "kind": kind,
                    "doc_key": f"{index:032x}".encode(),
                    "payload": {
                        "v": 1,
                        "channel_id": CHANNEL if index == target else f"C0SEEDED{index}",
                    },
                    "updated_at": 0,
                }
                for index in range(slack_link.PAGE_MAX + 1)
            ],
        )
    before = _docs(db_uri, project, kind, workspace)
    assert len(before) == slack_link.PAGE_MAX + 1
    with _statements([store._engine]) as statements:
        with pytest.raises(
            OmnigentError, match="more Slack links than a channel lookup can read"
        ) as refused:
            slack_link.link(store, project, CHANNEL, team_id=None, channel_name=None, actor=ALICE)
    assert refused.value.code == ErrorCode.CONFLICT
    pages = [
        statement for statement in statements if "ORDER BY beta_factory_docs.doc_key" in statement
    ]
    assert len(pages) == 1 and "LIMIT" in pages[0]
    assert not any(
        statement.startswith(("INSERT", "UPDATE", "DELETE")) for statement in statements
    )
    assert _docs(db_uri, project, kind, workspace) == before
    assert (
        _docs(db_uri, WORKSPACE_SCOPE, kinds.DOC_KINDS[slack_link.CLAIM_KIND].code, workspace)
        == {}
    )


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
@pytest.mark.parametrize("down", ["decrypt", "counter", "encrypt"])
async def test_links_change_nothing_and_answer_503_while_the_cipher_is_unavailable(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, down: str
) -> None:
    """Whichever step meets the outage: reading a link, reading a counter, or writing."""
    app, client, holder, _ = await make("factory", opted_in=True, people=True)
    taker = await _project(client, db_uri)
    # Encrypt only what's written from here on, so the outage is met in the link's own
    # reads and writes and not while the request finds its project.
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    binding = (await _link(client, holder)).json()["id"]
    unlink = f"{_links(holder)}/{binding}"

    requests = [("POST", _links(taker), {"channel_id": "C0OTHER"}), ("DELETE", unlink, None)]
    if down == "decrypt":
        # Only a failed decrypt stops the lookup of who holds the channel.
        requests.append(("POST", _links(taker), {"channel_id": CHANNEL}))
    with monkeypatch.context() as patch:
        _cipher_down(patch, cipher, down)
        responses = [
            await client.request(method, path, json=body) for method, path, body in requests
        ]
    assert [response.status_code for response in responses] == [503] * len(requests)
    assert all(response.json()["error"]["code"] == "storage_unavailable" for response in responses)
    assert all(response.headers["Retry-After"] == "1" for response in responses)
    claim = _claim(app)
    assert claim is not None and claim["project_id"] == holder
    assert _claim(app, "C0OTHER") is None
    assert (await client.get(_links(taker))).json()["data"] == []
    # The same unlink works once the cipher is back.
    assert (await client.delete(unlink)).is_success
    assert _claim(app) is None


@pytest.mark.asyncio
async def test_audit_cipher_outage_preserves_committed_success(
    make: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    append = app.state.factory.beta.append_events
    private_marker = "audit-provider-private-marker"

    def unavailable_provider(*_args: Any) -> Any:
        raise RuntimeError(private_marker)

    def unavailable_audit(*args: Any, **kwargs: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(cipher, "encrypt", unavailable_provider)
            return append(*args, **kwargs)

    monkeypatch.setattr(app.state.factory.beta, "append_events", unavailable_audit)
    with caplog.at_level(logging.WARNING, logger=slack_link.__name__):
        response = await _link(client, project)
        assert response.status_code == 200, response.text
        binding = response.json()["id"]
        assert _claim(app) is not None
        assert (await client.get(_links(project))).json()["data"] == [response.json()]
        assert (await client.delete(f"{_links(project)}/{binding}")).status_code == 200
    assert _claim(app) is None
    assert (await client.get(_links(project))).json()["data"] == []
    assert (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"] == []
    assert sum("Couldn't record a Slack link change" in r.message for r in caplog.records) == 4
    assert private_marker not in caplog.text
    assert all(
        record.exc_info is None for record in caplog.records if record.name == slack_link.__name__
    )


@pytest.mark.asyncio
async def test_link_and_audit_lists_skip_unsupported_payload_versions(make: Any) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    store = app.state.factory.beta
    # Ordered ids put a future version on an empty first page with a valid cursor.
    for number, version in enumerate((2, 1), start=1):
        store.put_with_claim(
            project,
            slack_link.BINDING_KIND,
            f"{number:032x}",
            {"v": version, "channel_id": f"C0VERSION{number}"},
            claim_kind=slack_link.CLAIM_KIND,
        )
    store.append_events(project, slack_link.AUDIT_STREAM, [{"v": 2, "action": "future"}])
    clock = store._clock
    store._clock = lambda: clock() + 1
    store.append_events(project, slack_link.AUDIT_STREAM, [{"v": 1, "action": "linked"}])
    for path, field, expected in (
        (_links(project), "channel_id", "C0VERSION2"),
        (f"/v1/projects/{project}/slack/audit", "action", "linked"),
    ):
        page = (await client.get(path, params={"limit": 1})).json()
        assert page["data"] == [] and page["next_cursor"] is not None
        rest = (await client.get(path, params={"after": page["next_cursor"]})).json()
        assert [item[field] for item in rest["data"]] == [expected]
        assert rest["next_cursor"] is None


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
        ("unlinked", binding),
        ("manager_removed", binding),
    ]
    assert {event["actor"] for event in events} == {ALICE}
    assert [(event["action"], event["channel_id"]) for event in events] == [
        ("linked", CHANNEL),
        ("manager_created", None),
        ("unlinked", CHANNEL),
        ("manager_removed", None),
    ]
    assert pages[1]["next_cursor"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "opted_in"), [("", True), ("factory", False)], ids=["flag-off", "not-opted-in"]
)
async def test_gated_off_link_routes_run_no_beta_statement(
    make: Any, db_uri: str, features: str, opted_in: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = []
    monkeypatch.setattr(background, "_provider", lambda workspace: entered.append(workspace))
    app, client, project, _ = await make(features, opted_in=opted_in, people=True)
    if not features:
        assert (
            app.state.factory.start_beta_retention(enabled=app.state.factory_background_gate)
            is None
        )
    with _statements([get_or_create_engine(db_uri)]) as statements:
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("people", "durable", "local_owner"),
    [(True, False, False), (True, True, False), (False, False, False), (False, False, True)],
)
async def test_link_provisions_one_private_continuing_manager(
    make: Any, durable: bool, people: bool, local_owner: bool
) -> None:
    """Local and authenticated owners must see and control their manager through Automations."""
    from omnigent.factory.beta.slack_forwarding import factory_target, trigger_config
    from omnigent.factory.beta.slack_manager import SLACK_MANAGER_INTERVAL_MINUTES

    app, client, project, _ = await make(
        "factory", opted_in=True, people=people, local_owner=local_owner
    )
    app.state.picker_curation = replace(
        app.state.picker_curation, default_agent_name="slack-default"
    )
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
        "completed",
        "new-mode",
        "missing-session",
        "moved-continuation",
        "context-full",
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
    if drift in ("deleted", "deleted-kept-row"):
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
    visible = (await client.get(_links(project))).json()["data"][0]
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
@pytest.mark.parametrize("failure", ["damaged", "pause", "binding", "delete", "grants", "none"])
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
        from tests.factory.test_beta_claims import _damage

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
    permissions.grant_for_scheduled_task(BOB, task_id, LEVEL_READ)
    update = tasks.update

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OmnigentError("Operation failed", code=ErrorCode.CONFLICT)

    def pause(selected: str, **kwargs: Any) -> Any:
        if selected == task_id and kwargs.get("state") == "paused":
            return refuse()
        return update(selected, **kwargs)

    with monkeypatch.context() as fault:
        if failure == "pause":
            fault.setattr(tasks, "update", pause)
        elif failure == "binding":
            fault.setattr(app.state.factory.beta, "delete_with_claim", refuse)
        elif failure == "delete":
            fault.setattr(tasks, "delete", refuse)
        elif failure == "grants":
            fault.setattr(permissions, "delete_for_scheduled_task", refuse)
        response = await client.delete(path)
    if failure in ("pause", "binding"):
        assert response.status_code == 409, response.text
        assert tasks.get(task_id).state == "active"
        assert len(tasks.list_runs(task_id)[0]) == 1
        assert (await client.get(_links(project))).json()["data"][0]["id"] == binding["id"]
        assert (await client.delete(path)).status_code == 200
    else:
        assert response.status_code == 200, response.text
        if failure == "delete":
            assert tasks.get(task_id).state == "paused"
            assert len(tasks.list_runs(task_id)[0]) == 1
            assert "retire" in caplog.text
        else:
            assert tasks.get(task_id) is None
            assert bool(permissions.list_for_scheduled_task(task_id)[0]) == (failure == "grants")
            if failure == "grants":
                assert "grant cleanup" in caplog.text
    assert (await client.get(_links(project))).json()["data"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition", ["readable", "shared", "damaged", "unsupported", "cipher-outage"]
)
async def test_deleted_project_sweep_stops_manager_before_discarding_link(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    from omnigent.factory.beta.slack_manager import stop_deleted_project_managers
    from omnigent.factory.beta.workers import run_sweep

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    if condition in ("damaged", "unsupported"):
        from tests.factory.test_beta_claims import _damage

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
            app.state.permission_store.grant_for_scheduled_task(grantee, task_id, LEVEL_READ)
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
@pytest.mark.parametrize("closed", ["beta", "owner", "agent"])
async def test_manager_setup_gate_refuses_before_creating_tasks(make: Any, closed: str) -> None:
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    app, client, project, _ = await make("factory", opted_in=True, people=True)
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
        assert response.status_code == (403 if closed == "agent" else 404)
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
async def test_repair_refuses_while_unlink_has_stopped_the_manager(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    task_id = binding["manager_task_id"]
    stopped, finish = threading.Event(), threading.Event()
    update = tasks.update

    def stop_then_wait(*args: Any, **kwargs: Any) -> Any:
        result = update(*args, **kwargs)
        if kwargs.get("state") == "paused":
            stopped.set()
            assert finish.wait(30), "Unlink was not released"
        return result

    monkeypatch.setattr(tasks, "update", stop_then_wait)
    path = f"{_links(project)}/{binding['id']}"
    unlinking = asyncio.create_task(client.delete(path))
    try:
        assert await asyncio.to_thread(stopped.wait, 30)
        assert tasks.get(task_id).state == "paused"
        repair = await client.post(f"{path}/repair")
    finally:
        finish.set()
        removed = await unlinking
    assert repair.status_code == 409, repair.text
    assert removed.status_code == 200, removed.text
    assert app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]) is None
    task = tasks.get(task_id)
    assert task is None or task.state == "deleted"


@pytest.mark.asyncio
async def test_unlink_recovers_an_abandoned_manager_operation_after_ten_minutes(
    make: Any, monkeypatch: pytest.MonkeyPatch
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
    assert (await client.delete(path)).status_code == 409
    assert tasks.get(binding["manager_task_id"]).state == "active"
    assert (
        store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload["manager_operation"]
        == marker
    )
    monkeypatch.setattr(store, "_clock", lambda: started + 10 * 60 + 1)
    removed = await client.delete(path)
    assert removed.status_code == 200, removed.text
    assert store.get_doc(project, slack_link.BINDING_KIND, binding["id"]) is None
    task = tasks.get(binding["manager_task_id"])
    assert task is None or task.state == "deleted"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["quota", "storage"])
@pytest.mark.parametrize("operation_fails", [False, True])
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
async def test_link_retries_a_failed_initial_manager_creation(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    tasks = app.state.scheduled_task_store
    create = tasks.create
    attempted: list[str] = []

    def fail_once(task_id: str, *args: Any, **kwargs: Any) -> Any:
        attempted.append(task_id)
        if len(attempted) == 1:
            raise OmnigentError("Try linking again", code=ErrorCode.CONFLICT)
        return create(task_id, *args, **kwargs)

    monkeypatch.setattr(tasks, "create", fail_once)
    first = await _link(client, project)
    assert first.status_code == 200, first.text
    assert first.json()["manager_state"] == "needs_repair"
    assert first.json()["manager_reason"] == "Try linking again"
    retried = await _link(client, project)
    assert retried.status_code == 200, retried.text
    assert attempted == [retried.json()["manager_task_id"]] * 2
    assert retried.json()["manager_state"] == "active"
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
@pytest.mark.parametrize("owner_action", ["pause", "reset", "edit", "shared-edit"])
async def test_owner_pause_wins_during_repair(
    make: Any, monkeypatch: pytest.MonkeyPatch, owner_action: str
) -> None:
    """Owner changes survive Repair, including retirement of a shared automatic task."""
    import asyncio

    from omnigent.server.routes import _workspace_validation

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    binding = (await _link(client, project)).json()
    tasks = app.state.scheduled_task_store
    original = tasks.get(binding["manager_task_id"])
    app.state.factory.conversation_store.update_conversation(original.session_id, archived=True)
    if owner_action == "shared-edit":
        from omnigent.server.auth import LEVEL_READ

        app.state.permission_store.grant_for_scheduled_task(BOB, original.id, LEVEL_READ)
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

    # The external host filesystem reply holds preparation while the owner acts.
    monkeypatch.setattr(_workspace_validation, "_ask_host_stat", slow_host)
    repairing = asyncio.create_task(client.post(f"{_links(project)}/{binding['id']}/repair"))
    winner = None
    try:
        await asyncio.wait_for(reached.wait(), 30)
        changed = await client.patch(
            f"/v1/scheduled-tasks/{original.id}",
            json=(
                {"state": "paused"}
                if owner_action == "pause"
                else {"session_id": None}
                if owner_action == "reset"
                else {"prompt": original.prompt + "\nThe owner changed these instructions."}
            ),
        )
        assert changed.status_code == 200, changed.text
        winner = tasks.get(original.id)
    finally:
        release.set()
        result = await repairing
    saved = tasks.get(original.id)
    if owner_action == "pause":
        assert result.status_code in (200, 409), result.text
        assert saved.state == "paused"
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
    repaired = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert repaired.status_code == 200, repaired.text
    saved = tasks.get(repaired.json()["manager_task_id"])
    assert saved.state == "paused"
    assert saved.session_id != task.session_id
    assert _usable_manager_session(app.state.factory, saved) == saved.session_id
    resumed = await client.patch(f"/v1/scheduled-tasks/{saved.id}", json={"state": "active"})
    assert resumed.status_code == 200, resumed.text
    assert tasks.get(saved.id).state == "active"
    assert _usable_manager_session(app.state.factory, tasks.get(saved.id)) == saved.session_id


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
@pytest.mark.parametrize("bypass", ["flag-off", "owner-off"])
@pytest.mark.parametrize("marked", [False, True], ids=["ordinary", "marked"])
@pytest.mark.parametrize(
    "reset",
    [
        {"session_id": None},
        {"session_mode": "new"},
        {"workspace": "/new-home"},
        {"state": "active"},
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
    else:
        app.state.factory._enabled_for = lambda *args: False

    def unexpected(*args: Any) -> None:
        pytest.fail("Manager preparation must not run")

    async def unexpected_host_check(*args: Any) -> None:
        pytest.fail("Manager routing must not run")

    app.state.factory.slack_manager_prepare_reset = unexpected
    app.state.factory.slack_manager_check_host = unexpected_host_check
    before = tasks.get(task_id)
    with _statements([get_or_create_engine(db_uri)]) as statements:
        response = await client.patch(f"/v1/scheduled-tasks/{task_id}", json=reset)
    assert response.status_code == 200, response.text
    current = tasks.get(task_id)
    expected_session = before.session_id if reset == {"prompt": None} else None
    assert current.session_id == expected_session
    ordinary_state = "completed" if completed and "rrule" not in reset else "active"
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
        with _statements([get_or_create_engine(db_uri)]) as queries:
            result = await check(*args)
        placement_reads.extend(queries)
        return result

    app.state.factory.slack_manager_check_host = measured_check
    with _statements([get_or_create_engine(db_uri)]) as statements:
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
    with _statements([get_or_create_engine(db_uri)]) as statements:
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
    + [("reset", "deleted", True)],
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
    with _statements([get_or_create_engine(db_uri)]) as statements:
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
    with _statements([get_or_create_engine(db_uri)]) as statements:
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
