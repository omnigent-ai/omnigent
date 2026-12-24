"""Activity reports from the session create, fork, continuation and model routes.

A create, a bundled create and a fork each report the session they made once it
stands, with the request, its body and the response in hand; a failed create
reports the error it raised once what it stored is undone. A rewind, a clear and a
role restart each report the one session they continue in, and never as a fork. A
model set or cleared reports once its whole PATCH succeeds, with the session as it
was and as it is. With the default observer these routes build no report and run
the statements they always ran, and an observer adds none.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.utils import now_epoch
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identity_sessions
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.native._native_supersession import clear_replacement_create_body
from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
from omnigent.planes.http_client import HttpRoleSessions
from omnigent.server import activity_reporting
from omnigent.server.activity_reporting import (
    BundledSessionCreated,
    InputReceived,
    ModelChanged,
    SessionContinued,
    SessionCreated,
    SessionForked,
)
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.server.routes.sessions import routes_core
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.session_level_cap import FORWARDED_INPUTS_CLOSED_LABEL
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.session_journal_store import SessionJournalStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server._activity_capture import RecordingObserver, no_report_built
from tests.server.helpers import (
    all_session_ids,
    build_agent_bundle,
    create_test_agent,
    session_create_request,
)
from tests.server.integration._session_continuation import (
    _HOST_ID,
    _OWNER,
    LiveRunner,
    continue_session,
    create_placed_session,
    resolve_harness_as,
)
from tests.server.integration._session_continuation import (
    live_runner as live_runner,
)
from tests.server.integration.test_sessions_continuation import factory_app as factory_app
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    PROJECT_AGENT_ID,
    _online_host,
    _project_with_identity,
    _start,
)
from tests.server.routes.test_factory_identity_sessions import (
    client_for as client_for,
)
from tests.server.test_factory_tools import _rpc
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


def _added(statements: Sequence[str], baseline: Sequence[str]) -> Counter[str]:
    """The statements *statements* ran beyond *baseline*, which it must include."""
    assert not Counter(baseline) - Counter(statements), "a statement went missing"
    return Counter(statements) - Counter(baseline)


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

    bundled_report, created_report = reports.activities
    assert isinstance(bundled_report, BundledSessionCreated)
    assert (bundled_report.session_id, bundled_report.http_status) == (bundled_id, 201)
    assert bundled_report.actor_id is None
    assert bundled_report.request.url.path == "/v1/sessions"
    assert bundled_report.result is not None
    assert bundled_report.result.session_id == bundled_id
    assert bundled_report.error is None

    assert isinstance(created_report, SessionCreated)
    assert (created_report.session_id, created_report.http_status) == (created_id, 201)
    assert created_report.actor_id is None
    assert created_report.request.url.path == "/v1/sessions"
    assert created_report.body.agent_id == bundled.json()["agent_id"]
    assert created_report.body.cost_control_mode_override == "on"
    assert len(created_report.body.initial_items or []) == 1
    assert created_report.response is not None
    assert created_report.response.id == created_id
    assert created_report.conversation is not None
    assert created_report.conversation.id == created_id
    assert created_report.error is None


async def test_a_failed_create_reports_the_error_it_raised(
    client: httpx.AsyncClient, reports: RecordingObserver
) -> None:
    agent = await create_test_agent(client)
    reports.activities.clear()

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": "no-such-host",
            "cost_control_mode_override": "off",
        },
    )

    assert resp.status_code >= 400, resp.text
    (failed,) = reports.activities
    assert isinstance(failed, SessionCreated)
    assert (failed.session_id, failed.http_status, failed.actor_id) == (None, None, None)
    assert failed.body.host_id == "no-such-host"
    assert failed.body.cost_control_mode_override == "off"
    assert (failed.response, failed.conversation) == (None, None)
    assert isinstance(failed.error, OmnigentError)


class _CancelledByReport(RecordingObserver):
    """Records each report, then is cancelled by each one of *kind*."""

    def __init__(
        self, kind: type[activity_reporting.ServerActivity] = activity_reporting.ServerActivity
    ) -> None:
        super().__init__()
        self.kind = kind

    async def handle(self, activity: activity_reporting.ServerActivity) -> None:
        await super().handle(activity)
        if isinstance(activity, self.kind):
            raise asyncio.CancelledError


async def test_a_create_that_fails_once_stored_is_undone_before_it_is_reported(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observer cancelled by the failure's report can't leave the stored session behind."""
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
    stored: list[str] = []
    fault = RuntimeError("journal unavailable")

    def failing_append(self: SessionJournalStore, session_id: str, *args: Any, **kwargs: Any):
        # The session's row is in; writing its plan is the step after.
        stored.append(session_id)
        raise fault

    monkeypatch.setattr(SessionJournalStore, "append", failing_append)
    observer = _observe(_CancelledByReport())

    resp = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "workflow_id": saved.json()["id"]}
    )

    assert resp.status_code == _CANCELLED_REQUEST, resp.text
    (failed,) = observer.activities
    assert isinstance(failed, SessionCreated)
    assert (failed.session_id, failed.error) == (None, fault)
    [session_id] = stored
    assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id) is None


