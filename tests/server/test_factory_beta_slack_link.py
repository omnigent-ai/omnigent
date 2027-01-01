"""Slack link, watcher and ticket-label journeys guard claims, destinations and lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from unittest.mock import Mock, patch

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.errors import OmnigentError
from omnigent.factory.beta import slack_link
from omnigent.factory.beta.connection_rules import (
    SOURCE_ID_FIELDS,
    ConnectionAccountRef,
    ConnectionRule,
    ConnectionRuleStore,
)
from omnigent.factory.beta.reply_settings import REPLY_SETTINGS_MAX_BYTES
from omnigent.factory.beta.slack_link import SlackLinkBody
from omnigent.factory.beta.store import WORKSPACE_SCOPE, BetaClaimTakenError
from omnigent.factory.beta.watcher_health import MANAGER_OPERATION_TIMEOUT_SECONDS
from omnigent.factory.managed_tasks import PROVIDERS, WatcherTarget, first_line_text
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.slack_trigger import ManagerPlacement
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, AuthProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.factory_team import team_hook
from tests._helpers.home_space import share_project
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.debug_log_helpers import capture_debug_rows
from tests.factory._beta_helpers import record_project_team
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
            executor: dict[str, Any] | None = None,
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
            seeded = await create_test_session(client, executor=executor)
            conversation = app.state.factory.conversation_store.get_conversation(seeded["id"])
            agent = app.state.agent_store.get(conversation.agent_id)
            app.state.agent_store.create(uuid.uuid4().hex, "slack-default", agent.bundle_location)
            app.state.picker_curation = replace(
                app.state.picker_curation, default_agent_name="slack-default"
            )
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
    app.state.host_store.update_harness_readiness(
        host_id, {"claude-native": True, "claude-sdk": True}
    )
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


TEAM_HOOK_ERROR = "team directory unavailable"


def _links(project: str) -> str:
    return f"/v1/projects/{project}/slack/links"


def _connection_usage(app: FastAPI, project: str) -> list[tuple[str, dict[str, Any]]]:
    """The project's stored connection usage events by name, once queued ones land.

    The stream orders a day's events by random id, so the order of writes isn't kept."""
    from tests.factory.test_beta_usage import _events

    events = _events(app.state.factory, project)
    return sorted(
        (
            (event["name"], event["props"])
            for event in events
            if event["name"].startswith("connection.")
        ),
        key=lambda name_and_props: name_and_props[0],
    )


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


def _fire_deps(app: FastAPI, runtime: Any = None) -> Any:
    """The fire's dependencies off *app*'s state, as the server wires them."""
    from omnigent.server.scheduled.fire import FireDeps

    state = app.state
    runtime = runtime or state.factory
    return FireDeps(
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


async def _fire(
    app: FastAPI,
    task: Any,
    *,
    runtime: Any = None,
    prompts: list[str] | None = None,
) -> tuple[list[tuple[str, str]], Any]:
    from omnigent.server.scheduled.fire import build_on_fire
    from omnigent.server.scheduled.source_session import run_prompt_text
    from tests.server.scheduled.test_fire import _drain

    state = app.state
    delivered: list[tuple[str, str]] = []

    async def dispatch(conversation: Any, effective: Any) -> None:
        delivered.append((conversation.id, effective.prompt))
        if prompts is not None:
            prompts.append(run_prompt_text(effective))

    deps = _fire_deps(app, runtime)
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


def _reply(app: FastAPI, session_id: str, text: str) -> None:
    """Add a watcher's completed reply to its session."""
    from omnigent.entities import MessageData, NewConversationItem

    reply = MessageData(
        role="assistant", agent="manager", content=[{"type": "output_text", "text": text}]
    )
    app.state.factory.conversation_store.append(
        session_id, [NewConversationItem(type="message", response_id="t", data=reply)]
    )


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
async def test_link_prepares_an_unfiled_manager_with_automatic_review(make: Any) -> None:
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS

    app, _, _, _, task = await _manager(make, executor={"config": {"harness": "claude-native"}})
    assert task.project_id is None and task.host_id is not None
    # A personal project's watcher runs as its owner and names no team.
    assert (task.user_id, task.owner_team) == (ALICE, None)
    session = app.state.factory.conversation_store.get_conversation(task.session_id)
    assert session.project_id is None
    assert session.terminal_launch_args == PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "project-over-default",
        "native-harness-override",
        "prefer-codex",
        "native-order",
        "unsupported-default",
        "unknown-host",
        "project-outside-picker",
        "missing-default-native-fallback",
        "private",
        "project-harness-unavailable",
        "project-sdk-unavailable",
        "blocked",
    ],
)
async def test_link_selects_watcher_agent(make: Any, scenario: str) -> None:
    from omnigent.harness_plugins import (
        CLAUDE_NATIVE_CODING_AGENT,
        CODEX_NATIVE_CODING_AGENT,
        DEVIN_NATIVE_CODING_AGENT,
    )
    from omnigent.server.bundles import bundle_location
    from tests.server.helpers import build_agent_bundle

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    agents = app.state.agent_store
    candidates = []
    natives = (DEVIN_NATIVE_CODING_AGENT, CODEX_NATIVE_CODING_AGENT, CLAUDE_NATIVE_CODING_AGENT)
    for index, native in enumerate(natives, 1):
        agent_id = uuid.UUID(int=index).hex
        harness = native.harness
        if scenario == "native-harness-override" and native == CLAUDE_NATIVE_CODING_AGENT:
            harness = "claude-sdk"
        bundle = build_agent_bundle(native.agent_name, executor={"config": {"harness": harness}})
        location = bundle_location(agent_id, bundle)
        app.state.factory.artifact_store.put(location, bundle)
        candidates.append(agents.create(agent_id, native.agent_name, location))
    devin, codex, claude = candidates
    default = {
        "project-over-default": devin.name,
        "missing-default-native-fallback": "missing",
        "private": devin.name,
        "prefer-codex": codex.name,
        "unsupported-default": devin.name,
    }
    app.state.picker_curation = replace(
        app.state.picker_curation,
        restrict_to_agent_names=(devin.name,)
        if scenario == "project-outside-picker"
        else (devin.name, codex.name, claude.name),
        default_agent_name=default.get(scenario),
    )
    (host_id,) = app.state.host_registry.online
    readiness = {
        "devin-native": scenario
        in ("private", "project-outside-picker", "native-order", "project-over-default"),
        "codex-native": scenario in ("prefer-codex", "native-order", "unsupported-default"),
        "claude-native": scenario not in ("blocked", "native-harness-override"),
        "claude-sdk": scenario == "native-harness-override",
    }
    app.state.host_store.update_harness_readiness(
        host_id, {} if scenario == "unknown-host" else readiness
    )
    if scenario in (
        "project-over-default",
        "private",
        "project-outside-picker",
        "project-harness-unavailable",
        "project-sdk-unavailable",
    ):
        configured = devin if scenario == "project-harness-unavailable" else claude
        if scenario == "project-sdk-unavailable":
            configured = agents.get_by_name("slack-default")
        if scenario == "private":
            configured = agents.create_user_agent(
                uuid.uuid4().hex, claude.name, claude.bundle_location, BOB
            )
        app.state.factory._project_store.update(
            project, user_id=ALICE, config={"agent_id": configured.id}
        )

    response = await _link(client, project)
    assert response.status_code == 200, response.text
    binding = response.json()
    if scenario in (
        "blocked",
        "unknown-host",
        "project-harness-unavailable",
        "project-sdk-unavailable",
    ):
        assert binding["manager_state"] == "needs_repair"
        assert not binding.get("manager_task_id")
        reason = binding["manager_reason"].lower()
        assert "host" in reason or "harness" in reason
        if scenario == "project-harness-unavailable":
            assert "devin-native" in reason
        if scenario == "project-sdk-unavailable":
            assert "claude-sdk" in reason
        listing = await client.get(_links(project))
        assert listing.status_code == 200, listing.text
        assert listing.json()["data"][0]["manager_reason"] == binding["manager_reason"]
        return
    expected = {"private": devin, "prefer-codex": codex}.get(scenario, claude)
    task = app.state.scheduled_task_store.get(binding["manager_task_id"])
    assert task.agent_id == expected.id

    if scenario in ("prefer-codex", "native-order", "unsupported-default"):
        if scenario == "unsupported-default":
            readiness["claude-native"] = False
            app.state.host_store.update_harness_readiness(host_id, readiness)
        else:
            app.state.picker_curation = replace(
                app.state.picker_curation,
                default_agent_name=codex.name if scenario == "native-order" else None,
            )
        repaired = await client.post(f"{_links(project)}/{binding['id']}/repair")
        assert repaired.status_code == 200, repaired.text
        replacement = app.state.scheduled_task_store.get(repaired.json()["manager_task_id"])
        assert replacement.id != task.id
        assert replacement.agent_id == (claude.id if expected == codex else codex.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", ["wrong", "correct"])
async def test_repair_selects_watcher_agent(make: Any, saved: str) -> None:
    app, client, project, binding, original = await _manager(make)
    agents = app.state.agent_store
    selected = agents.get(original.agent_id)
    app.state.picker_curation = replace(
        app.state.picker_curation, default_agent_name=selected.name
    )
    if saved == "wrong":
        selected = agents.create(uuid.uuid4().hex, "project-agent", selected.bundle_location)
    app.state.factory._project_store.update(
        project, user_id=ALICE, config={"agent_id": selected.id}
    )
    claim = _claim(app)
    response = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert response.status_code == 200, response.text
    assert response.json()["id"] == binding["id"] and _claim(app) == claim
    task = app.state.scheduled_task_store.get(response.json()["manager_task_id"])
    assert task.id != original.id
    assert task.session_id != original.session_id
    assert task.agent_id == selected.id
    assert (
        app.state.factory.conversation_store.get_conversation(task.session_id).agent_id
        == selected.id
    )


@pytest.mark.asyncio
async def test_failed_watcher_repair_reason_is_private_and_clears_on_recovery(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, project, binding, original = await _manager(make)
    SqlProjectShareProvider(db_uri).grant(
        app.state.factory.project(project), BOB, LEVEL_READ, actor=ALICE
    )
    links = _links(project)
    repair = f"{links}/{binding['id']}/repair"
    app.state.host_store.update_harness_readiness(original.host_id, {"claude-sdk": False})
    failed = await client.post(repair)
    assert failed.status_code == 400, failed.text
    owner = (await client.get(links)).json()["data"][0]
    assert owner["manager_state"] == "needs_repair"
    assert owner["manager_task_id"] == original.id
    assert "harness" in owner["manager_reason"].lower()
    repair_health = {"action": "repair_watcher", "reason": owner["manager_reason"]}
    assert owner["health"] == {"state": "needs_repair", **repair_health}
    reader = (await client.get(links, headers=BOB_HEADERS)).json()["data"][0]
    assert reader["manager_state"] == "needs_repair"
    assert reader["health"] == {"state": "needs_repair"}
    assert "manager_reason" not in reader and "manager_task_id" not in reader

    app.state.host_store.update_harness_readiness(original.host_id, {"claude-sdk": True})
    # Older servers release the lease without clearing selection advice.
    store = app.state.factory.beta
    cleanup = store.cleanup_claim_metadata

    def old_release(scope, kind, key, metadata, **kwargs):
        return cleanup(
            scope,
            kind,
            key,
            {k: v for k, v in metadata.items() if k != "manager_selection_reason"},
            **kwargs,
        )

    monkeypatch.setattr(store, "cleanup_claim_metadata", old_release)
    recovered = await client.post(repair)
    assert recovered.status_code == 200, recovered.text
    assert (
        store.get_doc(project, slack_link.BINDING_KIND, binding["id"]).payload[
            "manager_selection_reason"
        ]["manager_task_id"]
        == original.id
    )
    owner = (await client.get(links)).json()["data"][0]
    assert owner["manager_state"] == "active"
    assert owner["manager_task_id"] != original.id
    assert "manager_reason" not in owner
    # Guards that a mismatched session is rejected before any permission read; outcome-only
    # asserts can't see the order.
    watcher = app.state.scheduled_task_store.get(owner["manager_task_id"])
    app.state.factory.conversation_store.update_conversation(watcher.session_id, archived=True)
    with recorded_statements(engines=[sa.Engine]) as statements:
        archived = (await client.get(links)).json()["data"][0]
    assert archived["manager_state"] == "needs_repair"
    assert not any("session_permissions" in sql for sql in statements), statements


@pytest.mark.asyncio
async def test_a_link_reads_the_health_a_rule_beside_the_same_lead_reads(
    make: Any, db_uri: str
) -> None:
    """A Slack link and a GitHub rule share one health judgment: the owner sees its action,
    a reader only its state, as the Lead stops and then each watcher's session is lost."""
    from omnigent.factory.beta import slack_manager

    app, client, project, _, task = await _manager(make)
    factory = app.state.factory
    record = factory.project(project)
    SqlProjectShareProvider(db_uri).grant(record, BOB, LEVEL_READ, actor=ALICE)
    github = _saved_rule(factory, project, record.user_id, "github", "example/widgets")
    placement = ManagerPlacement(host_id=task.host_id)
    await asyncio.to_thread(
        slack_manager.ensure_manager,
        factory,
        record,
        github,
        task.agent_id,
        placement=placement,
        team=None,
        actor=record.user_id,
    )
    rule_url = f"/v1/projects/{project}/connections/rules/{github.connection_id}"

    async def health(headers: dict[str, str] | None = None) -> list[dict[str, Any]]:
        link = (await client.get(_links(project), headers=headers)).json()["data"][0]
        return [link["health"], (await client.get(rule_url, headers=headers)).json()["health"]]

    conversations = factory.conversation_store
    rule_doc = factory.beta.get_doc(project, "connection_rule", github.connection_id)
    rule_task = app.state.scheduled_task_store.get(rule_doc.payload["manager_task_id"])
    steps = [
        ({"state": "healthy", "action": None, "reason": None}, None),
        (
            {"state": "lead_not_started", "action": "delivery_recovery", "reason": None},
            [factory.live_router_session(record).id],
        ),
        (
            {"state": "needs_repair", "action": "repair_watcher", "reason": None},
            [task.session_id, rule_task.session_id],
        ),
    ]
    for expected, archive in steps:
        for session_id in archive or []:
            conversations.update_conversation(session_id, archived=True)
        assert await health() == [expected, expected]
        assert await health(BOB_HEADERS) == [{"state": expected["state"]}] * 2


@pytest.mark.asyncio
async def test_a_link_whose_document_is_gone_still_reports_health(make: Any) -> None:
    """A link unlinked after a route read it, while its watcher still exists, needs Repair,
    with health for every caller. Only a concurrent Unlink reaches this in a route, so the
    check is called directly."""
    from omnigent.factory.beta import slack_manager

    app, client, project, _, _ = await _manager(make)
    factory = app.state.factory
    [listed] = (await client.get(_links(project))).json()["data"]
    # Unlink's own removal, which leaves the watcher for its later retirement.
    removed = factory.beta.delete_with_claim(
        project, slack_link.BINDING_KIND, listed["id"], claim_kind=slack_link.CLAIM_KIND
    )
    assert removed is not None
    for can_manage, expected in (
        (True, {"state": "needs_repair", "action": "repair_watcher", "reason": None}),
        (False, {"state": "needs_repair"}),
    ):
        # A route's view, as it is before its state is added.
        view = {
            key: value for key, value in listed.items() if key not in ("health", "manager_state")
        }
        state = await asyncio.to_thread(
            slack_manager.manager_state,
            factory,
            factory.project(project),
            view,
            can_manage=can_manage,
        )
        assert (state, view["health"]) == ("needs_repair", expected)


@pytest.mark.asyncio
async def test_only_the_owner_changes_links_and_a_manager_is_refused(
    make: Any, db_uri: str
) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
    assert entity is not None
    SqlProjectShareProvider(db_uri).grant(entity, BOB, LEVEL_MANAGE, actor=ALICE)
    links = _links(project)
    assert (await client.get(links, headers=BOB_HEADERS)).json() == {
        "object": "list",
        "data": [],
        "next_cursor": None,
    }
    for method, path in (
        ("POST", links),
        ("POST", f"{links}/{uuid.uuid4().hex}/repair"),
        ("POST", f"{links}/{uuid.uuid4().hex}/pause"),
        ("POST", f"{links}/{uuid.uuid4().hex}/resume"),
        ("PUT", f"{links}/{uuid.uuid4().hex}/reply-settings"),
        ("DELETE", f"{links}/{uuid.uuid4().hex}"),
        ("GET", f"/v1/projects/{project}/slack/audit"),
    ):
        # The owner gate answers before a malformed reply settings body is read.
        body = {"channel_id": CHANNEL} if method == "POST" else None
        raw = b"{" if method == "PUT" else None
        headers = {**BOB_HEADERS, "Content-Type": "application/json"}
        response = await client.request(method, path, json=body, content=raw, headers=headers)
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
        "account_ref": {"principal_user_id": ALICE},
        "manager_task_id": linked["manager_task_id"],
        "created_manager_task_id": linked["manager_task_id"],
        "desired_state": "active",
        "manager_operation_pending": False,
        "manager_state": "active",
        "health": {"state": "healthy", "action": None, "reason": None},
        "allow_lead_reply": True,
        "ask_ticket_link": False,
        "post_as_bot": True,
        "post_as_bot_available": False,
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
    # A save replaces all three settings, stores booleans and never touches the watcher.
    settings, tasks = f"{links}/{linked['id']}/reply-settings", app.state.scheduled_task_store
    watchers = tasks.list(owner_user_id=ALICE)
    off = {"allow_lead_reply": False, "ask_ticket_link": True, "post_as_bot": True}
    for refused in (
        {**off, "post_ticket_link": False},
        {**off, "post_as_bot": 1},
        {"post_as_bot": True},
    ):
        assert (await client.put(settings, json=refused)).status_code == 422, refused
    padded = json.dumps(off).encode() + b" " * REPLY_SETTINGS_MAX_BYTES
    for raw, status in ((b"{", 422), (padded, 413)):
        response = await client.put(
            settings, content=raw, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == status, raw[:8]
    saved = (await client.put(settings, json=off)).json()
    assert saved == {**linked, "allow_lead_reply": False, "post_as_bot": False}
    assert (await client.get(links)).json()["data"] == [saved]
    stored = app.state.factory.beta.get_doc(project, "slack_binding", linked["id"]).payload
    assert (
        stored["allow_lead_reply"] is stored["ask_ticket_link"] is stored["reply_as_bot"] is False
    )
    on = {**off, "allow_lead_reply": True, "post_as_bot": False}
    assert (await client.put(settings, json=on)).json() == {
        **linked,
        "ask_ticket_link": True,
        "post_as_bot": False,
    }
    # With a repair left unfinished, a save shows the manager state and reason a read does.
    unfinished = {"manager_operation": {"token": "abandoned", "started_at": 0}}
    kind, claim = slack_link.BINDING_KIND, slack_link.CLAIM_KIND
    assert app.state.factory.beta.update_claim_metadata(
        project, kind, linked["id"], unfinished, claim_kind=claim
    )
    during = (await client.put(settings, json=on)).json()
    assert during["manager_state"] == "needs_repair"
    assert during == (await client.get(links)).json()["data"][0]
    assert tasks.list(owner_user_id=ALICE) == watchers

    assert (await client.delete(f"{links}/{linked['id']}")).json()["deleted"] is True
    second = (await _link(client, project, "C0SECOND")).json()
    assert [link["id"] for link in (await client.get(links)).json()["data"]] == [second["id"]]
    assert (await client.delete(f"{links}/{linked['id']}")).status_code == 404
    before = app.state.scheduled_task_store.list(owner_user_id=ALICE)
    app.state.picker_curation = replace(app.state.picker_curation, default_agent_name="missing")
    assert (await _link(client, project, "C0NOAGENT")).status_code == 400
    assert _claim(app, "C0NOAGENT") is None
    assert app.state.scheduled_task_store.list(owner_user_id=ALICE) == before


@pytest.mark.asyncio
async def test_a_team_projects_link_offers_no_sender_and_keeps_posting_as_omni(
    make: Any, db_uri: str
) -> None:
    from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
    from omnigent.db.db_models import current_workspace_id
    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.beta.kinds import DOC_KINDS
    from omnigent.factory.beta.reply_settings import TEAM_POSTS_AS_BOT
    from omnigent.factory.team import FactoryTeam

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    factory = app.state.factory
    factory.slack_reply_instructions = lambda *_: "Reply as the bot."
    calls: list[str] = []

    def team_of(found: Any) -> FactoryTeam | None:
        # The managed hook reads its database, so it must never run on the event loop.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            calls.append(found.id)
        else:
            calls.append("on the event loop")
        return FactoryTeam("team-1", "principal-1", "host-1") if found.id == project else None

    factory.factory_team = team_of
    record_project_team(db_uri, project, "team-1")
    factory.slack_bot_in_channel = lambda _project, _channel: True

    async def once(sent: Any) -> httpx.Response:
        # Each request reads the team once, off the loop, however many views it builds.
        calls.clear()
        response = await sent
        assert calls == [project], response.text
        return response

    linked = (await once(_link(client, project))).json()
    # The bot is the only sender, so the view offers no choice of one.
    assert (linked["post_as_bot"], linked["post_as_bot_available"]) == (True, False)
    settings = f"{_links(project)}/{linked['id']}/reply-settings"
    bot_off = {"allow_lead_reply": True, "ask_ticket_link": False, "post_as_bot": False}
    refused = await once(client.put(settings, json=bot_off))
    assert refused.status_code == 400 and TEAM_POSTS_AS_BOT in refused.text
    off = {"allow_lead_reply": False, "ask_ticket_link": False, "post_as_bot": True}
    saved = (await once(client.put(settings, json=off))).json()
    assert (saved["allow_lead_reply"], saved["post_as_bot"]) == (False, True)
    stored = factory.beta.get_doc(project, "slack_binding", linked["id"]).payload
    assert stored["reply_as_bot"] is True
    # Turning replies back on, as the settings form sends it, still posts as the bot.
    on = {"allow_lead_reply": True, "ask_ticket_link": False, "post_as_bot": saved["post_as_bot"]}
    assert (await once(client.put(settings, json=on))).json()["post_as_bot"] is True
    # A second link, past the cap as a lowered cap can leave one, goes in directly.
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.insert(SqlBetaFactoryDoc).values(
                workspace_id=current_workspace_id(),
                project_id=project,
                kind=DOC_KINDS["slack_binding"].code,
                doc_key=uuid.uuid4().hex.encode(),
                payload={**stored, "channel_id": "C0SECOND"},
                updated_at=1,
            )
        )
    listed = (await once(client.get(_links(project)))).json()["data"]
    assert [link["post_as_bot_available"] for link in listed] == [False, False]
    summary = await client.get(f"/v1/projects/{project}/factory/connections")
    assert summary.json()["slack_count"] == 2
    link = f"{_links(project)}/{linked['id']}"
    for sent in (client.post(f"{link}/pause"), client.post(f"{link}/resume"), client.delete(link)):
        changed = await once(sent)
        assert changed.status_code == 200, changed.text


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
async def test_one_slack_channel_per_project(make: Any, concurrent: bool) -> None:
    from omnigent.factory.beta import slack_manager

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    # Hold concurrent requests after both have seen an empty project.
    barrier = threading.Barrier(2 if concurrent else 1, timeout=10)
    sharing = app.state.factory_sharing_allowed = Mock(side_effect=lambda _: barrier.wait() >= 0)
    with patch.object(
        slack_manager, "ensure_manager", wraps=slack_manager.ensure_manager
    ) as setup:
        if concurrent:
            results = await asyncio.gather(_link(client, project), _link(client, project, "C0NEW"))
        else:
            results = [await _link(client, project), await _link(client, project, "C0NEW")]
        linked, refused = sorted(results, key=lambda response: response.status_code)
        assert (linked.status_code, refused.status_code) == (200, 409)
        setup.assert_called_once()
        assert sharing.call_count == (2 if concurrent else 1)
    assert linked.json()["channel_id"] in refused.text and "Unlink" in refused.text
    assert (await client.get(_links(project))).json()["data"] == [linked.json()]


@pytest.mark.asyncio
async def test_team_projects_link_without_the_owner_sharing_pilot(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verified team's new links skip its owner's sharing pilot, and settings say so."""
    from omnigent.factory.team import FactoryTeam

    app, client, project, _ = await make("factory", opted_in=True, people=True)

    async def available() -> bool:
        settings = await client.get(f"/v1/projects/{project}/factory")
        return settings.json()["slack_connection_available"]

    assert await available() is True
    app.state.factory_sharing_allowed = lambda _owner_id: False
    assert await available() is False
    assert (await _link(client, project)).status_code == 403

    # Settings read an unreadable team as unavailable; a new link fails without a claim.
    team_hook(app.state.factory, None, error=RuntimeError(TEAM_HOOK_ERROR))
    record_project_team(db_uri, project, "team-a")
    assert await available() is False
    assert (await _link(client, project)).status_code == 503
    assert _claim(app) is None
    principal = "team-principal@example.test"
    team_host = _connect_manager_host(app, db_uri, monkeypatch, owner=principal)
    lead = app.state.factory.live_router_session(app.state.factory.project(project))
    app.state.factory.conversation_store.set_host_id(lead.id, team_host, workspace="/home/owner")
    team = FactoryTeam("team-a", principal, team_host)
    app.state.factory.factory_team = lambda _project: team
    app.state.factory.slack_bot_in_channel = lambda _project, _channel: True
    assert await available() is True
    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    # The watcher, kept for Repair, records the project's team as given and still runs as
    # the project's owner.
    doc = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, linked.json()["id"])
    watcher = app.state.scheduled_task_store.get(doc.payload["manager_task_id"])
    assert (watcher.owner_team, watcher.user_id) == ("team-a", ALICE)
    # Preparing the session checks the team host as fire does, so the watcher runs there.
    # Until it runs as its team, it reads as needing repair.
    assert linked.json()["manager_state"] == "needs_repair"
    assert watcher.host_id == team_host

    # A retry for the linked channel fails the same way and leaves the link and claim alone.
    before = _stored(app, project)
    team_hook(app.state.factory, None, error=RuntimeError(TEAM_HOOK_ERROR))
    assert (await _link(client, project)).status_code == 503
    assert _stored(app, project) == before


async def _team_project(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, **options: Any
) -> Any:
    """Alice's verified team project, its Lead on the team's host and its bot in channels."""
    from omnigent.factory.team import FactoryTeam

    app, client, project, _ = await make("factory", opted_in=True, people=True, **options)
    factory, principal = app.state.factory, "team-principal@example.test"
    team_host = _connect_manager_host(app, db_uri, monkeypatch, owner=principal)
    lead = factory.live_router_session(factory.project(project))
    factory.conversation_store.set_host_id(lead.id, team_host, workspace="/home/owner")
    factory.factory_team = lambda _project: FactoryTeam("team-a", principal, team_host)
    factory.slack_bot_in_channel = lambda _project, _channel: True
    record_project_team(db_uri, project, "team-a")
    return app, client, project


def _stored(app: FastAPI, project: str) -> tuple[Any, ...]:
    links = app.state.factory.beta.list_docs(project, slack_link.BINDING_KIND, limit=2)
    return _claim(app), [(doc.key, doc.payload) for doc in links.items]


SLACK_REFUSALS = {
    "editor": (LEVEL_EDIT, "team", 403),
    "viewer": (LEVEL_READ, "team", 403),
    "non_member": (None, "team", 404),
    "personal_manager": (LEVEL_MANAGE, "personal", 404),
    "unreadable_team": (LEVEL_MANAGE, "unreadable", 503),
    "unreadable_viewer": (LEVEL_READ, "unreadable", 403),
    # A Manager's agent session works for someone else, so it never has their controls.
    "managers_session": (LEVEL_MANAGE, "team", 403),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("who", SLACK_REFUSALS)
async def test_slack_controls_refuse_callers_without_the_creators_controls(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """Below Manager, off a team or from a session, every Slack control refuses with no change."""
    from tests.server.routes.test_factory_routes import _from_agent

    level, team, status = SLACK_REFUSALS[who]
    app, client, project = await _team_project(make, db_uri, monkeypatch)
    linked = (await _link(client, project)).json()
    if level is not None:
        share_project(db_uri, project, BOB, level)
    if team == "personal":
        app.state.factory.factory_team = None
        record_project_team(db_uri, project, None)
    elif team != "team":
        team_hook(app.state.factory, None, error=RuntimeError(TEAM_HOOK_ERROR))
    headers = _from_agent(db_uri, BOB) if who == "managers_session" else BOB_HEADERS
    link, before = f"{_links(project)}/{linked['id']}", _stored(app, project)
    settings = {"allow_lead_reply": False, "ask_ticket_link": False, "post_as_bot": True}
    for method, path, body in (
        ("POST", _links(project), {"channel_id": CHANNEL}),
        ("POST", f"{link}/repair", None),
        ("POST", f"{link}/pause", None),
        ("POST", f"{link}/resume", None),
        ("PUT", f"{link}/reply-settings", settings),
        ("GET", f"/v1/projects/{project}/slack/audit", None),
        ("DELETE", link, None),
    ):
        response = await client.request(method, path, json=body, headers=headers)
        assert response.status_code == status, (method, path, response.text)
        assert _stored(app, project) == before, (method, path)


@pytest.mark.asyncio
async def test_a_team_managers_link_needs_the_bot_in_its_channel(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Manager's link records them as its linker, and only the bot may post to it."""
    from tests.server.routes.test_factory_routes import _from_agent

    app, client, project = await _team_project(make, db_uri, monkeypatch)
    factory = app.state.factory
    share_project(db_uri, project, BOB, LEVEL_MANAGE)
    share_project(db_uri, project, CAROL, LEVEL_EDIT)

    async def creator_controls(headers: dict[str, str] | None = None) -> bool:
        settings = await client.get(f"/v1/projects/{project}/factory", headers=headers)
        return settings.json()["creator_controls"]

    async def changed_controls() -> bool:
        """A Manager's settings change answers with the same view a read gives."""
        changed = await client.patch(
            f"/v1/projects/{project}/factory/settings",
            json={"max_concurrent_helpers": 4},
            headers=BOB_HEADERS,
        )
        assert changed.status_code == 200, changed.text
        return changed.json()["creator_controls"]

    assert [await creator_controls(), await creator_controls(BOB_HEADERS)] == [True, True]
    assert await changed_controls() is True
    assert await creator_controls({"X-Forwarded-Email": CAROL}) is False
    assert await creator_controls(_from_agent(db_uri, ALICE)) is False
    assert await creator_controls(_from_agent(db_uri, BOB)) is False

    def refused(*_: Any) -> bool:
        raise RuntimeError("Slack is unavailable")

    for hook, status, message in (
        (lambda *_: False, 409, "Invite @omni to the channel, then link it"),
        (lambda *_: None, 503, "Couldn't check the Slack channel; try again"),
        (refused, 503, "Couldn't check the Slack channel; try again"),
        (None, 409, "Slack channel checks aren't available on this server"),
    ):
        factory.slack_bot_in_channel = hook
        response = await client.post(
            _links(project), json={"channel_id": CHANNEL}, headers=BOB_HEADERS
        )
        assert (response.status_code, response.json()["error"]["message"]) == (status, message)
        assert _claim(app) is None
    checked: list[tuple[str, str]] = []
    factory.slack_bot_in_channel = lambda found, channel: (
        checked.append((found.id, channel)) or True
    )
    linked = await client.post(_links(project), json={"channel_id": CHANNEL}, headers=BOB_HEADERS)
    assert linked.status_code == 200, linked.text
    found = linked.json()
    assert (found["linked_by"], found["account_ref"]) == (BOB, {"principal_user_id": ALICE})
    assert checked == [(project, CHANNEL)]
    # A Manager's list shows the owner's full watcher row; an Editor's stays reduced.
    [full] = (await client.get(_links(project))).json()["data"]
    assert full["manager_state"] == "needs_repair"
    assert {"manager_task_id", "desired_state"} <= full.keys()
    assert (await client.get(_links(project), headers=BOB_HEADERS)).json()["data"] == [full]
    carol = {"X-Forwarded-Email": CAROL}
    [reduced] = (await client.get(_links(project), headers=carol)).json()["data"]
    # Only a manager sees the health's action and reason.
    assert reduced == {**{key: full[key] for key in reduced}, "health": {"state": "needs_repair"}}
    assert not {"manager_task_id", "manager_reason", "linked_by"} & reduced.keys()
    second = await client.post(
        _links(project), json={"channel_id": "C0SECOND"}, headers=BOB_HEADERS
    )
    assert second.status_code == 409 and _claim(app, "C0SECOND") is None
    # Only the bot posts on a team project, so a Manager can't turn it off either.
    before = _stored(app, project)
    bot_off = {"allow_lead_reply": True, "ask_ticket_link": False, "post_as_bot": False}
    settings = f"{_links(project)}/{found['id']}/reply-settings"
    assert (await client.put(settings, json=bot_off, headers=BOB_HEADERS)).status_code == 400
    assert _stored(app, project) == before
    audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
    assert ("linked", BOB) in {(event["action"], event["actor"]) for event in audit}
    # A personal row asks no hook, so even a failing one leaves it the owner's alone.
    team_hook(factory, None, error=RuntimeError(TEAM_HOOK_ERROR))
    record_project_team(db_uri, project, None)
    assert [await creator_controls(), await creator_controls(BOB_HEADERS)] == [True, False]
    assert await changed_controls() is False
    record_project_team(db_uri, project, "team-a")
    assert [await creator_controls(), await changed_controls()] == [False, False]


@pytest.mark.asyncio
async def test_a_managers_link_never_gives_the_owners_watcher_the_managers_agent(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watcher runs as the owner, so a Manager's private project agent isn't bound to it."""
    app, client, project = await _team_project(make, db_uri, monkeypatch)
    share_project(db_uri, project, BOB, LEVEL_MANAGE)
    agents, default = app.state.agent_store, app.state.agent_store.get_by_name("slack-default")
    private = agents.create_user_agent(
        uuid.uuid4().hex, "bobs-watcher", default.bundle_location, BOB
    )
    app.state.factory._project_store.update(
        project, user_id=ALICE, config={"agent_id": private.id}
    )
    linked = await client.post(_links(project), json={"channel_id": CHANNEL}, headers=BOB_HEADERS)
    assert linked.status_code == 200, linked.text
    doc = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, linked.json()["id"])
    watcher = app.state.scheduled_task_store.get(doc.payload["manager_task_id"])
    assert (watcher.user_id, watcher.agent_id) == (ALICE, default.id)


@pytest.mark.asyncio
async def test_a_link_saved_before_links_named_their_account_runs_as_its_linker(
    make: Any,
) -> None:
    """A link without ``account_ref`` ran as the person who linked it, and still does."""
    app, client, project, binding, task = await _manager(make)
    assert app.state.factory.beta.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {"account_ref": None},
        claim_kind=slack_link.CLAIM_KIND,
    )
    [listed] = (await client.get(_links(project))).json()["data"]
    assert (listed["account_ref"], listed["manager_state"]) == (None, "active")
    delivered, run = await _fire(app, task)
    assert len(delivered) == 1, run


@pytest.mark.asyncio
async def test_pilot_hook_allows_viewers_but_gates_higher_shares_and_new_links(
    make: Any, db_uri: str
) -> None:
    """Viewer grants stay available outside the pilot; higher grants and new links do not.
    Existing shares and links remain readable and revocable.
    """
    from omnigent.server.auth import SharingMode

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
        # Higher grants still need the owner's pilot seat, even when a Manager grants them.
        assert (await bob.put(f"{bob_shares}/{DANA}", json={"level": "editor"})).status_code == 403
        # Retrying a link that already exists returns it, not a refusal.
        retried = await bob.post(bob_links, json={"channel_id": "C0BOB"})
        assert retried.status_code == 200 and retried.json()["id"] == link_id
        assert (
            await alice.put(f"{bob_shares}/{DANA}", json={"level": "manager"})
        ).status_code == 403
        assert (await bob.put(f"{bob_shares}/{DANA}", json={"level": "viewer"})).status_code == 200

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
        assert (await bob.post(bob_links, json={"channel_id": "C0NEW"})).status_code == 403
        assert _claim(app, "C0NEW") is None
        app.state.factory_sharing_mode = lambda: SharingMode.OFF
        assert (await bob.put(f"{bob_shares}/{DANA}", json={"level": "viewer"})).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE])
async def test_project_members_read_only_sanitized_connection_details(
    make: Any, db_uri: str, level: int
) -> None:
    from omnigent.server.feature_flags import resolve_feature_flags
    from tests.server.helpers import create_test_session

    app, client, project, _ = await make("factory,automations_v2", opted_in=True, people=True)
    _mount_automations(app)
    linked = (await _link(client, project)).json()
    store = app.state.scheduled_task_store
    private_prompt = (
        "This automation watches Jira and starts one Omnigent session per matching issue.\n"
        "Private project rules"
    )
    automation = store.create(
        uuid.uuid4().hex,
        "Private intake name",
        private_prompt,
        "FREQ=MINUTELY",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
        project_id=project,
    )
    store.create(
        uuid.uuid4().hex,
        "Other project intake",
        private_prompt,
        "FREQ=MINUTELY",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
        project_id=await _project(client, db_uri),
    )
    entity = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
    assert entity is not None
    SqlProjectShareProvider(db_uri).grant(entity, BOB, level, actor=ALICE)

    # Every reader learns whether this deployment can post as the bot.
    app.state.factory.slack_reply_instructions = lambda *_: None
    listed = (await client.get(_links(project), headers=BOB_HEADERS)).json()
    assert listed["object"] == "list" and listed["next_cursor"] is None
    assert {item["channel_id"]: item for item in listed["data"]} == {
        CHANNEL: {
            "object": "project.slack_link",
            "id": linked["id"],
            "channel_id": CHANNEL,
            "team_id": None,
            "channel_name": None,
            "linked_at": linked["linked_at"],
            "desired_state": "active",
            "manager_state": "active",
            "health": {"state": "healthy"},
            "allow_lead_reply": True,
            "ask_ticket_link": False,
            "post_as_bot": True,
            "post_as_bot_available": True,
        },
    }
    summary = (
        await client.get(f"/v1/projects/{project}/factory/connections", headers=BOB_HEADERS)
    ).json()
    # The Jira automation is no connection: only rules and links count.
    assert summary == {
        "object": "project.connections",
        "configured_count": 1,
        "configured_count_more": False,
        "source_scan_complete": True,
        "sources": [],
        "slack_count": 1,
        "slack_count_more": False,
    }
    assert "Private" not in str(summary) and "manager_task_id" not in str(listed)
    refused = await client.post(
        _links(project), json={"channel_id": "C0OTHER"}, headers=BOB_HEADERS
    )
    assert refused.status_code == 404

    stranger = {"X-Forwarded-Email": "stranger@example.com"}
    assert (await client.get(_links(project), headers=stranger)).status_code == 404
    assert (
        await client.get(f"/v1/projects/{project}/factory/connections", headers=stranger)
    ).status_code == 404

    session_id = (await create_test_session(client))["id"]
    app.state.factory.conversation_store.set_conversation_project(session_id, project)
    store.create_run(uuid.uuid4().hex, automation.id, "succeeded", 1, conversation_id=session_id)
    path = f"/v1/scheduled-tasks/{automation.id}"
    detail = await client.get(path, headers=BOB_HEADERS)
    assert detail.status_code == 200, detail.text
    assert detail.json()["viewer_role"] == "viewer"
    assert detail.json()["prompt"] == private_prompt
    assert (
        await client.get(f"/v1/scheduled-tasks/{linked['manager_task_id']}", headers=BOB_HEADERS)
    ).status_code == 404
    history = await client.get(path + "/runs", headers=BOB_HEADERS)
    assert history.status_code == 200, history.text
    assert history.json()["runs"][0]["conversation_id"] == session_id
    assert (await client.get(f"/v1/sessions/{session_id}", headers=BOB_HEADERS)).status_code == 200
    for method, suffix, body in (
        ("PATCH", "", {"name": "Changed"}),
        ("PATCH", "", {"state": "paused"}),
        ("DELETE", "", None),
        ("POST", "/run", None),
        ("PUT", "/permissions", {"user_id": CAROL, "level": LEVEL_READ}),
    ):
        assert (
            await client.request(method, path + suffix, json=body, headers=BOB_HEADERS)
        ).status_code == 404
    assert (await client.get(path, headers=stranger)).status_code == 404
    assert (await client.get(path + "/runs", headers=stranger)).status_code == 404
    assert (await client.get(path)).json()["viewer_role"] == "owner"

    deleted = store.create(
        uuid.uuid4().hex,
        "Deleted automation",
        "Work",
        "FREQ=DAILY",
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        project_id=project,
    )
    store.delete(deleted.id)

    cursor = None
    visible = []
    empty_page = False
    for _ in range(10):
        params = {"project_id": project, "limit": 1, **({"after": cursor} if cursor else {})}
        with recorded_statements(engines=[sa.Engine]) as statements:
            response = await client.get(
                "/v1/scheduled-tasks/shared", params=params, headers=BOB_HEADERS
            )
        assert response.status_code == 200, response.text
        page = response.json()
        visible.extend(page["scheduled_tasks"])
        cursor = page["next_cursor"]
        empty_page |= not page["scheduled_tasks"] and cursor is not None
        task_pages = [sql for sql in statements if "ORDER BY scheduled_tasks.created_at" in sql]
        assert len(task_pages) == 1 and "LIMIT" in task_pages[0], statements
        if cursor is None:
            break
    assert cursor is None and empty_page
    assert [task["id"] for task in visible] == [automation.id]
    assert visible[0]["viewer_role"] == "viewer"
    for invalid in ("not-a-cursor", f"{2**63}:{automation.id}", f"-1:{automation.id}"):
        assert (
            await client.get(
                "/v1/scheduled-tasks/shared",
                params={"project_id": project, "after": invalid},
                headers=BOB_HEADERS,
            )
        ).status_code == 422
    assert (
        await client.get(
            "/v1/scheduled-tasks/shared", params={"project_id": project}, headers=stranger
        )
    ).status_code == 404

    from omnigent.server.auth import SharingMode

    conversations = app.state.factory.conversation_store
    store.update(automation.id, session_id=session_id, workspace="/workspace/project")
    conversations.set_host_id(session_id, None, workspace="/home/owner")
    app.state.factory_sharing_mode = lambda: SharingMode.RESTRICTED_READ_ONLY
    assert (await client.get(path, headers=BOB_HEADERS)).status_code == 404
    restricted = await client.get(
        "/v1/scheduled-tasks/shared", params={"project_id": project}, headers=BOB_HEADERS
    )
    assert restricted.status_code == 200 and restricted.json()["scheduled_tasks"] == []
    conversations.set_host_id(session_id, None, workspace="/workspace/project")
    assert (await client.get(path, headers=BOB_HEADERS)).status_code == 200
    app.state.factory_sharing_mode = lambda: SharingMode.ON

    if level == LEVEL_READ:
        SqlProjectShareProvider(db_uri).revoke(entity, BOB, actor=ALICE)
    elif level == LEVEL_EDIT:
        app.state.factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": False})
    else:
        app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "-factory,automations_v2"}
        )
    assert (await client.get(path, headers=BOB_HEADERS)).status_code == 404
    assert (await client.get(path + "/runs", headers=BOB_HEADERS)).status_code == 404
    assert (await client.get(f"/v1/sessions/{session_id}", headers=BOB_HEADERS)).status_code == 404
    with recorded_statements(engines=[sa.Engine]) as statements:
        refused_list = await client.get(
            "/v1/scheduled-tasks/shared", params={"project_id": project}, headers=BOB_HEADERS
        )
    assert refused_list.status_code == 404
    assert not any("FROM scheduled_tasks" in sql for sql in statements)


def _accounts(db_uri: str) -> tuple[Any, Any, Callable[[str], dict[str, str]]]:
    """Accounts-mode auth for Alice and Bob, their stored accounts, and request headers."""
    import jwt

    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.passwords import hash_password
    from tests.server.test_accounts import _make_accounts_config

    accounts = SqlAlchemyAccountStore(db_uri)
    for user in (ALICE, BOB):
        accounts.create_user_with_password(user, hash_password("example-password-1234"))
    config = _make_accounts_config()
    auth = UnifiedAuthProvider(source="accounts", accounts_config=config)

    def headers(user: str) -> dict[str, str]:
        claims = {
            "sub": user,
            "account_generation": accounts.login_snapshot(user)[1],
            "exp": time.time() + 600,
        }
        return {"Authorization": f"Bearer {jwt.encode(claims, config.cookie_secret, 'HS256')}"}

    return auth, accounts, headers


@pytest.mark.asyncio
async def test_accounts_readers_see_the_owners_live_watcher_state(make: Any, db_uri: str) -> None:
    import json

    from omnigent.db.db_models import SqlScheduledTask
    from omnigent.factory.beta.connection_rules import ConnectionAccountRef, ConnectionRuleStore
    from omnigent.server.passwords import hash_password
    from tests.server.test_factory_connection_rule_ownership import _rule

    auth, accounts, headers = _accounts(db_uri)
    app, client, project, _ = await make(
        "factory,automations_v2",
        opted_in=True,
        people=True,
        auth_provider=auth,
        account_store=accounts,
        headers=headers(ALICE),
    )
    _mount_automations(app, auth_provider=auth)
    with app.state.factory_owner_scope(ALICE):
        automation = app.state.scheduled_task_store.create(
            uuid.uuid4().hex,
            "Project automation",
            "Work",
            "FREQ=DAILY",
            ALICE,
            uuid.uuid4().hex,
            "UTC",
            project_id=project,
        )
    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    binding = linked.json()
    shared = await client.put(
        f"/v1/projects/{project}/factory/shares/{BOB}", json={"level": "viewer"}
    )
    assert shared.status_code == 200, shared.text
    task_path = f"/v1/scheduled-tasks/{automation.id}"
    assert (await client.get(task_path, headers=headers(BOB))).status_code == 200
    # A rule's watcher reads as managed, and like a Slack link's it stays out of a
    # collaborator's inherited reads.
    rule_id = uuid.uuid4().hex
    header = {"source": "jira", "factoryTarget": {"projectId": project, "ruleId": rule_id}}
    with app.state.factory_owner_scope(ALICE):
        watcher = app.state.scheduled_task_store.create(
            uuid.uuid4().hex,
            "Rule watcher",
            f"<!-- omnigent-trigger v1 {json.dumps(header)} -->\nWatch",
            "FREQ=HOURLY",
            ALICE,
            automation.agent_id,
            "UTC",
            session_mode="continue",
            project_id=project,
        )
    rule = replace(
        _rule(project, watcher, "jira", "current"),
        id=rule_id,
        account_ref=ConnectionAccountRef("example", ALICE),
    )
    assert ConnectionRuleStore(app.state.factory.beta).put(rule)
    watcher_path = f"/v1/scheduled-tasks/{watcher.id}"
    shared_list = {"project_id": project}
    owner_detail = (await client.get(watcher_path)).json()["managed_by"]
    assert owner_detail is not None and owner_detail["connection_id"] == rule_id
    assert (await client.get(watcher_path, headers=headers(BOB))).status_code == 404
    reader_list = (
        await client.get("/v1/scheduled-tasks/shared", params=shared_list, headers=headers(BOB))
    ).json()["scheduled_tasks"]
    assert watcher.id not in [item["id"] for item in reader_list]
    for state in ("active", "paused"):
        if state == "paused":
            paused = await client.post(f"{_links(project)}/{binding['id']}/pause")
            assert paused.status_code == 200, paused.text
        owner = await client.get(_links(project))
        assert owner.status_code == 200 and owner.json()["data"][0]["manager_state"] == state
        reader = await client.get(_links(project), headers=headers(BOB))
        assert reader.status_code == 200
        item = reader.json()["data"][0]
        assert item["manager_state"] == state and item["desired_state"] == state
        assert "manager_task_id" not in item and "manager_session_id" not in item
        assert (
            await client.post(f"{_links(project)}/{binding['id']}/resume", headers=headers(BOB))
        ).status_code == 404
        private_session = app.state.scheduled_task_store.get(binding["manager_task_id"]).session_id
        assert (
            await client.get(f"/v1/sessions/{private_session}", headers=headers(BOB))
        ).status_code == 404
    previous_generation = accounts.login_snapshot(ALICE)[1]
    accounts.update_password(
        ALICE, hash_password("rotated-example-password"), revoke_sessions=True
    )
    reader = await client.get(_links(project), headers=headers(BOB))
    assert reader.status_code == 200 and reader.json()["data"][0]["manager_state"] == "paused"
    assert (await client.get(task_path, headers=headers(BOB))).status_code == 200
    with app.state.scheduled_task_store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlScheduledTask)
            .where(
                SqlScheduledTask.id.in_([binding["manager_task_id"], automation.id, watcher.id])
            )
            .values(account_generation=previous_generation)
        )
    reader = await client.get(_links(project), headers=headers(BOB))
    assert reader.status_code == 200
    assert reader.json()["data"][0]["manager_state"] == "needs_repair"
    assert (await client.get(task_path, headers=headers(BOB))).status_code == 404
    listed = await client.get(
        "/v1/scheduled-tasks/shared", params={"project_id": project}, headers=headers(BOB)
    )
    assert listed.status_code == 200 and listed.json()["scheduled_tasks"] == []


@pytest.mark.asyncio
async def test_a_team_managers_watcher_changes_act_as_its_owner_with_accounts(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Manager's request carries their own account, so their changes to the owner's watcher
    run in the owner's account scope and are recorded as theirs, and a watcher that isn't the
    team's is refused first. Their new watcher is the owner's, prepared on the team's host,
    where this server leaves it paused."""
    from omnigent.db.db_models import SqlScheduledTask

    auth, accounts, headers = _accounts(db_uri)
    app, client, project = await _team_project(
        make,
        db_uri,
        monkeypatch,
        auth_provider=auth,
        account_store=accounts,
        headers=headers(ALICE),
    )
    binding = (await _link(client, project)).json()
    doc = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
    tasks, task_id = app.state.scheduled_task_store, doc.payload["manager_task_id"]
    share_project(db_uri, project, BOB, LEVEL_MANAGE)
    link, bob = f"{_links(project)}/{binding['id']}", headers(BOB)
    # Resume keeps a team's watcher paused until it runs as its team.
    for action, state in (("pause", "paused"), ("resume", "active")):
        changed = await client.post(f"{link}/{action}", headers=bob)
        assert changed.status_code == 200, changed.text
        assert (changed.json()["desired_state"], tasks.get(task_id).state) == (state, "paused")

    def team(value: str) -> None:
        with tasks._engine.begin() as connection:
            connection.execute(
                sa.update(SqlScheduledTask)
                .where(SqlScheduledTask.id == task_id)
                .values(owner_team=value)
            )

    # Another team's watcher isn't this team's, so Pause changes nothing.
    before = _stored(app, project)
    team("team-b")
    assert (await client.post(f"{link}/pause", headers=bob)).status_code == 409
    assert _stored(app, project) == before
    team("team-a")
    # A Manager's Repair replaces the owner's watcher. A failed one leaves its watcher to
    # retire, which the next one does first.
    rebuilt = await client.post(f"{link}/repair", headers=bob)
    assert rebuilt.status_code == 200, rebuilt.text
    with _sql_failure(tasks._engine, "INSERT INTO scheduled_tasks"):
        with pytest.raises(sa.exc.SQLAlchemyError):
            await client.post(f"{link}/repair", headers=bob)
    repaired = await client.post(f"{link}/repair", headers=bob)
    assert repaired.status_code == 200, repaired.text
    first, replacement = rebuilt.json()["manager_task_id"], repaired.json()["manager_task_id"]
    settings = {"allow_lead_reply": False, "ask_ticket_link": False, "post_as_bot": True}
    saved = await client.put(f"{link}/reply-settings", json=settings, headers=bob)
    assert saved.status_code == 200, saved.text
    unlinked = await client.delete(link, headers=bob)
    assert unlinked.status_code == 200, unlinked.text
    assert _stored(app, project) == (None, []) and tasks.get(replacement) is None
    relinked = await client.post(_links(project), json={"channel_id": CHANNEL}, headers=bob)
    assert relinked.status_code == 200, relinked.text
    found = relinked.json()
    assert (found["linked_by"], found["manager_state"]) == (BOB, "needs_repair")
    assert found.get("manager_reason") is None, found
    # The Manager's watcher is the owner's, prepared on the team's host the principal owns.
    team = app.state.factory.factory_team(None)
    watcher = tasks.get(found["manager_task_id"])
    assert (watcher.user_id, watcher.owner_team) == (ALICE, "team-a")
    assert watcher.host_id == team.host_id
    assert app.state.host_store.get_host(team.host_id).user_id == team.principal_id
    # Each watcher the Manager's Repairs, unlink and link created or retired is theirs.
    audit = (await client.get(f"/v1/projects/{project}/slack/audit", headers=bob)).json()["data"]
    actors = {(event["action"], event.get("manager_task_id")): event["actor"] for event in audit}
    changes = [
        ("removed", task_id),
        ("created", first),
        ("removed", first),
        ("created", replacement),
        ("removed", replacement),
        ("created", watcher.id),
    ]
    assert [actors[(f"manager_{change}", task)] for change, task in changes] == [BOB] * 6
    # This server prepares a team's watcher but leaves it paused; the deployment runs it.
    assert watcher.state == "paused" and tasks.list_runs(watcher.id) == ([], None)


@pytest.mark.asyncio
async def test_connection_summary_counts_each_providers_readable_rules(
    make: Any, db_uri: str
) -> None:
    from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
    from omnigent.db.db_models import current_workspace_id
    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.beta.connection_rules import RULE_CAP, ConnectionRuleStore
    from omnigent.factory.beta.kinds import DOC_KINDS
    from tests.server.test_factory_connection_rule_ownership import _rule

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    beta, url = app.state.factory.beta, f"/v1/projects/{project}/factory/connections"

    def seed(provider: str, *, paused: bool = False, copies: int = 0) -> None:
        state = "paused" if paused else "active"
        rule = replace(_rule(project, None, provider, "none"), desired_state=state)
        assert ConnectionRuleStore(beta).put(rule)
        # Writes are rate limited and capped, so more copies go in directly.
        payload = beta.get_doc(project, "connection_rule", rule.id).payload
        keys = [uuid.uuid4().hex for _ in range(copies)]
        with get_or_create_engine(db_uri).begin() as connection:
            for key in keys:
                connection.execute(
                    sa.insert(SqlBetaFactoryDoc).values(
                        workspace_id=current_workspace_id(),
                        project_id=project,
                        kind=DOC_KINDS["connection_rule"].code,
                        doc_key=key.encode(),
                        payload={**payload, "id": key},
                        updated_at=1,
                    )
                )

    # Rules count in provider order, paused ones too, and one the store can't read is skipped.
    seed("github", paused=True)
    seed("jira", copies=1)
    seed("jira", paused=True)
    assert beta.put_doc(project, "connection_rule", uuid.uuid4().hex, {"v": 1})
    await _link(client, project)
    summary = {
        "object": "project.connections",
        "configured_count": 5,
        "configured_count_more": False,
        "source_scan_complete": True,
        "sources": [
            {"provider": "jira", "automation_count": 3, "states": ["active", "paused"]},
            {"provider": "github", "automation_count": 1, "states": ["paused"]},
        ],
        "slack_count": 1,
        "slack_count_more": False,
    }
    assert (await client.get(url)).json() == summary
    # Every rule counts, past one page of a provider's list.
    seed("linear", copies=50)
    linear = {"provider": "linear", "automation_count": 51, "states": ["active"]}
    sources = [summary["sources"][0], linear, summary["sources"][1]]
    assert (await client.get(url)).json() == {
        **summary,
        "configured_count": 56,
        "sources": sources,
    }
    # Past the cap, which a lowered cap can leave, the summary counts no rules and says so.
    seed("pagerduty", copies=RULE_CAP)
    response = await client.get(url)
    assert response.status_code == 200
    assert response.json() == {
        **summary,
        "configured_count": 1,
        "configured_count_more": True,
        "source_scan_complete": False,
        "sources": [],
    }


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
@pytest.mark.parametrize(
    "relationship",
    [
        # Guards owner guidance; missed because conflicts discarded the holder.
        "owner",
        # Guards shared-project guidance; missed because conflicts ignored access.
        "member",
        # Guards project and owner privacy; missed because a known holder looks safe to name.
        "unrelated",
        # Guards undecidable claims; missed because known holders were never distinguished.
        "undecidable",
    ],
)
async def test_slack_link_conflict_identifies_only_accessible_holders(
    make: Any, db_uri: str, relationship: str
) -> None:
    from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
    from omnigent.db.db_models import current_workspace_id
    from omnigent.factory.beta.kinds import DOC_KINDS

    app, client, holder, _ = await make("factory", opted_in=True, people=True)
    assert (await _link(client, holder)).status_code == 200
    actor = ALICE if relationship == "owner" else BOB
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Forwarded-Email": actor},
    ) as caller:
        target = (await caller.post("/v1/projects", json={"name": "Target"})).json()["id"]
        app.state.factory.settings.update(target, actor_user_id=actor, changes={"enabled": True})
        if relationship == "member":
            entity = app.state.factory.project(holder)
            SqlProjectShareProvider(db_uri).grant(entity, actor, LEVEL_READ, actor=ALICE)
        if relationship == "undecidable":
            with app.state.factory.beta._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlBetaFactoryDoc)
                    .where(
                        SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                        SqlBetaFactoryDoc.project_id == WORKSPACE_SCOPE,
                        SqlBetaFactoryDoc.kind == DOC_KINDS[slack_link.CLAIM_KIND].code,
                        SqlBetaFactoryDoc.doc_key == CHANNEL.encode(),
                    )
                    .values(payload=sa.type_coerce(b"damaged", sa.LargeBinary))
                )
        refused = await _link(caller, target)
    assert refused.status_code == 409, refused.text
    expected = {
        "owner": (
            "That Slack channel is linked to your project Board. "
            "Open its Slack settings and unlink it there first."
        ),
        "member": (
            "That Slack channel is linked to Board, owned by Alice. Ask Alice to unlink it first."
        ),
        "unrelated": (
            "That Slack channel is linked to another project. A channel belongs to one "
            "project, so unlink it there first."
        ),
        "undecidable": (
            "That Slack channel is linked to another project. A channel belongs to one "
            "project, so unlink it there first."
        ),
    }
    body = refused.json()["error"]
    assert body["message"] == expected[relationship]
    # Only a member who can open the holder gets its link details; other errors keep their shape.
    assert body.get("details") == (
        {"holder_project": {"id": holder, "name": "Board"}} if relationship == "member" else None
    )
    if relationship == "undecidable":
        assert set(body) == {"code", "message"}
    if relationship in {"unrelated", "undecidable"}:
        assert "Board" not in refused.text and holder not in refused.text
        assert "Alice" not in refused.text and ALICE not in refused.text
    if relationship == "undecidable":
        with pytest.raises(BetaClaimTakenError) as conflict:
            app.state.factory.beta.put_with_claim(
                target,
                slack_link.BINDING_KIND,
                uuid.uuid4().hex,
                {"v": 1, "channel_id": CHANNEL},
                claim_kind=slack_link.CLAIM_KIND,
            )
        assert conflict.value.holder_project_id is None


@pytest.mark.asyncio
async def test_slack_link_conflict_names_the_owners_project_without_sign_in(make: Any) -> None:
    """Guards the single-person server; missed because an unnamed owner looked unknown."""
    app, client, holder, _ = await make("factory", opted_in=True)
    assert (await _link(client, holder)).status_code == 200
    target = (await client.post("/v1/projects", json={"name": "Target"})).json()["id"]
    app.state.factory.settings.update(target, actor_user_id=None, changes={"enabled": True})
    refused = await _link(client, target)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["message"].startswith(
        "That Slack channel is linked to your project "
    )


@pytest.mark.asyncio
async def test_link_changes_are_audited_oldest_first(make: Any) -> None:
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    binding = (await _link(client, project)).json()["id"]
    # A retried link changes nothing, so it counts nothing.
    assert (await _link(client, project)).json()["id"] == binding
    await client.delete(f"{_links(project)}/{binding}")
    assert _connection_usage(app, project) == [
        ("connection.added", {"provider": "slack"}),
        ("connection.removed", {"provider": "slack"}),
    ]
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


def _mount_automations(app: FastAPI, *, auth_provider: AuthProvider | None = None) -> None:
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
            auth_provider=auth_provider
            or (UnifiedAuthProvider(source="header") if app.state.factory.authenticated else None),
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
    + [pytest.param("off", {"session_mode": "new"}, id="off-new-session")]
    + [("lead-agent", action) for action in ("edit", "delete")],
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
    if mode in {"scoped-agent", "lead-agent"}:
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
        if mode == "lead-agent":
            from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
            from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

            conversations.set_labels(source.id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
            task = tasks.update(task.id, session_id=source.id, project_id=project)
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
        guarded = mode in (
            "generated",
            "opted-out",
            "damaged-binding",
            "unsupported-binding",
            "lead-agent",
        ) or (mode == "missing-binding" and operation == "run")
        if mode == "scoped-agent":
            # The watcher's continuation is unfiled, so a project agent sees it as missing.
            assert (response.status_code, len(reads)) == (404, 0), response.text
            assert tasks.get(task.id) == task
        elif guarded:
            assert response.status_code == 409, response.text
            assert response.json()["error"]["message"] == (
                "This automation is run by the project's Slack link. "
                "Use Connections to pause, resume, repair or disconnect it."
            )
            assert tasks.get(task.id) == task
            assert (await client.get(path)).status_code == 200
        else:
            assert response.status_code == (202 if operation == "run" else 200), response.text
            if change == {"session_mode": "new"}:
                changed = tasks.get(task.id)
                assert changed.session_id is None
                assert changed.state == "active"
        expected_reads = 1 if guarded else 2 if mode == "missing-binding" else 0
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
@pytest.mark.parametrize(
    ("provider", "reason"),
    [
        ("github", "Use Connections to repair this GitHub watcher."),
        ("jira", "This server can't run this Jira watcher."),
    ],
)
async def test_a_rule_watchers_fire_is_judged_against_its_rule(
    make: Any, provider: Literal["github", "jira"], reason: str
) -> None:
    """A rule watcher's fire is judged against its stored rule. A provider this server can't run
    is refused; a live provider's watcher passes that check, and this one needs Repair."""
    app, _client, project, _binding, task = await _manager(make)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    owner = factory.project(project).user_id
    definition = PROVIDERS[provider]
    rule = ConnectionRule(
        id=uuid.uuid4().hex,
        project_id=project,
        provider=provider,
        provider_instance="example",
        # Each a source its provider's first line names.
        source_scope={
            SOURCE_ID_FIELDS[provider]: 10001,
            definition.source_name: "example/widgets" if provider == "github" else "EXAMPLE",
        },
        scope_key="example",
        account_ref=ConnectionAccountRef("example", owner),
        events=list(definition.poll_instructions),
        filters={},
        desired_state="active",
        revision=1,
        manager_task_id=task.id,
        created_by=owner,
        created_at=1,
        request_key=uuid.uuid4().hex,
    )
    assert ConnectionRuleStore(factory.beta).put(rule)
    header = {"source": provider, "factoryTarget": {"projectId": project, "ruleId": rule.id}}
    prompt = f"<!-- omnigent-trigger v1 {json.dumps(header, separators=(',', ':'))} -->\nWatch"
    with capture_debug_rows("server") as rows:
        delivered, run = await _fire(app, tasks.update(task.id, prompt=prompt))
    assert delivered == [] and (run.status, run.error) == ("skipped", reason)
    assert tasks.get(task.id).state == "paused"
    # The skip names its Factory and watcher by ids and enums only.
    expected = {
        "project_id": project,
        "connection_kind": "connection_rule",
        "connection_id": rule.id,
        "provider": provider,
        "task_id": task.id,
        "error_code": "factory_slack_binding_unavailable",
    }
    skips = [row for row in rows if row.get("event_name") == "factory_watcher_fire_skipped"]
    assert [{key: row["attributes"].get(key) for key in expected} for row in skips] == [expected]


def _saved_rule(
    factory: Any, project: str, owner: str, provider: str, source: str
) -> WatcherTarget:
    """Store a rule on *source*, as a save would, and return its watcher's target."""
    rule = ConnectionRule(
        id=uuid.uuid4().hex,
        project_id=project,
        provider=provider,
        provider_instance="example",
        source_scope={SOURCE_ID_FIELDS[provider]: 10001, PROVIDERS[provider].source_name: source},
        scope_key="example",
        account_ref=ConnectionAccountRef("example", owner),
        events=list(PROVIDERS[provider].poll_instructions),
        filters={},
        desired_state="active",
        revision=1,
        created_by=owner,
        created_at=1,
        request_key=uuid.uuid4().hex,
    )
    assert ConnectionRuleStore(factory.beta).put(rule)
    return WatcherTarget(project, rule.id, "connection_rule", provider)


@pytest.mark.asyncio
async def test_a_rules_start_repairs_and_resume_read_its_live_check(make: Any) -> None:
    """Start and both Repairs read the live check the fire reads before writing anything: a
    Jira rule's are refused and Resume leaves its watcher paused, while a GitHub rule's
    sandbox Repair replaces its watcher from the rule and reads or saves no Slack record."""
    from omnigent.factory.beta.slack_manager import (
        ensure_manager,
        repair_sandbox_manager,
        set_desired_state,
        watcher_configuration,
    )

    app, _client, project, _binding, task = await _manager(make)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    record = factory.project(project)
    owner, agent = record.user_id, task.agent_id

    sandbox = ManagerPlacement(execution_target="managed_sandbox")
    interrupted: list[str] = []
    github = _saved_rule(factory, project, owner, "github", "example/widgets")
    first = ensure_manager(
        factory, record, github, agent, placement=sandbox, team=None, actor=owner
    )
    # Its run ended with a reply in the rule's format, which has no Slack threads.
    session = factory.conversation_store.create_conversation()
    tasks.update(first["manager_task_id"], session_id=session.id)
    line = first_line_text(
        PROVIDERS["github"],
        "example/widgets",
        "1",
        "issue_opened",
        "https://github.com/example/widgets/issues/1",
    )
    text = f"Forwarded {line}\n\nCHECKED_THROUGH: 2026-01-01T00:00:00Z\nAccepted: {line}"
    _reply(app, session.id, text)
    repaired = await asyncio.to_thread(
        repair_sandbox_manager,
        factory,
        record,
        github,
        agent,
        placement=sandbox,
        team=None,
        actor=owner,
        interrupt=interrupted.append,
    )
    built = watcher_configuration(github, repaired)
    assert built is not None and repaired["manager_task_id"] != first["manager_task_id"]
    assert tasks.get(repaired["manager_task_id"]).prompt == built[1]["prompt"]
    assert not {"slack_recovery", "slack_checked_through", "manager_residual"} & repaired.keys()

    jira = _saved_rule(factory, project, owner, "jira", "EXAMPLE")
    key = (project, "connection_rule", jira.connection_id)

    def saved() -> tuple[object, object]:
        # Claiming the rule for a refused step still moves the document's updated_at.
        return replace(factory.beta.get_doc(*key), updated_at=0), tasks.list()

    def refused(step: Callable[[], object]) -> None:
        before = saved()
        with pytest.raises(OmnigentError) as refusal:
            step()
        assert refusal.value.message == "This server can't run this Jira watcher."
        assert saved() == before

    def start() -> None:
        ensure_manager(
            factory, record, jira, agent, placement=ManagerPlacement(), team=None, actor=owner
        )

    refused(start)
    header = {
        "source": "jira",
        "factoryTarget": {"projectId": project, "ruleId": jira.connection_id},
    }
    task = tasks.update(
        task.id, prompt=f"<!-- omnigent-trigger v1 {json.dumps(header)} -->\nWatch"
    )
    assert factory.beta.update_claim_metadata(*key, {"manager_task_id": task.id}, claim_kind=None)
    # Its current watcher is active, and a refused Repair neither pauses nor interrupts it.
    refused(
        lambda: repair_sandbox_manager(
            factory,
            record,
            jira,
            agent,
            placement=sandbox,
            team=None,
            actor=owner,
            interrupt=interrupted.append,
        )
    )
    task = tasks.update(task.id, state="paused")
    assert factory.beta.update_claim_metadata(*key, {"desired_state": "paused"}, claim_kind=None)
    refused(start)
    resumed = set_desired_state(factory, jira, "active", team=None, actor=owner)
    assert resumed["desired_state"] == "active" and tasks.get(task.id).state == "paused"
    assert interrupted == []


@pytest.mark.asyncio
async def test_a_rules_sandbox_repair_retires_only_a_watcher_its_operation_holds(
    make: Any,
) -> None:
    """A deleted watcher's sandbox Repair saves no Slack record, and a Repair whose marker
    another operation took over leaves the watcher in place."""
    from omnigent.factory.beta.slack_manager import ensure_manager, repair_sandbox_manager

    app, _client, project, _binding, task = await _manager(make)
    factory, tasks = app.state.factory, app.state.scheduled_task_store
    record = factory.project(project)
    github = _saved_rule(factory, project, record.user_id, "github", "example/widgets")
    sandbox = ManagerPlacement(execution_target="managed_sandbox")

    def repair(placement: ManagerPlacement) -> dict[str, Any]:
        return repair_sandbox_manager(
            factory,
            record,
            github,
            task.agent_id,
            placement=placement,
            team=None,
            actor=record.user_id,
            interrupt=lambda _: None,
        )

    first = ensure_manager(
        factory, record, github, task.agent_id, placement=sandbox, team=None, actor=record.user_id
    )
    tasks.delete(first["manager_task_id"])
    rebuilt = await asyncio.to_thread(repair, sandbox)
    assert rebuilt["manager_task_id"] != first["manager_task_id"]
    assert not {"slack_recovery", "slack_checked_through", "manager_residual"} & rebuilt.keys()

    def take_over(_task: object) -> None:
        marker = {"token": uuid.uuid4().hex, "started_at": int(factory.beta.now())}
        changed = {"manager_operation": marker}
        assert factory.beta.update_claim_metadata(
            project, "connection_rule", github.connection_id, changed, claim_kind=None
        )

    with pytest.raises(OmnigentError) as stale:
        repair(replace(sandbox, guard=take_over))
    assert stale.value.message.endswith(" changed; retry Repair")
    survivor = tasks.get(rebuilt["manager_task_id"])
    assert survivor is not None and survivor.state != "deleted"


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", ["slack_link", "github_rule"])
async def test_repair_refuses_a_watcher_another_owner_holds(make: Any, connection: str) -> None:
    """Repair refuses a saved watcher another owner holds and leaves its connection as it was."""
    app, client, project, binding, task = await _manager(make)
    factory = app.state.factory
    with app.state.factory_owner_scope(BOB):
        foreign = app.state.scheduled_task_store.create(
            uuid.uuid4().hex,
            "Slack watcher",
            task.prompt,
            task.rrule,
            BOB,
            task.agent_id,
            "UTC",
            session_mode="continue",
            host_id=task.host_id,
        )
    if connection == "slack_link":
        key = (project, slack_link.BINDING_KIND, binding["id"])
        assert factory.beta.update_claim_metadata(
            *key, {"manager_task_id": foreign.id}, claim_kind=slack_link.CLAIM_KIND
        )
        path = f"{_links(project)}/{binding['id']}/repair"
    else:
        owner = factory.project(project).user_id
        rule = ConnectionRule(
            id=uuid.uuid4().hex,
            project_id=project,
            provider="github",
            provider_instance="github.com",
            source_scope={"repository_id": 1296269, "repository": "example/widgets"},
            scope_key="github:1296269",
            account_ref=ConnectionAccountRef("octo", owner),
            events=["issue_opened"],
            filters={},
            desired_state="active",
            revision=1,
            manager_task_id=foreign.id,
            created_by=owner,
            created_at=1,
            request_key=uuid.uuid4().hex,
        )
        assert ConnectionRuleStore(factory.beta).put(rule)
        key = (project, "connection_rule", rule.id)
        path = f"/v1/projects/{project}/connections/rules/{rule.id}/repair"
    before = factory.beta.get_doc(*key)
    refused = await client.post(path)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["message"] == "The watcher changed; retry"
    assert factory.beta.get_doc(*key) == before


@pytest.mark.asyncio
async def test_settings_owns_the_watcher_lifecycle(make: Any, db_uri: str) -> None:
    """Settings owns state and canonical rebuilding, while Automations exposes only reads."""
    from omnigent.factory.beta.slack_manager import manager_configuration

    app, client, project, binding, original = await _manager(make)
    path = f"{_links(project)}/{binding['id']}"
    assert binding["desired_state"] == "active"

    async def refused(action: str, task_id: str) -> None:
        # A team that can't be read refuses before the link or its scheduled watcher changes.
        def saved() -> tuple[Any, Any]:
            doc = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
            return doc.payload, app.state.scheduled_task_store.get(task_id)

        before = saved()
        team_hook(app.state.factory, None, error=RuntimeError(TEAM_HOOK_ERROR))
        record_project_team(db_uri, project, "team-a")
        try:
            assert (await client.post(f"{path}/{action}")).status_code == 503
        finally:
            app.state.factory.factory_team = None
            record_project_team(db_uri, project, None)
        assert saved() == before

    await refused("pause", original.id)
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
    assert repaired.json()["id"] == binding["id"]
    task = app.state.scheduled_task_store.get(repaired.json()["manager_task_id"])
    assert task.id != original.id and task.state == "paused"
    assert task.prompt == manager_configuration(project, binding["id"], CHANNEL)["prompt"]
    assert task.rrule == manager_configuration(project, binding["id"], CHANNEL)["rrule"]
    assert app.state.scheduled_task_store.get(original.id) is None
    await refused("resume", task.id)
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
@pytest.mark.parametrize("scheduler_running", [True, False])
async def test_provisioning_failure_and_interrupted_repair_recover(
    make: Any, db_uri: str, scheduler_running: bool
) -> None:
    """A committed link and a displaced watcher's retirement survive failures before a
    replacement is created; the displaced watcher stays managed until it is retired.
    With a running scheduler its long history goes to the scheduler's purge, not Repair."""
    from unittest.mock import Mock

    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler

    app, client, project, _ = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    tasks, factory = app.state.scheduled_task_store, app.state.factory
    if scheduler_running:
        app.state.scheduled_task_scheduler = Mock(spec=PersistentTaskScheduler)
    with _sql_failure(tasks._engine, "INSERT INTO scheduled_tasks"):
        linked = await _link(client, project)
    assert linked.status_code == 200 and linked.json()["manager_state"] == "needs_repair"
    binding = linked.json()
    # Before its watcher exists, a start or Repair in flight shows starting until it expires.
    kind, claim = slack_link.BINDING_KIND, slack_link.CLAIM_KIND
    expired = "A previous repair did not finish; click Repair. Polling is held."
    for started_at, state, action, reason in (
        (time.time(), "starting", None, "Repair is in progress; polling is held."),
        (0, "needs_repair", "repair_watcher", expired),
        (None, "needs_repair", "repair_watcher", None),
    ):
        marker = None if started_at is None else {"token": "other", "started_at": started_at}
        assert factory.beta.update_claim_metadata(
            project, kind, binding["id"], {"manager_operation": marker}, claim_kind=claim
        )
        with recorded_statements(engines=[factory.beta._engine]) as statements:
            listed = (await client.get(_links(project))).json()["data"][0]
        assert listed["manager_state"] == state
        assert listed["health"] == {"state": state, "action": action, "reason": reason}
        # Health judges the listed link without reading it again.
        assert sum("beta_factory_docs" in sql for sql in statements) == 1, statements
    path = f"{_links(project)}/{binding['id']}"
    repaired = await client.post(path + "/repair")
    assert repaired.status_code == 200, repaired.text
    displaced = tasks.get(repaired.json()["manager_task_id"])
    runs = 500
    for index in range(runs):
        tasks.create_run(uuid.uuid4().hex, displaced.id, "succeeded", index)
    page = tasks._deleted_task_purge_batch_size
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
    if scheduler_running:
        # Repair deletes the displaced watcher with one purge page; the scheduler finishes it.
        assert tasks.get(displaced.id).state == "deleted"
        assert len(tasks.list_runs(displaced.id, limit=runs)[0]) == runs - page
        cursor = None
        for _ in range(runs // page + 2):
            cursor = tasks.purge_deleted_tasks(after=cursor)
            if tasks.get(displaced.id) is None:
                break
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

    app, local, project, _ = await make("factory", opted_in=True, people=True)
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

        await local.delete(f"{_links(project)}/{linked.json()['id']}")
        old = await _link(legacy, project, "C0LEGACY")
        assert _claim(app, "C0LEGACY") is not None
        await local.delete(f"{_links(project)}/{old.json()['id']}")
        app.state.host_store.set_offline(host_id)
        offline = await _link(routed, project, "C0OFFLINE")
    for saved, reason in (
        (old, "The Lead's host is connected to another replica"),
        (offline, "The Lead's host is offline; reconnect it and try again"),
    ):
        assert saved.status_code == 200, saved.text
        assert (saved.json()["manager_state"], saved.json()["manager_reason"]) == (
            "needs_repair",
            reason,
        )
    assert _claim(app, "C0OFFLINE") is not None
    assert replicas == ["A", "B", "A", "A", "A"]
    assert not tasks.list(owner_user_id=ALICE)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", ["slack_link", "github_rule"])
async def test_a_delete_whose_hold_expires_while_it_retires_keeps_the_connection(
    make: Any, monkeypatch: pytest.MonkeyPatch, connection: str
) -> None:
    """Another operation may take over an expired hold, so its delete is refused."""
    from omnigent.factory.beta import slack_manager

    app, client, project, binding, task = await _manager(make)
    factory = app.state.factory
    if connection == "slack_link":
        key = (project, slack_link.BINDING_KIND, binding["id"])
        path, label = f"{_links(project)}/{binding['id']}", "Slack link"
    else:
        record = factory.project(project)
        github = _saved_rule(factory, project, record.user_id, "github", "example/widgets")
        placement = ManagerPlacement(host_id=task.host_id)
        start = slack_manager.ensure_manager
        await asyncio.to_thread(
            start,
            factory,
            record,
            github,
            task.agent_id,
            placement=placement,
            team=None,
            actor=record.user_id,
        )
        key = (project, "connection_rule", github.connection_id)
        path = f"/v1/projects/{project}/connections/rules/{github.connection_id}"
        label = "GitHub connection"
    retire = slack_manager.retire_watcher

    def outlive_the_hold(*args: Any, **kwargs: Any) -> Any:
        retired = retire(*args, **kwargs)
        later = factory.beta.now() + MANAGER_OPERATION_TIMEOUT_SECONDS
        monkeypatch.setattr(factory.beta, "now", lambda: later)
        return retired

    monkeypatch.setattr(slack_manager, "retire_watcher", outlive_the_hold)
    refused = await client.delete(path)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["message"] == f"The {label} changed; retry"
    assert factory.beta.get_doc(*key) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler_running", [True, False])
async def test_unlink_leaves_a_long_run_history_to_a_running_scheduler(
    make: Any, db_uri: str, scheduler_running: bool
) -> None:
    """With the persistent scheduler running, its purge clears a watcher's history, not Unlink."""
    from unittest.mock import Mock

    from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler
    from tests._helpers.statements import is_write_statement, recorded_statements

    app, client, project, binding, task = await _manager(make)
    if scheduler_running:
        app.state.scheduled_task_scheduler = Mock(spec=PersistentTaskScheduler)
    tasks = app.state.scheduled_task_store
    runs = 500
    for index in range(runs):
        tasks.create_run(uuid.uuid4().hex, task.id, "succeeded", index)
    page = tasks._deleted_task_purge_batch_size
    with recorded_statements(db_uri) as statements:
        unlinked = await client.delete(f"{_links(project)}/{binding['id']}")
    assert unlinked.status_code == 200, unlinked.text
    assert _claim(app) is None
    run_deletes = [
        sql
        for sql in statements
        if is_write_statement(sql)
        and sql.lstrip().upper().startswith("DELETE FROM SCHEDULED_TASK_RUNS")
    ]
    if not scheduler_running:
        # Nothing would purge it later, so Unlink drains the history itself, as before.
        assert len(run_deletes) == runs // page
        assert tasks.get(task.id) is None
        return
    # One purge page, one batched delete; on main the request purged every page.
    assert len(run_deletes) == 1
    assert tasks.get(task.id).state == "deleted"
    assert len(tasks.list_runs(task.id, limit=runs)[0]) == runs - page

    # The scheduler's existing deleted-task purge finishes the history, a page per pass.
    cursor = None
    for _ in range(runs // page + 2):
        cursor = tasks.purge_deleted_tasks(after=cursor)
        if tasks.get(task.id) is None:
            break
    assert tasks.get(task.id) is None
    assert tasks.list_runs(task.id, limit=runs)[0] == []


@pytest.mark.asyncio
async def test_unlink_deferring_history_keeps_its_grant_cleanup_outcome(make: Any) -> None:
    """Leaving history to the scheduler doesn't turn a grant cleanup failure into a 409."""
    from unittest.mock import Mock

    from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler

    app, client, project, binding, _task = await _manager(make)
    app.state.scheduled_task_scheduler = Mock(spec=PersistentTaskScheduler)
    permissions = app.state.factory.slack_manager_permissions
    # Grant cleanup's batch reads and deletes fail in the real store's transaction.
    with _sql_failure(permissions._engine, "scheduled_task_shares"):
        unlinked = await client.delete(f"{_links(project)}/{binding['id']}")
    assert unlinked.status_code == 200, unlinked.text
    assert _claim(app) is None
    audit = (await client.get(f"/v1/projects/{project}/slack/audit")).json()["data"]
    assert "manager_removed_grant_cleanup_failed" in [event["action"] for event in audit]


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


@pytest.mark.asyncio
async def test_a_failing_team_hook_fails_link_reads_rather_than_read_as_personal(
    make: Any, db_uri: str
) -> None:
    """None from the team hook means personal, so a read that needs the team fails with it."""
    app, client, project, _ = await make("factory", opted_in=True, people=True)
    assert (await _link(client, project)).is_success

    team_hook(app.state.factory, None, error=RuntimeError(TEAM_HOOK_ERROR))
    record_project_team(db_uri, project, "team-a")
    assert (await client.get(_links(project))).status_code == 503
    # The summary counts links by state, and no rule provider posts as the bot, so neither
    # reads the team.
    for url in ("factory/connections", "connections/rules"):
        read = await client.get(f"/v1/projects/{project}/{url}")
        assert read.is_success, read.text


async def test_a_failing_team_hook_fails_link_writes_before_they_write(
    make: Any, db_uri: str
) -> None:
    """A new link or a pause whose team can't be read fails before it writes anything."""
    app, client, project, binding, _ = await _manager(make)
    fresh = await _project(client, db_uri)
    for team_project in (project, fresh):
        record_project_team(db_uri, team_project, "team-a")

    team_hook(app.state.factory, None, error=RuntimeError(TEAM_HOOK_ERROR))
    with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
        assert (await _link(client, fresh, "C0SECOND")).status_code == 503
        assert (await client.post(f"{_links(project)}/{binding['id']}/pause")).status_code == 503
    assert not [sql for sql in statements if is_write_statement(sql)]


# ── A connected-host Repair carries the replaced manager's checkpoint ─────────


# Guards the checkpoint a connected Repair carries: once, into the first run only, kept by a
# second Repair; a reviewer would miss it because the stored cursor and the per-run note differ.
@pytest.mark.asyncio
async def test_a_connected_repair_carries_the_checkpoint_into_the_first_prompt(
    make: Any,
) -> None:
    app, client, project, binding, original = await _manager(make)
    checked = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _reply(app, original.session_id, f"Done.\n\nCHECKED_THROUGH: {checked}")

    def stored() -> Any:
        doc = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
        return doc.payload["slack_checked_through"]

    result = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert result.status_code == 200, result.text
    assert result.json()["manager_residual"].startswith("Deliveries the replaced manager")
    replacement = app.state.scheduled_task_store.get(result.json()["manager_task_id"])
    prompts: list[str] = []
    await _fire(app, replacement, prompts=prompts)
    await _fire(app, replacement, prompts=prompts)
    # Every Slack manager's first run after a Repair reads these exact words.
    assert (
        "<omnigent-slack-checkpoint>\n"
        f"The manager this one replaces checked Slack through CHECKED_THROUGH: {checked}. "
        "Do not forward messages at or before it, unless your own record is later.\n"
        "</omnigent-slack-checkpoint>"
    ) in prompts[0]
    assert checked not in prompts[1]
    # A second Repair, before the replacement wrote a reply of its own, keeps the cursor.
    again = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert again.status_code == 200, again.text
    assert stored() == checked


# Queries one bound connected poll runs, excluding connection PRAGMAs.
BOUND_CONNECTED_POLL_STATEMENTS = 45


# Guards the connected-host poll's cost; a reviewer would miss an added per-poll read because
# the gate change looks behaviour-neutral.
@pytest.mark.asyncio
async def test_a_bound_connected_watcher_poll_runs_the_same_statements_and_text(
    make: Any,
) -> None:
    app, _client, _project, _binding, task = await _manager(make)
    prompts: list[str] = []
    await _fire(app, task, prompts=prompts)
    # Real polls are minutes apart, so each one writes its last_run_at stamp.
    app.state.scheduled_task_store.update(task.id, last_run_at=1)
    with recorded_statements(engines=[sa.Engine]) as statements:
        delivered, _run = await _fire(app, task, prompts=prompts)
    assert len(delivered) == 1
    # A fresh pooled connection's PRAGMAs depend on pool timing, not on the poll's work.
    queries = [sql for sql in statements if not sql.startswith("PRAGMA")]
    assert len(queries) == BOUND_CONNECTED_POLL_STATEMENTS, "\n".join(queries)
    # Every run adds the same notes to the saved prompt, word for word.
    added = {prompt.removeprefix(task.prompt.rstrip()) for prompt in prompts}
    assert [hashlib.sha256(text.encode()).hexdigest() for text in added] == [
        "a030ae68bada47a3648899318ada1b262beb9f8403040203c0f984cde3f20168"
    ]


# Queries one link's view runs with its watcher, by the watcher's team, excluding PRAGMAs.
LINK_VIEW_STATEMENTS = {None: 16, "team-a": 13}


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_team", [None, "team-a"], ids=["personal", "team"])
async def test_a_link_view_runs_the_same_statements(make: Any, owner_team: str | None) -> None:
    from omnigent.db.db_models import SqlScheduledTask

    app, client, project, _binding, task = await _manager(make)
    with app.state.scheduled_task_store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlScheduledTask)
            .where(SqlScheduledTask.id == task.id)
            .values(owner_team=owner_team)
        )
    with recorded_statements(engines=[sa.Engine]) as statements:
        response = await client.get(_links(project))
    assert response.status_code == 200, response.text
    queries = [sql for sql in statements if not sql.startswith("PRAGMA")]
    # A team's session is never usable, so it skips watcher_session_usable's 3 reads.
    assert len(queries) == LINK_VIEW_STATEMENTS[owner_team], "\n".join(queries)


@pytest.mark.asyncio
async def test_a_repairs_held_sync_leaves_an_unusable_replacement_paused(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under its own marker, Repair resumes the replacement only if it could fire."""
    app, client, project, binding, _ = await _manager(make)
    unusable = ("session_unusable", "The session can't continue.")
    monkeypatch.setattr(
        app.state.factory, "slack_manager_session_problem", lambda task, source: unusable
    )
    repaired = await client.post(f"{_links(project)}/{binding['id']}/repair")
    assert repaired.status_code == 200, repaired.text
    replacement = app.state.scheduled_task_store.get(repaired.json()["manager_task_id"])
    assert replacement.session_id is not None and replacement.state == "paused"
