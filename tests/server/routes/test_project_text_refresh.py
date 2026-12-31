# Guards project-text edits: live sessions on capable runners get new text; others are untouched.
"""A Factory mandate or persona edit reaches the live sessions it changes; the flag gates it."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from starlette.applications import Starlette

from omnigent.db.utils import generate_agent_id
from omnigent.factory.beta.memory import ProjectMemory
from omnigent.factory.connection_deliveries import CONNECTION_DELIVERY_AUTHORITY
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, api_identity_id
from omnigent.factory.instructions import FactoryInstructionsProvider
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runner import session_instructions as runner_instructions
from omnigent.runner.session_instructions_refresh import refresh_only
from omnigent.runtime import get_artifact_store
from omnigent.runtime.project_instructions_notice import CAP_PROJECT_INSTRUCTION_REFRESH
from omnigent.server.bundles import bundle_location
from omnigent.server.project_text_refresh import (
    MAX_SESSIONS_PER_EDIT,
    refresh_after_project_text_edit,
)
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.session_instructions import register_session_instructions_provider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.helpers import (
    build_agent_bundle,
    record_calling_threads,
    register_test_runner,
)
from tests.server.routes.test_factory_routes import AS_ALICE, _project
from tests.server.test_factory_access import _app
from tests.server.test_project_access_provider import ALICE

RUNNER_ID = "runner-project-text"
AGENT_ID = generate_agent_id()
OTHER_ROLE_ID = "role-other"
_BACKGROUND_TASK_PREFIXES = ("project-text-refresh:", "relaunch-stale-runner:")
MakeApp = Callable[[str], Awaitable[tuple[httpx.AsyncClient, Any]]]
# Measured on one page of matches: the edit and its refresh reads, then the statements one
# refresh-only request costs. Flat in the number of runners; a project with no candidates
# costs the edit alone (18 statements).
FIXED_STATEMENTS = 28
_UNLABELLED_PAST_CAP = 60
PUSH_STATEMENTS = 9


@pytest_asyncio.fixture
async def make_app(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[MakeApp]:
    """Build an app with the given ``features`` flag; each app is closed at teardown."""
    opened: list[tuple[Any, httpx.AsyncClient]] = []

    async def make(features: str) -> tuple[httpx.AsyncClient, Any]:
        app, _provider = _app(db_uri, tmp_path, features)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        opened.append((app, client))
        return client, app

    yield make
    for app, client in opened:
        await client.aclose()
        app.state.factory.close()


@pytest_asyncio.fixture
async def factory_app(make_app: MakeApp) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    """A Factory-enabled app whose runtime provides the project text to session inits."""
    client, app = await make_app("factory")
    unregister = register_session_instructions_provider(
        FactoryInstructionsProvider(app.state.factory)
    )
    try:
        yield client, app
    finally:
        unregister()


def _runner(requests: list[httpx.Request]) -> httpx.AsyncClient:
    """A runner whose tunnel answers every request with success and records it."""

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "ok"})

    return httpx.AsyncClient(transport=httpx.MockTransport(record), base_url="http://runner")


def _stepped_runner(
    requests: list[httpx.Request], gates: list[asyncio.Event]
) -> httpx.AsyncClient:
    """A runner that holds request ``i`` until ``gates[i]`` is set; later requests pass."""

    async def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        index = len(requests) - 1
        if index < len(gates):
            await gates[index].wait()
        return httpx.Response(200, json={"status": "ok"})

    return httpx.AsyncClient(transport=httpx.MockTransport(record), base_url="http://runner")


def _attach_runner(
    app: Any,
    requests: list[httpx.Request],
    *,
    capabilities: list[str],
    runner: httpx.AsyncClient | None = None,
) -> None:
    register_test_runner(app, RUNNER_ID, capabilities=capabilities)
    app.state.runner_router._clients[RUNNER_ID] = runner or _runner(requests)


def _live_session(
    db_uri: str,
    project_id: str,
    *,
    identity_id: str | None = None,
    harness: str | None = "claude-native",
    session_id: str | None = None,
) -> str:
    """A bound native session of *harness* filed in *project_id*, for *identity_id* if given.

    With no *harness*, the session has no wrapper label, so its agent decides its harness.
    """
    agents = SqlAlchemyAgentStore(db_uri)
    if agents.get(AGENT_ID) is None:
        bundle = build_agent_bundle("project-text")
        location = bundle_location(AGENT_ID, bundle)
        get_artifact_store().put(location, bundle)
        agents.create(agent_id=AGENT_ID, name="project-text-agent", bundle_location=location)
    labels = (
        {"omnigent.wrapper": native_coding_agent_for_harness(harness).wrapper_label}
        if harness is not None
        else {}
    )
    if identity_id is not None:
        labels[PROJECT_IDENTITY_LABEL_KEY] = identity_id
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Live session",
        agent_id=AGENT_ID,
        runner_id=RUNNER_ID,
        project_id=project_id,
        labels=labels,
        conversation_id=session_id,
    )
    return session.id


def _pushed(requests: list[httpx.Request]) -> list[tuple[str, str]]:
    """(session id, text) for each refresh-only request the runner received, in order."""
    pushed = []
    for request in requests:
        if request.method == "POST" and request.url.path.endswith("/instructions"):
            body = json.loads(request.content)
            pushed.append((request.url.path.split("/")[3], body["session_instructions"]))
    return pushed


def _init_bodies(requests: list[httpx.Request]) -> list[dict[str, Any]]:
    return [
        json.loads(request.content)
        for request in requests
        if request.method == "POST" and request.url.path == "/v1/sessions"
    ]


async def _initialize(app: Any, db_uri: str, session_id: str) -> None:
    """Initialize *session_id* on the fake runner through the real initializer."""
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conversation is not None
    runner = app.state.runner_router._clients[RUNNER_ID]
    response = await app.state.runner_session_initializer.initialize(
        conversation, runner, timeout=10
    )
    assert response.status_code == 200, response.text


async def _settle() -> None:
    """Wait until the background refresh work started so far has finished."""

    def running() -> bool:
        return any(
            task.get_name().startswith(_BACKGROUND_TASK_PREFIXES) and not task.done()
            for task in asyncio.all_tasks()
        )

    await poll_until_async(lambda: not running(), timeout_s=budget(10.0), interval_s=0.01)


@contextmanager
def _status(session_id: str, status: str) -> Iterator[None]:
    """Show *session_id* with *status* on this process's status cache, then forget it."""
    _session_status_cache[session_id] = status
    try:
        yield
    finally:
        _session_status_cache.pop(session_id, None)


