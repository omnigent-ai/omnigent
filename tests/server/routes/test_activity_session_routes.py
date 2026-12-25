"""Activity reports from the session create, fork, continuation and update routes.

A create, a bundled create and a fork each report the session they made once it
stands, with the request, its body and the response in hand; a failed create
reports the error it raised once what it stored is undone. A rewind and a role
restart each report the one session they continue in, and never as a fork. A PATCH
reports once it ends, with the model it set or cleared once that change stands.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import ActivityReport
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.routes.sessions import routes_core
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_journal_store import SessionJournalStore
from tests._helpers.polling import poll_until_async
from tests.server._activity_capture import RecordingObserver
from tests.server.helpers import build_agent_bundle, create_test_agent, session_create_request
from tests.server.integration._session_continuation import (
    LiveRunner,
    continue_session,
    create_placed_session,
)
from tests.server.integration._session_continuation import (
    live_runner as live_runner,
)
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    PROJECT_AGENT_ID,
    _project_with_identity,
    _start,
)
from tests.server.routes.test_factory_identity_sessions import (
    client_for as client_for,
)
from tests.server.test_factory_tools import restart_case as restart_case

pytestmark = pytest.mark.asyncio

_CLAUDE_SDK = {"type": "omnigent", "config": {"harness": "claude-sdk"}}

# The app answers a cancel that escaped its route with 499.
_CANCELLED_REQUEST = 499

# The server config's sandbox section, with one provider.
_SANDBOXES = {
    "server_url": "https://managed-test.example.com",
    "providers": [{"provider": "daytona"}],
}


def _observe(observer: RecordingObserver) -> RecordingObserver:
    """Install *observer* as an embedding application does, after its app is built.

    ``create_app`` installs its own observer, so one installed before the app
    would be replaced.
    """
    activity_reporting.install_server_activity_observer(observer)
    return observer


@pytest.fixture
def reports(app: FastAPI, activity_reports: RecordingObserver) -> RecordingObserver:
    """The recording observer, installed after the shared app."""
    return _observe(activity_reports)


def _continuation_feature_on(app: FastAPI) -> None:
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "terminal_rewind_continuation"}
    )


async def _bundled_create(
    client: httpx.AsyncClient, bundle: bytes, *, parent_session_id: str | None = None
) -> httpx.Response:
    metadata = {} if parent_session_id is None else {"parent_session_id": parent_session_id}
    return await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )


def _assert_failed_create(report: ActivityReport, error: object) -> None:
    """Check *report* is a create that failed with *error* and left no session."""
    assert report.name == "session.created"
    assert (report.session_id, report.result, report.conversation) == (None, None, None)
    assert report.error is error


# -- creates --------------------------------------------------------------------------


async def test_a_bundled_create_and_a_create_report_their_sessions(
    client: httpx.AsyncClient, reports: RecordingObserver
) -> None:
    bundled = await _bundled_create(
        client, build_agent_bundle("activity-agent", executor=_CLAUDE_SDK)
    )
    assert bundled.status_code == 201, bundled.text
    bundled_id = bundled.json()["session_id"]
    created = await client.post(
        "/v1/sessions",
        json={
            "agent_id": bundled.json()["agent_id"],
            "cost_control_mode_override": "on",
            "initial_items": [
                {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": "Hi"}]},
                },
            ],
        },
    )
    assert created.status_code == 201, created.text
    created_id = created.json()["id"]

    bundled_report, created_report = reports.reports
    assert bundled_report.name == created_report.name == "session.created"
    assert (bundled_report.session_id, bundled_report.http_status) == (bundled_id, 201)
    assert bundled_report.actor_id is None
    assert bundled_report.request.url.path == "/v1/sessions"
    assert bundled_report.result.session_id == bundled_id
    assert bundled_report.attributes == {"bundled": True}
    assert bundled_report.error is None

    assert (created_report.session_id, created_report.http_status) == (created_id, 201)
    assert created_report.actor_id is None
    assert created_report.request.url.path == "/v1/sessions"
    assert created_report.body.agent_id == bundled.json()["agent_id"]
    assert created_report.body.cost_control_mode_override == "on"
    assert len(created_report.body.initial_items or []) == 1
    assert created_report.result.id == created_id
    assert created_report.conversation.id == created_id
    assert created_report.attributes == {}
    assert created_report.error is None


async def test_a_failed_create_reports_the_error_it_raised(
    client: httpx.AsyncClient, reports: RecordingObserver
) -> None:
    agent = await create_test_agent(client)
    reports.reports.clear()

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": "no-such-host",
            "cost_control_mode_override": "off",
        },
    )

    assert resp.status_code >= 400, resp.text
    (failed,) = reports.reports
    assert isinstance(failed.error, OmnigentError)
    _assert_failed_create(failed, failed.error)
    assert (failed.http_status, failed.actor_id) == (resp.status_code, None)
    assert failed.body.host_id == "no-such-host"
    assert failed.body.cost_control_mode_override == "off"


async def test_a_create_that_fails_once_stored_is_undone_before_it_is_reported(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "workflows"})
    agent = await create_test_agent(client)
    saved = await client.post(
        "/v1/workflows",
        json={
            "name": "Review changes",
            "description": "Review the local changes.",
            "steps": [{"id": "review", "name": "Review the diff", "goal": "Find regressions."}],
        },
    )
    assert saved.status_code == 200, saved.text
    store = SqlAlchemyConversationStore(db_uri)
    stored: list[str] = []
    fault = RuntimeError("journal unavailable")

    def failing_append(self: SessionJournalStore, session_id: str, *args: Any, **kwargs: Any):
        # The session's row is in; writing its plan is the step after.
        stored.append(session_id)
        raise fault

    class _Checking(RecordingObserver):
        """Records whether the stored session was still there when each report came."""

        def __init__(self) -> None:
            super().__init__()
            self.left: list[bool] = []

        def handle(self, report: ActivityReport) -> None:
            super().handle(report)
            self.left.append(store.get_conversation(stored[0]) is not None)

    monkeypatch.setattr(SessionJournalStore, "append", failing_append)
    observer = _observe(_Checking())

    # The shared client raises what the app didn't handle.
    with pytest.raises(RuntimeError) as raised:
        await client.post(
            "/v1/sessions", json={"agent_id": agent["id"], "workflow_id": saved.json()["id"]}
        )

    assert raised.value is fault
    (failed,) = observer.reports
    _assert_failed_create(failed, fault)
    assert observer.left == [False]


async def test_a_failed_bundled_create_reports_the_error_it_raised(
    client: httpx.AsyncClient, reports: RecordingObserver
) -> None:
    resp = await _bundled_create(client, b"not a bundle")

    assert resp.status_code >= 400, resp.text
    (failed,) = reports.reports
    assert isinstance(failed.error, Exception)
    _assert_failed_create(failed, failed.error)
    assert (failed.http_status, failed.actor_id) == (resp.status_code, None)
    assert failed.attributes == {"bundled": True}


async def test_a_bundled_sub_agent_create_reports_its_session(
    client: httpx.AsyncClient, reports: RecordingObserver
) -> None:
    parent = await _bundled_create(
        client, build_agent_bundle("activity-agent", executor=_CLAUDE_SDK)
    )
    assert parent.status_code == 201, parent.text
    reports.reports.clear()

    child = await _bundled_create(
        client,
        build_agent_bundle("activity-helper", executor=_CLAUDE_SDK),
        parent_session_id=parent.json()["session_id"],
    )

    assert child.status_code == 201, child.text
    child_id = child.json()["session_id"]
    (created,) = reports.reports
    assert (created.session_id, created.http_status, created.error) == (child_id, 201, None)
    assert created.result.session_id == child_id


@pytest.mark.parametrize("client_gives_up", [False, True])
async def test_a_bundled_create_that_fails_once_stored_reports_unless_its_client_gave_up(
    client: httpx.AsyncClient,
    db_uri: str,
    reports: RecordingObserver,
    monkeypatch: pytest.MonkeyPatch,
    client_gives_up: bool,
) -> None:
    """The create finishes, and undoes what it stored, even after its client gives up."""
    store = SqlAlchemyConversationStore(db_uri)
    stored: list[str] = []
    release = asyncio.Event()
    fault = OmnigentError("profile store unavailable", code=ErrorCode.INTERNAL_ERROR)

    async def failing_record_profile(_request: Any, session_id: str, *args: Any) -> None:
        # The session's row is in; recording its profile is a step after.
        stored.append(session_id)
        await release.wait()
        raise fault

    monkeypatch.setattr(routes_core, "record_profile", failing_record_profile)
    create = asyncio.create_task(
        _bundled_create(client, build_agent_bundle("activity-agent", executor=_CLAUDE_SDK))
    )
    try:
        await poll_until_async(lambda: stored, timeout_s=5)
        if client_gives_up:
            create.cancel()
            with pytest.raises(asyncio.CancelledError):
                await create
            release.set()
            await poll_until_async(lambda: store.get_conversation(stored[0]) is None, timeout_s=5)
        else:
            release.set()
            assert (await create).status_code == 500
    finally:
        release.set()
        create.cancel()
        await asyncio.gather(create, return_exceptions=True)

    [session_id] = stored
    assert store.get_conversation(session_id) is None
    if client_gives_up:
        assert reports.reports == []
    else:
        (failed,) = reports.reports
        _assert_failed_create(failed, fault)
        assert failed.http_status == 500


# -- forks and continuations ----------------------------------------------------------


@pytest.mark.parametrize("continuation", [False, True])
async def test_a_fork_is_reported_once_from_its_route(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    reports: RecordingObserver,
    continuation: bool,
) -> None:
    _continuation_feature_on(app)
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        client, store, host=False, runner_id=None, executor=_CLAUDE_SDK
    )
    reports.reports.clear()

    resp = await client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": continuation},
    )

    assert resp.status_code == 201, resp.text
    fork_id = resp.json()["id"]
    (forked,) = reports.reports
    assert (forked.name, forked.session_id, forked.http_status, forked.actor_id) == (
        "session.forked",
        fork_id,
        201,
        None,
    )
    assert forked.request.url.path == f"/v1/sessions/{source_id}/fork"
    assert forked.body.continuation is continuation
    assert forked.body.up_to_response_id == "resp_1"
    assert forked.result.id == fork_id


async def test_a_rewind_reports_its_one_new_session(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    reports: RecordingObserver,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store, executor=_CLAUDE_SDK)
    reports.reports.clear()

    resp = await continue_session(client, store, source_id, "rewind")

    assert resp.status_code == 200, resp.text
    new_id = resp.json()["session_id"]
    assert new_id != source_id
    assert store.get_conversation(new_id) is not None
    (continued,) = reports.reports
    assert (continued.name, continued.session_id, continued.http_status) == (
        "session.continued",
        new_id,
        200,
    )
    assert continued.actor_id is None
    assert continued.attributes == {"reason": "rewind"}
    assert continued.conversation.id == source_id
    assert continued.result.session_id == new_id


async def test_a_clear_reports_only_its_event(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    reports: RecordingObserver,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store, executor=_CLAUDE_SDK)
    reports.reports.clear()

    resp = await continue_session(client, store, source_id, "clear")

    assert resp.status_code == 202, resp.text
    assert resp.json()["session_id"] != source_id
    (cleared,) = reports.reports
    assert (cleared.name, cleared.session_id, cleared.http_status) == (
        "session.input",
        source_id,
        202,
    )
    assert cleared.body.type == "clear"


async def test_a_role_restart_reports_its_one_new_session(restart_case: Any) -> None:
    async with restart_case() as case:
        observer = _observe(RecordingObserver())

        failed, result = await case.replace()

        assert not failed, result
        new_id = result["session_id"]
        (continued,) = observer.named("session.continued")
        # The restart answers its caller's own request, so it has no response of its own.
        assert (continued.session_id, continued.http_status, continued.error) == (
            new_id,
            None,
            None,
        )
        assert continued.attributes == {"reason": "role_restart"}
        assert continued.conversation.id == case.source
        assert continued.actor_id is not None
        # The restart stops its source in process, so that stop has no response of its own.
        (stop,) = observer.named("session.input")
        assert (stop.session_id, stop.body.type, stop.http_status) == (
            case.source,
            "stop_session",
            None,
        )
        assert stop.attributes == {"outcome": "accepted"}


async def test_a_role_start_reports_its_session_with_no_http_request(
    client_for: Any, db_uri: str
) -> None:
    # The server starts a role's first session in process, on a request with no route.
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    observer = _observe(RecordingObserver())

    started = await _start(client, project_id, identity_id)

    assert started.status_code == 200, started.text
    session_id = started.json()["session_id"]
    (created,) = observer.named("session.created")
    assert (created.session_id, created.http_status, created.request) == (session_id, None, None)
    assert created.result.id == session_id
    assert created.conversation.id == session_id
    assert created.error is None


async def test_a_role_start_undone_by_a_later_step_reports_its_failure_with_no_session(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A role's session is undone when a step after its create fails, so nothing stands.
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    granted: list[str] = []
    fault = OmnigentError("permission store unavailable", code=ErrorCode.INTERNAL_ERROR)

    async def unavailable(_state: Any, _permissions: Any, session_id: str, **_: Any) -> None:
        granted.append(session_id)
        raise fault

    monkeypatch.setattr(routes_core, "_grant_default_public", unavailable)
    observer = _observe(RecordingObserver())

    started = await _start(client, project_id, identity_id)

    assert started.status_code == 500, started.text
    [session_id] = granted
    assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id) is None
    (failed,) = observer.named("session.created")
    _assert_failed_create(failed, fault)
    assert (failed.http_status, failed.request) == (500, None)


async def test_a_role_start_whose_sandbox_launch_fails_reports_its_failure_with_no_session(
    client_for: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A role's session is undone when its sandbox launch can't be scheduled.
    client = client_for("factory")
    client._transport.app.state.sandbox_config = parse_sandbox_config(_SANDBOXES)
    launched: list[str] = []
    fault = OmnigentError("launch unavailable", code=ErrorCode.INTERNAL_ERROR)

    def unavailable(session_id: str, *_: Any, **__: Any) -> None:
        launched.append(session_id)
        raise fault

    monkeypatch.setattr(routes_core, "_start_managed_launch_task", unavailable)
    repository = {"url": "https://git.example.com/team/app.git", "branch": "main"}
    config = {"agent_id": PROJECT_AGENT_ID, "repository": repository, "host_id": "__sandbox__"}
    created = await client.post(
        "/v1/projects", json={"name": "P", "config": config}, headers=HEADERS
    )
    project_id = created.json()["id"]
    enabled = await client.put(
        f"/v1/projects/{project_id}/factory", json={"enabled": True}, headers=HEADERS
    )
    assert enabled.status_code == 200, enabled.text
    observer = _observe(RecordingObserver())

    started = await _start(client, project_id, "orchestrator")

    assert started.status_code == 500, started.text
    assert len(launched) == 1
    (failed,) = observer.named("session.created")
    _assert_failed_create(failed, fault)


@pytest.mark.parametrize("managed", [True, False], ids=["launch", "grant"])
async def test_a_create_cancelled_once_its_session_stands_keeps_it_and_reports_nothing(
    client_for: Any, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    # A cancel isn't a failure, so a create cancelled at its sandbox launch or its
    # public grant reports nothing. The session it created stands.
    client = client_for("factory")
    reached: list[str] = []

    def cancelled(session_id: str, *_: Any, **__: Any) -> None:
        reached.append(session_id)
        raise asyncio.CancelledError

    async def cancelled_grant(_state: Any, _permissions: Any, session_id: str, **_: Any) -> None:
        cancelled(session_id)

    if managed:
        client._transport.app.state.sandbox_config = parse_sandbox_config(_SANDBOXES)
        monkeypatch.setattr(routes_core, "_start_managed_launch_task", cancelled)
    else:
        monkeypatch.setattr(routes_core, "_grant_default_public", cancelled_grant)
    observer = _observe(RecordingObserver())

    body = {"agent_id": PROJECT_AGENT_ID, **({"host_type": "managed"} if managed else {})}
    resp = await client.post("/v1/sessions", json=body, headers=HEADERS)

    assert resp.status_code == _CANCELLED_REQUEST, resp.text
    [session_id] = reached
    kept = await client.get(f"/v1/sessions/{session_id}", headers=HEADERS)
    assert kept.status_code == 200, kept.text
    assert observer.named("session.created") == []


async def test_a_server_create_reports_before_it_returns(client_for: Any, db_uri: str) -> None:
    client = client_for("factory")
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    observer = _observe(RecordingObserver())
    body = ProjectSessionCreateRequest(
        project_id=project_id, agent_id=PROJECT_AGENT_ID, title="Intake"
    )

    created = await app.state.session_create(session_create_request(app), ALICE, body)

    (reported,) = observer.named("session.created")
    assert (reported.session_id, reported.http_status, reported.error) == (created.id, 201, None)


# -- updates --------------------------------------------------------------------------


async def _session(client: httpx.AsyncClient, db_uri: str, **create: Any) -> str:
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"], **create})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    SqlAlchemyConversationStore(db_uri).update_conversation(
        session_id, model_override="gpt-5.6-luna"
    )
    return session_id


@pytest.mark.parametrize(
    ("patch", "cleared", "model"),
    [
        ({"model_override": "gpt-5.6-sol"}, False, "gpt-5.6-sol"),
        ({"model_override": "gpt-5.6-sol", "silent": True}, False, "gpt-5.6-sol"),
        ({"model_override": "default"}, True, None),
    ],
    ids=["set", "silent", "cleared"],
)
async def test_a_model_change_reports_the_session_as_it_was_and_is(
    client: httpx.AsyncClient,
    db_uri: str,
    reports: RecordingObserver,
    patch: dict[str, Any],
    cleared: bool,
    model: str | None,
) -> None:
    session_id = await _session(client, db_uri)
    reports.reports.clear()

    resp = await client.patch(f"/v1/sessions/{session_id}", json=patch)

    assert resp.status_code == 200, resp.text
    (changed,) = reports.reports
    assert (changed.name, changed.session_id, changed.http_status, changed.actor_id) == (
        "session.updated",
        session_id,
        200,
        None,
    )
    assert changed.conversation.model_override == "gpt-5.6-luna"
    assert changed.result.model_override == model
    assert changed.body.silent is bool(patch.get("silent"))
    assert changed.attributes == {"model": model, "clear_model": cleared, "deferred": False}


async def test_a_patch_without_a_model_reports_no_model_change(
    client: httpx.AsyncClient, db_uri: str, reports: RecordingObserver
) -> None:
    session_id = await _session(client, db_uri)
    reports.reports.clear()

    resp = await client.patch(f"/v1/sessions/{session_id}", json={"title": "Renamed"})

    assert resp.status_code == 200, resp.text
    (updated,) = reports.reports
    assert (updated.name, updated.session_id, updated.http_status) == (
        "session.updated",
        session_id,
        200,
    )
    assert (updated.attributes, updated.conversation) == ({}, None)


async def test_a_failed_patch_reports_the_model_change_that_stood(
    client: httpx.AsyncClient, db_uri: str, reports: RecordingObserver
) -> None:
    """The runner takes the model change, then refuses the Plan mode the same PATCH asks for."""
    from omnigent.runtime import set_runner_client

    forwarded: list[str] = []

    def runner(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/events"):
            return httpx.Response(200, json={})
        event_type = json.loads(request.content)["type"]
        forwarded.append(event_type)
        if event_type == "plan_mode_change":
            return httpx.Response(503, json={"error": "codex_native_settings_update_failed"})
        return httpx.Response(200, json={"queued": True})

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner"
    )
    set_runner_client(fake_runner)
    try:
        session_id = await _session(
            client,
            db_uri,
            labels={"omnigent.ui": "terminal", "omnigent.wrapper": "codex-native-ui"},
        )
        reports.reports.clear()
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"model_override": "gpt-5.6-sol", "collaboration_mode": "plan"},
        )
    finally:
        await fake_runner.aclose()
        set_runner_client(None)

    assert resp.status_code == 503, resp.text
    assert forwarded == ["model_change", "plan_mode_change"]
    (failed,) = reports.reports
    assert (failed.name, failed.session_id, failed.http_status) == (
        "session.updated",
        session_id,
        503,
    )
    assert failed.error is not None and failed.result is None
    assert failed.conversation.model_override == "gpt-5.6-luna"
    assert failed.attributes == {"model": "gpt-5.6-sol", "clear_model": False, "deferred": False}