async def test_a_failed_bundled_create_reports_the_error_it_raised(
    client: httpx.AsyncClient, reports: RecordingObserver
) -> None:
    resp = await _bundled_create(client, b"not a bundle")

    assert resp.status_code >= 400, resp.text
    (failed,) = reports.activities
    assert isinstance(failed, BundledSessionCreated)
    assert (failed.session_id, failed.http_status, failed.actor_id) == (None, None, None)
    assert failed.result is None
    assert isinstance(failed.error, Exception)


async def test_a_bundled_sub_agent_create_reports_its_session(
    client: httpx.AsyncClient, reports: RecordingObserver
) -> None:
    parent = await _bundled_create(
        client, build_agent_bundle("activity-agent", executor=_CLAUDE_SDK)
    )
    assert parent.status_code == 201, parent.text
    reports.activities.clear()

    child = await _bundled_create(
        client,
        build_agent_bundle("activity-helper", executor=_CLAUDE_SDK),
        parent_session_id=parent.json()["session_id"],
    )

    assert child.status_code == 201, child.text
    child_id = child.json()["session_id"]
    (created,) = reports.activities
    assert isinstance(created, BundledSessionCreated)
    assert (created.session_id, created.http_status, created.error) == (child_id, 201, None)
    assert created.result is not None
    assert created.result.session_id == child_id


@pytest.mark.parametrize("client_gives_up", [False, True])
async def test_a_bundled_create_that_fails_once_stored_is_reported_once(
    client: httpx.AsyncClient,
    db_uri: str,
    reports: RecordingObserver,
    monkeypatch: pytest.MonkeyPatch,
    client_gives_up: bool,
) -> None:
    """The create reports its own failure, which it reaches even after its client gives up."""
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
            await poll_until_async(lambda: reports.activities, timeout_s=5)
        else:
            release.set()
            assert (await create).status_code >= 400
    finally:
        release.set()
        create.cancel()
        await asyncio.gather(create, return_exceptions=True)

    (failed,) = reports.activities
    assert isinstance(failed, BundledSessionCreated)
    assert (failed.session_id, failed.http_status, failed.error) == (None, None, fault)
    [session_id] = stored
    assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id) is None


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
    reports.activities.clear()

    resp = await client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"up_to_response_id": "resp_1", "continuation": continuation},
    )

    assert resp.status_code == 201, resp.text
    fork_id = resp.json()["id"]
    (forked,) = reports.activities
    assert isinstance(forked, SessionForked)
    assert (forked.session_id, forked.http_status, forked.actor_id) == (fork_id, 201, None)
    assert forked.request.url.path == f"/v1/sessions/{source_id}/fork"
    assert forked.body.continuation is continuation
    assert forked.body.up_to_response_id == "resp_1"
    assert forked.response.id == fork_id