async def _edit_mandate_nowait(client: httpx.AsyncClient, project_id: str, mandate: str) -> None:
    response = await client.patch(
        f"/v1/projects/{project_id}/factory/settings", json={"mandate": mandate}, headers=AS_ALICE
    )
    assert response.status_code == 200, response.text


async def _edit_mandate(client: httpx.AsyncClient, project_id: str, mandate: str) -> None:
    await _edit_mandate_nowait(client, project_id, mandate)
    await _settle()


@pytest.mark.asyncio
async def test_a_mandate_edit_pushes_the_latest_text_once_to_each_live_session_of_the_project(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    # Role sessions also carry the shared memory index, read once for the whole pass, and
    # their checkpoint, which each session reads afresh.
    app.state.factory.start_beta_hooks()
    checkpoint = f"/identities/{api_identity_id(LEAD_IDENTITY_UUID)}/working-state"
    ProjectMemory(app.state.factory.beta, project_id).write(checkpoint, "Resume the review.")
    first = _live_session(db_uri, project_id, identity_id=LEAD_IDENTITY_UUID)
    second = _live_session(db_uri, project_id, identity_id=LEAD_IDENTITY_UUID)
    elsewhere = _live_session(db_uri, await _project(client, db_uri))
    for session_id in (first, second):
        await _initialize(app, db_uri, session_id)
    requests.clear()

    with recorded_statements(db_uri) as statements:
        await _edit_mandate(client, project_id, "Ship weekly.")
    docs = [sql for sql in statements if "FROM beta_factory_docs" in sql]
    # The first session takes its checkpoint from its index page; the second reads it by key.
    assert sum("ORDER BY beta_factory_docs.doc_key" in sql for sql in docs) == 1
    assert sum("ORDER BY" not in sql for sql in docs) == 1
    pushed = _pushed(requests)
    assert sorted(session_id for session_id, _ in pushed) == sorted([first, second])
    assert all(
        "Ship weekly." in text and "memory index" in text and "Resume the review." in text
        for _, text in pushed
    )

    await _edit_mandate(client, project_id, "Ship daily.")
    pushed = _pushed(requests)
    assert len(pushed) == 4
    latest = dict(pushed[2:])
    assert set(latest) == {first, second}
    assert all("Ship daily." in text and "Ship weekly." not in text for text in latest.values())
    assert elsewhere not in {session_id for session_id, _ in pushed}
    assert _init_bodies(requests) == []

    # Accepting a mandate proposal is the other way to edit it.
    proposals = f"/v1/projects/{project_id}/factory/mandate-proposals"
    proposal = await client.post(proposals, json={"text": "Ship hourly."}, headers=AS_ALICE)
    assert proposal.status_code == 200, proposal.text
    accepted = await client.post(f"{proposals}/{proposal.json()['id']}/accept", headers=AS_ALICE)
    assert accepted.status_code == 200, accepted.text
    await _settle()
    accepted_texts = dict(_pushed(requests)[4:])
    assert set(accepted_texts) == {first, second}
    assert all("Ship hourly." in text for text in accepted_texts.values())


@pytest.mark.asyncio
async def test_refresh_carries_update_text_without_resending_checkpoint(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refresh transport must preserve launch-only checkpoints across a mandate edit."""
    for state in ("_latest", "_latest_update", "_given", "_pending"):
        monkeypatch.setattr(runner_instructions, state, {})
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    app.state.factory.start_beta_hooks()
    memory = ProjectMemory(app.state.factory.beta, project_id)
    path = f"/identities/{api_identity_id(LEAD_IDENTITY_UUID)}/working-state"
    memory.write(path, "Earlier checkpoint.")
    session_id = _live_session(db_uri, project_id, identity_id=LEAD_IDENTITY_UUID)
    await _initialize(app, db_uri, session_id)
    initial = _init_bodies(requests)[0]["session_init"]
    runner_instructions.remember_session_instructions(
        session_id, initial["session_instructions"], initial["session_update_instructions"]
    )
    runner_instructions.remember_given_instructions(
        session_id, initial["session_update_instructions"]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=refresh_only(Starlette())), base_url="http://runner"
    ) as runner:
        await _edit_mandate(client, project_id, "Ship daily.")
        body = json.loads(requests[-1].content)
        assert "Earlier checkpoint." in body["session_instructions"]
        assert "Earlier checkpoint." not in body["session_update_instructions"]
        response = await runner.post(f"/v1/sessions/{session_id}/instructions", json=body)
        assert response.status_code == 200
        update = runner_instructions.session_instructions_update(session_id)
        assert update is not None and "Ship daily." in update
        assert "Earlier checkpoint." not in update
        runner_instructions.remember_given_instructions(
            session_id, body["session_update_instructions"]
        )
        memory.write(path, "Latest checkpoint.")
        project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert project is not None
        refresh_after_project_text_edit(app, project)
        await _settle()
        body = json.loads(requests[-1].content)
        assert "Latest checkpoint." in body["session_instructions"]
        response = await runner.post(f"/v1/sessions/{session_id}/instructions", json=body)
        assert response.status_code == 200
        assert "Latest checkpoint." in runner_instructions.latest_session_instructions(session_id)
        assert runner_instructions.session_instructions_update(session_id) is None


def _dashed_upper(identity_id: str) -> str:
    """Another spelling the identity routes accept for a stored id."""
    return str(uuid.UUID(identity_id)).upper()


@pytest.mark.asyncio
@pytest.mark.parametrize("route_id", ["lead_alias", "dashed_uppercase_uuid"])
async def test_a_persona_edit_pushes_only_the_sessions_of_that_role(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str, route_id: str
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    lead_session = _live_session(db_uri, project_id, identity_id=LEAD_IDENTITY_UUID)
    other_session = _live_session(db_uri, project_id, identity_id=OTHER_ROLE_ID)
    # Both sessions are ready, so only the persona filter keeps the other role out.
    for session_id in (lead_session, other_session):
        await _initialize(app, db_uri, session_id)
    requests.clear()

    # Each spelling the routes accept must reach the sessions, which carry the stored id.
    path_id = "orchestrator" if route_id == "lead_alias" else _dashed_upper(LEAD_IDENTITY_UUID)
    response = await client.patch(
        f"/v1/projects/{project_id}/identities/{path_id}",
        json={"instructions": "Own the release."},
        headers=AS_ALICE,
    )
    assert response.status_code == 200, response.text
    await _settle()
    pushed = _pushed(requests)
    assert [session_id for session_id, _ in pushed] == [lead_session]
    assert "Own the release." in pushed[0][1]

    # Only the router's text carries the connection authority, so a router choice pushes all.
    url = f"/v1/projects/{project_id}/factory/router"
    router = await client.put(url, json={"identity_id": None}, headers=AS_ALICE)
    assert router.status_code == 200, router.text
    await _settle()
    assert {session_id for session_id, _ in _pushed(requests)[1:]} == {lead_session, other_session}
    assert CONNECTION_DELIVERY_AUTHORITY in dict(_pushed(requests))[lead_session]

    # Choosing another router moves the authority off the Lead; deleting that role moves it back.
    identities = f"/v1/projects/{project_id}/identities"
    role = (await client.post(identities, json={"name": "Triage"}, headers=AS_ALICE)).json()["id"]
    assert (await client.put(url, json={"identity_id": role}, headers=AS_ALICE)).is_success
    await _settle()
    assert CONNECTION_DELIVERY_AUTHORITY not in dict(_pushed(requests))[lead_session]
    assert (await client.delete(f"{identities}/{role}", headers=AS_ALICE)).is_success
    await _settle()
    assert CONNECTION_DELIVERY_AUTHORITY in dict(_pushed(requests))[lead_session]


@pytest.mark.asyncio
@pytest.mark.parametrize(("features", "expect_work"), [("", False), ("factory", True)])
async def test_the_flag_gates_all_edit_time_work(
    make_app: MakeApp, db_uri: str, features: str, expect_work: bool
) -> None:
    """With the flag off the edit does no database or runner work; on, the same call does."""
    client, app = await make_app(features)
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    await _initialize(app, db_uri, _live_session(db_uri, project_id))
    requests.clear()
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None

    with recorded_statements(db_uri) as statements:
        refresh_after_project_text_edit(app, project)
        await _settle()

    assert bool(statements) is expect_work
    if not expect_work:
        assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capabilities", "harness"),
    [([], "claude-native"), ([CAP_PROJECT_INSTRUCTION_REFRESH], "opencode-native")],
    ids=["older_runner", "opencode_native"],
)
async def test_a_session_without_a_push_path_is_left_exactly_as_it_is(
    factory_app: tuple[httpx.AsyncClient, Any],
    db_uri: str,
    capabilities: list[str],
    harness: str,
) -> None:
    """It gets the current text at its next launch, with no reset, relaunch or other request."""
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=capabilities)
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id, harness=harness)
    await _initialize(app, db_uri, session_id)
    requests.clear()

    with _status(session_id, "idle"):
        await _edit_mandate(client, project_id, "Ship weekly.")
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["reads", "fails"])
async def test_an_edit_handles_at_most_the_cap_and_logs_the_rest(
    factory_app: tuple[httpx.AsyncClient, Any],
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    provider: str,
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    sessions = [
        _live_session(
            db_uri,
            project_id,
            session_id=f"{index:032x}",
            identity_id=LEAD_IDENTITY_UUID if provider == "fails" else None,
        )
        for index in range(MAX_SESSIONS_PER_EDIT + 5)
    ]
    for session_id in sessions:
        await _initialize(app, db_uri, session_id)
        requests.clear()
    # Sessions whose agent decides the harness, ordered after the cap: they cost no agent read.
    for index in range(_UNLABELLED_PAST_CAP):
        _live_session(db_uri, project_id, harness=None, session_id=f"f{index:031x}")
    if provider == "fails":
        # A provider that can't read the text still costs its work, so the cap holds.
        identity_reads = 0

        def unavailable(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            nonlocal identity_reads
            if "FROM project_identities" in statement:
                identity_reads += 1
                raise sa.exc.OperationalError(statement, None, RuntimeError("Storage unavailable"))

        app.state.factory.settings.update(
            project_id, actor_user_id=ALICE, changes={"mandate": "Ship weekly."}
        )
        project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert project is not None
        engine = app.state.factory.identities._engine
        sa.event.listen(engine, "before_cursor_execute", unavailable)
        try:
            with caplog.at_level(logging.INFO, logger="omnigent.server.project_text_refresh"):
                refresh_after_project_text_edit(app, project)
                await _settle()
        finally:
            sa.event.remove(engine, "before_cursor_execute", unavailable)
        assert 0 < identity_reads <= MAX_SESSIONS_PER_EDIT
        assert _pushed(requests) == []
        past_cap = f"{5 + _UNLABELLED_PAST_CAP} matching session(s)"
        assert any(past_cap in record.getMessage() for record in caplog.records)
        return

    with caplog.at_level(logging.INFO, logger="omnigent.server.project_text_refresh"):
        with recorded_statements(db_uri) as statements:
            await _edit_mandate(client, project_id, "Ship weekly.")

    pushed = _pushed(requests)
    assert len(pushed) == MAX_SESSIONS_PER_EDIT
    assert len({session_id for session_id, _ in pushed}) == MAX_SESSIONS_PER_EDIT
    assert len(statements) == FIXED_STATEMENTS + PUSH_STATEMENTS * MAX_SESSIONS_PER_EDIT
    past_cap = f"{5 + _UNLABELLED_PAST_CAP} matching session(s)"
    assert any(past_cap in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_edits_during_a_run_and_its_rerun_each_cost_at_most_one_more_pass(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    # Empty while the session initializes, so its init passes; filled once the edits start.
    gates: list[asyncio.Event] = []
    _attach_runner(
        app,
        requests,
        capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH],
        runner=_stepped_runner(requests, gates),
    )
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id)
    await _initialize(app, db_uri, session_id)
    requests.clear()
    gates.extend([asyncio.Event(), asyncio.Event()])
    first_run_gate, rerun_gate = gates

    await _edit_mandate_nowait(client, project_id, "First.")
    await poll_until_async(lambda: len(requests) == 1, timeout_s=10.0, interval_s=0.01)
    for mandate in ("Second.", "Third."):
        await _edit_mandate_nowait(client, project_id, mandate)
    first_run_gate.set()
    await poll_until_async(lambda: len(requests) == 2, timeout_s=10.0, interval_s=0.01)
    # This edit lands during the rerun, so it earns one more pass with its text.
    await _edit_mandate_nowait(client, project_id, "Fourth.")
    rerun_gate.set()
    await _settle()

    pushed = _pushed(requests)
    assert [session for session, _ in pushed] == [session_id] * 3
    assert "First." in pushed[0][1]
    assert "Third." in pushed[1][1]
    assert "Fourth." in pushed[2][1]


@pytest.mark.asyncio
async def test_an_uninitialized_session_on_a_capable_runner_is_not_pushed(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    """Its next init carries the current text."""
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id)

    with _status(session_id, "idle"):
        await _edit_mandate(client, project_id, "Ship weekly.")
    assert requests == [], session_id


@pytest.mark.asyncio
async def test_a_session_without_a_wrapper_label_has_its_agent_read_off_the_event_loop(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import _globals

    client, app = factory_app
    _attach_runner(app, [], capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    _live_session(db_uri, project_id, harness=None)
    reads = record_calling_threads(monkeypatch, _globals._agent_store, "get")

    await _edit_mandate(client, project_id, "Ship weekly.")
    assert reads and threading.get_ident() not in reads


@pytest.mark.asyncio
async def test_disabling_factory_during_a_pass_starts_no_further_session_work(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    gates: list[asyncio.Event] = []
    _attach_runner(
        app,
        requests,
        capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH],
        runner=_stepped_runner(requests, gates),
    )
    project_id = await _project(client, db_uri)
    for _ in range(3):
        await _initialize(app, db_uri, _live_session(db_uri, project_id))
    requests.clear()
    first_push = asyncio.Event()
    gates.append(first_push)

    await _edit_mandate_nowait(client, project_id, "Ship weekly.")
    await poll_until_async(lambda: len(requests) == 1, timeout_s=10.0, interval_s=0.01)
    # The owner turns Factory off while the first push is with the runner.
    monkeypatch.setattr(app.state, "factory_enabled_for", lambda _owner_id: False)
    first_push.set()
    await _settle()
    assert len(_pushed(requests)) == 1


@pytest.mark.asyncio
async def test_a_persona_edit_through_the_factory_tool_pushes_that_roles_sessions(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    from types import SimpleNamespace

    from omnigent.factory.tools import FactoryTools
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    # A Factory tool needs the project's Lead; reading it as the owner creates it.
    await asyncio.to_thread(app.state.factory.identities.get_lead, project_id, actor_user_id=ALICE)
    store = SqlAlchemyConversationStore(db_uri)
    # The calling session belongs to the project's owner, so its tools act for them.
    caller_id = _live_session(db_uri, project_id)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, caller_id, LEVEL_OWNER)
    caller_session = store.get_conversation(caller_id)
    assert caller_session is not None
    tools = FactoryTools(app.state.factory)
    created = await tools.call(
        caller_session, "identity_create", {"name": "Writer", "instructions": "Write notes."}, None
    )
    assert not created.get("isError"), created
    role_id = json.loads(created["result"]["output"])["id"]
    role_session = _live_session(db_uri, project_id, identity_id=role_id)
    await _initialize(app, db_uri, role_session)
    requests.clear()

    updated = await tools.call(
        caller_session,
        "identity_update",
        {"identity_id": role_id, "instructions": "Write the changelog."},
        None,
        request=SimpleNamespace(app=app, state=SimpleNamespace()),
    )
    assert not updated.get("isError"), updated
    await _settle()
    pushed = _pushed(requests)
    assert [session_id for session_id, _ in pushed] == [role_session]
    assert "Write the changelog." in pushed[0][1]
