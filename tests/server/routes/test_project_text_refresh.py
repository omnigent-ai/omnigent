# Guards project-text edits: live sessions get new text, or one reset on an old runner.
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

from omnigent.db.utils import generate_agent_id
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.instructions import FactoryInstructionsProvider
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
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
# costs the edit alone (21 statements).
FIXED_STATEMENTS = 31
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


def _flaky_runner(requests: list[httpx.Request]) -> httpx.AsyncClient:
    """A runner whose first reset fails and whose later requests succeed."""

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        resets = [item for item in requests if item.url.path.endswith("/reset-state")]
        if request.url.path.endswith("/reset-state") and len(resets) == 1:
            return httpx.Response(500, json={"error": "reset refused"})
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


def _resets(requests: list[httpx.Request]) -> list[str]:
    """The session ids the runner was asked to reset, in order."""
    return [
        request.url.path.split("/")[3]
        for request in requests
        if request.method == "POST" and request.url.path.endswith("/reset-state")
    ]


async def _settle() -> None:
    """Wait until the background refresh work started so far has finished."""

    def running() -> bool:
        return any(
            task.get_name().startswith(_BACKGROUND_TASK_PREFIXES) and not task.done()
            for task in asyncio.all_tasks()
        )

    await poll_until_async(lambda: not running(), timeout_s=10.0, interval_s=0.01)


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
    first = _live_session(db_uri, project_id)
    second = _live_session(db_uri, project_id)
    elsewhere = _live_session(db_uri, await _project(client, db_uri))
    for session_id in (first, second):
        await _initialize(app, db_uri, session_id)
    requests.clear()

    await _edit_mandate(client, project_id, "Ship weekly.")
    pushed = _pushed(requests)
    assert sorted(session_id for session_id, _ in pushed) == sorted([first, second])
    assert all("Ship weekly." in text for _, text in pushed)

    await _edit_mandate(client, project_id, "Ship daily.")
    pushed = _pushed(requests)
    assert len(pushed) == 4
    latest = dict(pushed[2:])
    assert set(latest) == {first, second}
    assert all("Ship daily." in text and "Ship weekly." not in text for text in latest.values())
    assert elsewhere not in {session_id for session_id, _ in pushed}
    assert _resets(requests) == []
    assert _init_bodies(requests) == []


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


@pytest.mark.asyncio
@pytest.mark.parametrize(("features", "expect_work"), [("", False), ("factory", True)])
async def test_the_flag_gates_all_edit_time_work(
    make_app: MakeApp, db_uri: str, features: str, expect_work: bool
) -> None:
    """With the flag off the edit does no database or runner work; on, the same call does."""
    client, app = await make_app(features)
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[])
    project_id = await _project(client, db_uri)
    _live_session(db_uri, project_id)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None

    with recorded_statements(db_uri) as statements:
        refresh_after_project_text_edit(app, project)
        await _settle()

    assert bool(statements) is expect_work
    assert bool(requests) is expect_work


@pytest.mark.asyncio
async def test_an_idle_session_on_an_old_runner_is_reset_once_and_a_repeat_edit_adds_no_reset(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[])
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id)

    with _status(session_id, "idle"):
        await _edit_mandate(client, project_id, "Ship weekly.")
        assert _resets(requests) == [session_id]
        await _edit_mandate(client, project_id, "Ship daily.")
        assert _resets(requests) == [session_id]
        # It relaunches, then its tunnel is replaced and keeps the terminal: an edit resets again.
        await _initialize(app, db_uri, session_id)
        register_test_runner(app, RUNNER_ID, capabilities=[])
        await _edit_mandate(client, project_id, "Ship hourly.")
        assert _resets(requests) == [session_id, session_id]
    # An old runner never gets the text pushed into the session.
    assert _pushed(requests) == []


@pytest.mark.asyncio
async def test_a_busy_session_on_an_old_runner_is_not_reset_until_an_edit_finds_it_idle(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[])
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id)

    with _status(session_id, "running"):
        await _edit_mandate(client, project_id, "Ship weekly.")
        await _edit_mandate(client, project_id, "Ship daily.")
        assert _resets(requests) == []
    # A background shell reported without a count leaves the turn idle and the tally empty.
    store = SqlAlchemyConversationStore(db_uri)
    store.set_background_work_running(session_id, True, runner_id=RUNNER_ID)
    with _status(session_id, "idle"):
        await _edit_mandate(client, project_id, "Ship weekly.")
        assert _resets(requests) == []
    store.set_background_work_running(session_id, False, runner_id=RUNNER_ID)

    with _status(session_id, "idle"):
        await _edit_mandate(client, project_id, "Ship hourly.")
        assert _resets(requests) == [session_id]