@pytest.mark.parametrize(("command", "status"), [("rewind", 200), ("clear", 202)])
async def test_a_continuation_reports_its_one_new_session(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    reports: RecordingObserver,
    command: str,
    status: int,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store, executor=_CLAUDE_SDK)
    reports.activities.clear()

    resp = await continue_session(client, store, source_id, command)

    assert resp.status_code == status, resp.text
    new_id = resp.json()["session_id"]
    assert new_id != source_id
    assert store.get_conversation(new_id) is not None
    (continued,) = reports.activities
    assert isinstance(continued, SessionContinued)
    assert (continued.session_id, continued.http_status, continued.actor_id) == (
        new_id,
        status,
        None,
    )
    assert continued.reason == command
    assert continued.response.id == new_id


async def test_a_role_restart_reports_its_one_new_session(restart_case: Any) -> None:
    async with restart_case() as case:
        observer = _observe(RecordingObserver())

        failed, result = await case.replace()

        assert not failed, result
        new_id = result["session_id"]
        (continued,) = observer.of(SessionContinued)
        # The restart answers its caller's own request, so it has no response of its own.
        assert (continued.session_id, continued.http_status) == (new_id, None)
        assert continued.reason == "role_restart"
        assert continued.response.id == new_id
        assert continued.actor_id is not None
        # The restart stops its source in process, so that stop has no response of its own.
        (stop,) = observer.of(InputReceived)
        assert (stop.body.type, stop.http_status, stop.outcome) == (
            "stop_session",
            None,
            "accepted",
        )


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
    (created,) = observer.of(SessionCreated)
    assert (created.session_id, created.http_status, created.request) == (session_id, None, None)
    assert created.response is not None and created.response.id == session_id
    assert created.conversation is not None and created.conversation.id == session_id
    assert created.error is None