@pytest.mark.asyncio
async def test_an_opencode_session_is_relaunched_rather_than_pushed_even_on_a_new_runner(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id, harness="opencode-native")

    with _status(session_id, "idle"):
        await _edit_mandate(client, project_id, "Ship weekly.")
    assert _resets(requests) == [session_id]
    assert _pushed(requests) == []


@pytest.mark.asyncio
async def test_a_failed_reset_is_retried_by_the_next_edit_and_the_next_launch_has_the_text(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(
        app,
        requests,
        capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH],
        runner=_flaky_runner(requests),
    )
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id, harness="opencode-native")
    await _initialize(app, db_uri, session_id)
    requests.clear()

    with _status(session_id, "idle"):
        await _edit_mandate(client, project_id, "Ship weekly.")
        assert _resets(requests) == [session_id]
        await _edit_mandate(client, project_id, "Ship daily.")
    assert _resets(requests) == [session_id, session_id]
    # The reset that succeeded leaves the session to re-initialize with the current text.
    requests.clear()
    await _initialize(app, db_uri, session_id)
    [init_body] = _init_bodies(requests)
    text = init_body[SESSION_INIT_PAYLOAD_KEY]["session_instructions"]
    assert "Ship daily." in text and "Ship weekly." not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["reads", "fails"])
async def test_an_edit_handles_at_most_the_cap_and_logs_the_rest(
    factory_app: tuple[httpx.AsyncClient, Any],
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    client, app = factory_app
    requests: list[httpx.Request] = []
    _attach_runner(app, requests, capabilities=[CAP_PROJECT_INSTRUCTION_REFRESH])
    project_id = await _project(client, db_uri)
    sessions = [
        _live_session(db_uri, project_id, session_id=f"{index:032x}")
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
        reads: list[str] = []

        def fail(_provider: Any, conversation: Any) -> None:
            reads.append(conversation.id)
            raise RuntimeError("provider unavailable")

        monkeypatch.setattr(FactoryInstructionsProvider, "current_instructions", fail)
        await _edit_mandate(client, project_id, "Ship weekly.")
        assert _pushed(requests) == []
        assert len(reads) == MAX_SESSIONS_PER_EDIT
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
async def test_an_uninitialized_session_on_a_capable_runner_is_neither_pushed_nor_reset(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    """Its next init carries the current text, and a reset would kill its terminal."""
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
async def test_a_turn_admitted_during_a_reset_initializes_only_after_it(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str
) -> None:
    """The reset releases the session's process, so a new turn's process must start after it."""
    client, app = factory_app
    requests: list[httpx.Request] = []
    reset_gate = asyncio.Event()
    _attach_runner(app, requests, capabilities=[], runner=_stepped_runner(requests, [reset_gate]))
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id)

    with _status(session_id, "idle"):
        await _edit_mandate_nowait(client, project_id, "Ship weekly.")
        await poll_until_async(lambda: len(requests) == 1, timeout_s=10.0, interval_s=0.01)
        turn = asyncio.create_task(_initialize(app, db_uri, session_id))
        await asyncio.wait({turn}, timeout=0.5)
        assert _resets(requests) == [session_id]
        assert _init_bodies(requests) == []
        reset_gate.set()
        await turn
        await _settle()
    assert len(_init_bodies(requests)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("init", ["sent", "preparing"])
async def test_an_edit_during_a_sessions_initialization_lets_it_finish_without_a_reset(
    factory_app: tuple[httpx.AsyncClient, Any], db_uri: str, init: str
) -> None:
    """A reset would cancel or race that init, which a reconnect may need to restore children."""
    import sqlalchemy as sa

    from omnigent.db.utils import get_or_create_engine

    client, app = factory_app
    requests: list[httpx.Request] = []
    init_sent = asyncio.Event()
    gates = [init_sent] if init == "sent" else []
    _attach_runner(app, requests, capabilities=[], runner=_stepped_runner(requests, gates))
    project_id = await _project(client, db_uri)
    session_id = _live_session(db_uri, project_id)
    # The init reads the session's agent before it sends anything; hold that read.
    agent_read, release_read = threading.Event(), threading.Event()

    def hold_agent_read(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if init == "preparing" and "FROM agents" in statement and not agent_read.is_set():
            agent_read.set()
            release_read.wait(timeout=10)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", hold_agent_read)
    try:
        with _status(session_id, "idle"):
            turn = asyncio.create_task(_initialize(app, db_uri, session_id))
            if init == "sent":
                await poll_until_async(lambda: len(requests) == 1, timeout_s=10.0)
            else:
                assert await asyncio.to_thread(agent_read.wait, 10)
            await _edit_mandate(client, project_id, "Ship weekly.")
            init_sent.set()
            release_read.set()
            await turn
    finally:
        release_read.set()
        sa.event.remove(engine, "before_cursor_execute", hold_agent_read)
    assert _resets(requests) == []
    assert len(_init_bodies(requests)) == 1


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