async def test_a_role_start_undone_by_a_later_step_reports_nothing(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A role's session is undone when a step after its create fails, so nothing stands.
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    granted: list[str] = []

    async def unavailable(_state: Any, _permissions: Any, session_id: str, **_: Any) -> None:
        granted.append(session_id)
        raise OmnigentError("permission store unavailable", code=ErrorCode.INTERNAL_ERROR)

    monkeypatch.setattr(routes_core, "_grant_default_public", unavailable)
    observer = _observe(RecordingObserver())

    started = await _start(client, project_id, identity_id)

    assert started.status_code == 500, started.text
    assert len(granted) == 1
    assert observer.of(SessionCreated) == []


async def test_a_role_start_whose_sandbox_launch_fails_reports_nothing(
    client_for: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A role's session is undone when its sandbox launch can't be scheduled.
    client = client_for("factory")
    client._transport.app.state.sandbox_config = parse_sandbox_config(_SANDBOXES)
    launched: list[str] = []

    def unavailable(session_id: str, *_: Any, **__: Any) -> None:
        launched.append(session_id)
        raise OmnigentError("launch unavailable", code=ErrorCode.INTERNAL_ERROR)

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
    assert observer.of(SessionCreated) == []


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
    assert observer.of(SessionCreated) == []


async def test_a_sandbox_role_start_cancelled_by_its_report_keeps_its_session_bound(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sandbox role's create binds the role itself. The report comes once a failure can
    # no longer release that binding, so a cancelled observer leaves the role on its
    # live session.
    client = client_for("factory")
    client._transport.app.state.sandbox_config = parse_sandbox_config(_SANDBOXES)
    launched: list[str] = []

    async def launch(**kwargs: Any) -> None:
        launched.append(kwargs["session_id"])

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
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
    observer = _observe(_CancelledByReport(SessionCreated))

    started = await _start(client, project_id, "orchestrator")

    assert started.status_code == _CANCELLED_REQUEST, started.text
    (reported,) = observer.of(SessionCreated)
    assert reported.error is None and reported.session_id is not None
    await poll_until_async(lambda: launched == [reported.session_id], timeout_s=5)
    session = SqlAlchemyConversationStore(db_uri).get_conversation(reported.session_id)
    assert session is not None and not session.archived
    lead = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.active_session_id == reported.session_id


async def test_a_sandbox_role_start_that_lost_its_bind_archives_its_session_when_cancelled(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another start binds the role first, so no one adopts this start's session. An
    # observer cancelled by its report leaves it archived, and the winner live and bound.
    client = client_for("factory")
    client._transport.app.state.sandbox_config = parse_sandbox_config(_SANDBOXES)
    store = SqlAlchemyConversationStore(db_uri)
    winners: list[str] = []
    bind = identity_sessions.bind_role_session

    async def bind_after_a_winner(
        factory: Any, project_id: str, identity_id: str, expected: str | None, session_id: str
    ) -> bool:
        winners.append(store.create_conversation(project_id=project_id).id)
        assert factory.identities.set_active_session(
            project_id, identity_id, winners[-1], expected=expected
        )
        return await bind(factory, project_id, identity_id, expected, session_id)

    monkeypatch.setattr(identity_sessions, "bind_role_session", bind_after_a_winner)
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
    observer = _observe(_CancelledByReport(SessionCreated))

    started = await _start(client, project_id, "orchestrator")

    assert started.status_code == _CANCELLED_REQUEST, started.text
    (reported,) = observer.of(SessionCreated)
    loser = store.get_conversation(reported.session_id)
    assert loser is not None and loser.archived
    [winner_id] = winners
    winner = store.get_conversation(winner_id)
    assert winner is not None and not winner.archived
    lead = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.active_session_id == winner_id


@pytest.mark.parametrize(
    ("form", "status"),
    [("inprocess", _CANCELLED_REQUEST), ("http", 503)],
    ids=["inprocess", "http"],
)
async def test_a_role_start_cancelled_by_its_report_archives_its_unbound_session(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, form: str, status: int
) -> None:
    # A connected host's role is bound only once its start adopts the session, so no one
    # adopts the session of a start its observer cancelled. It's archived, and a retried
    # start leaves the role on one live session. A session plane answers the cancel with
    # 503, which its caller retries once.
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    if form == "http":
        # The plane's answer reaches its caller, as from a server, and isn't raised.
        plane = create_session_plane_app(app, auth=SharedTokenAuth("plane-token"))
        app.state.role_sessions = HttpRoleSessions(
            token="plane-token",
            transport=httpx.ASGITransport(app=plane, raise_app_exceptions=False),
        )
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.get(project_id, user_id=ALICE)
    assert project is not None
    config = {**project.config, "host_id": _online_host(app, monkeypatch)}
    projects.update(project_id, config=config, user_id=ALICE)
    before = all_session_ids(db_uri)
    observer = _observe(_CancelledByReport(SessionCreated))

    cancelled = await _start(client, project_id, identity_id)

    assert cancelled.status_code == status, cancelled.text
    reported = observer.of(SessionCreated)
    assert len(reported) == (2 if form == "http" else 1)
    store = SqlAlchemyConversationStore(db_uri)
    candidates = [store.get_conversation(created.session_id) for created in reported]
    assert all(candidate is not None and candidate.archived for candidate in candidates)
    _observe(RecordingObserver())

    retried = await _start(client, project_id, identity_id)

    assert retried.status_code == 200, retried.text
    session_id = retried.json()["session_id"]
    made = {sid: store.get_conversation(sid) for sid in all_session_ids(db_uri) - before}
    assert {sid for sid, session in made.items() if session and not session.archived} == {
        session_id
    }
    role = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert role is not None and role.active_session_id == session_id


@pytest.mark.parametrize("factory_app", [True], indirect=True)
async def test_a_native_continuation_cancelled_by_its_report_keeps_its_source_closed(
    factory_app: tuple[FastAPI, httpx.AsyncClient, LiveRunner],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The report comes once the create is kept, so a cancelled observer can't reopen the
    # source's queue to the capped inputs its successor must not take over.
    app, client, _runner = factory_app
    resolve_harness_as(monkeypatch, "claude-native")
    store = SqlAlchemyConversationStore(db_uri)
    app.state.host_store = HostStore(db_uri)
    app.state.host_store.upsert_on_connect(host_id=_HOST_ID, name="laptop", user_id=_OWNER)
    source_id = await create_placed_session(client, store)
    store.set_labels(source_id, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
    app.state.factory_forwarded_caps_enabled = lambda: True
    snapshot = (await client.get(f"/v1/sessions/{source_id}")).json()
    before = all_session_ids(db_uri)
    observer = _observe(_CancelledByReport(SessionCreated))

    resp = await client.post(
        "/v1/sessions",
        json=clear_replacement_create_body(
            snapshot, agent_id=snapshot["agent_id"], labels=dict(snapshot["labels"])
        ),
    )

    assert resp.status_code == _CANCELLED_REQUEST, resp.text
    (created,) = observer.activities
    assert isinstance(created, SessionCreated) and created.error is None
    assert all_session_ids(db_uri) == before | {created.session_id}
    assert store.get_labels(source_id, (FORWARDED_INPUTS_CLOSED_LABEL,))


async def test_a_role_restart_cancelled_by_its_report_still_archives_its_source(
    restart_case: Any,
) -> None:
    # The report comes once the stopped source is archived, so a cancelled observer
    # can't leave it unarchived beside its successor.
    async with restart_case() as case:
        observer = _observe(_CancelledByReport(SessionContinued))

        restart = {"identity_id": case.role, "restart": True, "session_id": case.source}
        resp = await _rpc(
            case.client,
            case.lead,
            "tools/call",
            {"name": "identity_session", "arguments": restart},
        )

        assert resp.status_code == _CANCELLED_REQUEST, resp.text

        (continued,) = observer.of(SessionContinued)
        assert case.ids() - case.before == {continued.session_id}
        assert case.store.get_conversation(continued.session_id) is not None
        assert case.store.get_conversation(case.source).archived


async def test_a_server_create_given_no_report_list_reports_before_it_returns(
    client_for: Any, db_uri: str
) -> None:
    # Only a caller that collects the report makes it itself.
    client = client_for("factory")
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    observer = _observe(RecordingObserver())
    body = ProjectSessionCreateRequest(
        project_id=project_id, agent_id=PROJECT_AGENT_ID, title="Intake"
    )

    created = await app.state.session_create(session_create_request(app), ALICE, body)

    (reported,) = observer.of(SessionCreated)
    assert (reported.session_id, reported.http_status, reported.error) == (created.id, 201, None)


# -- model changes --------------------------------------------------------------------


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
    reports.activities.clear()

    resp = await client.patch(f"/v1/sessions/{session_id}", json=patch)

    assert resp.status_code == 200, resp.text
    (changed,) = reports.activities
    assert isinstance(changed, ModelChanged)
    assert (changed.session_id, changed.http_status, changed.actor_id) == (
        session_id,
        200,
        None,
    )
    assert changed.previous.model_override == "gpt-5.6-luna"
    assert changed.updated.model_override == model
    assert changed.body.silent is bool(patch.get("silent"))
    assert changed.clear_model is cleared
    assert changed.deferred is False


async def test_a_patch_without_a_model_reports_nothing(
    client: httpx.AsyncClient, db_uri: str, reports: RecordingObserver
) -> None:
    session_id = await _session(client, db_uri)
    reports.activities.clear()

    resp = await client.patch(f"/v1/sessions/{session_id}", json={"title": "Renamed"})

    assert resp.status_code == 200, resp.text
    assert reports.activities == []


async def test_a_model_change_in_a_failed_patch_reports_nothing(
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
        reports.activities.clear()
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"model_override": "gpt-5.6-sol", "collaboration_mode": "plan"},
        )
    finally:
        await fake_runner.aclose()
        set_runner_client(None)

    assert resp.status_code == 503, resp.text
    assert forwarded == ["model_change", "plan_mode_change"]
    assert reports.activities == []


# -- statement budgets ----------------------------------------------------------------

Request = Callable[[], Awaitable[httpx.Response]]


async def _prepared(
    operation: str, client: httpx.AsyncClient, store: SqlAlchemyConversationStore, db_uri: str
) -> Request:
    """A request for *operation* on newly made sessions, to run once."""
    if operation == "create":
        agent = await create_test_agent(client)
        return lambda: client.post("/v1/sessions", json={"agent_id": agent["id"]})
    if operation == "bundled":
        bundle = build_agent_bundle("activity-agent")
        return lambda: _bundled_create(client, bundle)
    if operation == "fork":
        source_id = await create_placed_session(client, store, host=False, runner_id=None)
        return lambda: client.post(f"/v1/sessions/{source_id}/fork", json={})
    if operation in ("rewind", "clear"):
        source_id = await create_placed_session(client, store, executor=_CLAUDE_SDK)
        return lambda: continue_session(client, store, source_id, operation)
    if operation == "failed-create":
        agent = await create_test_agent(client)
        return lambda: client.post(
            "/v1/sessions", json={"agent_id": agent["id"], "host_id": "no-such-host"}
        )
    if operation == "failed-bundled":
        return lambda: _bundled_create(client, b"not a bundle")
    session_id = await _session(client, db_uri)
    return lambda: client.patch(
        f"/v1/sessions/{session_id}", json={"model_override": "gpt-5.6-sol"}
    )


@pytest.mark.parametrize("operation", ["create", "bundled", "fork", "rewind", "model"])
async def test_an_observer_adds_no_statement(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """With the default, and with an observer, the route runs the same statements.

    The default runs no reporting code, so it runs what the route always ran.
    """
    del live_runner
    store = SqlAlchemyConversationStore(db_uri)
    # The first request warms per-process caches, so the two measured ones match.
    assert (await (await _prepared(operation, client, store, db_uri))()).status_code < 300
    # A write stamps the session's updated_at in whole seconds, so it runs an UPDATE only
    # when the second has turned since the row's last write. Each measured request, from
    # its sessions' creation on, gets one fixed second, so no UPDATE rests on the clock.
    stamp = now_epoch()
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: stamp
    )
    default_request = await _prepared(operation, client, store, db_uri)
    with recorded_statements(engines=[sa.Engine], own_work_only=True) as default:
        assert (await default_request()).status_code < 300
    observed_request = await _prepared(operation, client, store, db_uri)
    observer = _observe(RecordingObserver())
    with recorded_statements(engines=[sa.Engine], own_work_only=True) as observed:
        assert (await observed_request()).status_code < 300

    assert default, "no statement was recorded"
    assert observer.activities, "the observed request reported nothing"
    assert _added(observed, default) == Counter()


# -- the default ----------------------------------------------------------------------


def _refused(*_args: Any, **_kwargs: Any) -> None:
    raise OmnigentError("store unavailable", code=ErrorCode.INTERNAL_ERROR)


async def _unavailable(*args: Any, **kwargs: Any) -> None:
    _refused(*args, **kwargs)


@pytest.mark.parametrize(
    ("operation", "fails"),
    [
        ("create", False),
        ("bundled", False),
        ("fork", False),
        ("rewind", False),
        ("clear", False),
        ("model", False),
        ("failed-create", True),
        ("failed-bundled", True),
        pytest.param("bundled", True, id="bundled-failed-once-stored"),
    ],
)
async def test_with_the_default_a_session_route_builds_no_report(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    fails: bool,
) -> None:
    del live_runner
    send = await _prepared(operation, client, SqlAlchemyConversationStore(db_uri), db_uri)
    if operation == "bundled" and fails:
        monkeypatch.setattr(routes_core, "record_profile", _unavailable)

    with no_report_built():
        resp = await send()

    assert (resp.status_code >= 400) is fails, resp.text


async def test_with_the_default_a_role_start_builds_no_report(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)

    with no_report_built():
        started = await _start(client, project_id, identity_id)

    assert started.status_code == 200, started.text


@pytest.mark.parametrize("step", ["launch", "grant"])
async def test_with_the_default_a_create_failing_once_its_session_stands_builds_no_report(
    client_for: Any, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    client = client_for("factory")
    if step == "launch":
        client._transport.app.state.sandbox_config = parse_sandbox_config(_SANDBOXES)
        monkeypatch.setattr(routes_core, "_start_managed_launch_task", _refused)
    else:
        monkeypatch.setattr(routes_core, "_grant_default_public", _unavailable)
    body = {"agent_id": PROJECT_AGENT_ID, **({"host_type": "managed"} if step == "launch" else {})}

    with no_report_built():
        resp = await client.post("/v1/sessions", json=body, headers=HEADERS)

    assert resp.status_code == 500, resp.text


async def test_with_the_default_a_role_restart_builds_no_report(restart_case: Any) -> None:
    async with restart_case() as case:
        with no_report_built():
            failed, result = await case.replace()

        assert not failed, result
