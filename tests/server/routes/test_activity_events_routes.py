"""Activity reports from the session events route: inputs and session statuses.

An input is reported once its outcome is known, with the event's body and the
stored session in hand. A session status is reported once it is published, with
the harness the route resolved, if it resolved one. With the do-nothing default
the route builds no report, and an observer adds no statement and no harness
resolve, so the route runs what it always ran.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import ResourceEventData
from omnigent.policies.registry import load_registry
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime import pending_elicitations
from omnigent.server import activity_reporting, session_live_state
from omnigent.server.activity_reporting import (
    InputReceived,
    ServerActivity,
    SessionStatusReported,
)
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.routes._sessions import orchestration
from omnigent.server.scheduled import session_triggers
from omnigent.spec.types import SkillSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.tools.builtins.load_skill import format_skill_meta_text
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server._activity_capture import RecordingObserver, no_report_built
from tests.server.helpers import (
    create_session_for_agent,
    create_test_agent,
    register_test_runner,
)

_CODEX = {"type": "omnigent", "config": {"harness": "codex-native"}}
_OPENCODE = {"type": "omnigent", "config": {"harness": "opencode-native"}}
_SKILL = {"name": "review", "description": "Review the change.", "content": "Look hard."}


def _observe(observer: RecordingObserver | None) -> None:
    """Install *observer* the way an embedding application does, after the app is built.

    ``create_app`` installs its own observer, the default for the shared app
    fixtures, so an observer installed before the app would be replaced.
    """
    activity_reporting.install_server_activity_observer(observer)


class _Raising(RecordingObserver):
    """An observer whose every report raises *exc*."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    async def handle(self, activity: ServerActivity) -> None:
        raise self.exc


def _message(role: str = "user", text: str = "hello", **data: Any) -> dict[str, Any]:
    return {
        "type": "message",
        "data": {"role": role, "content": [{"type": "input_text", "text": text}], **data},
    }


def _status(status: str, **data: Any) -> dict[str, Any]:
    return {"type": "external_session_status", "data": {"status": status, **data}}


async def _post(
    client: httpx.AsyncClient, session_id: str, event: dict[str, Any]
) -> httpx.Response:
    return await client.post(f"/v1/sessions/{session_id}/events", json=event)


async def _session(
    client: httpx.AsyncClient, executor: dict[str, Any] | None = None, **agent: Any
) -> str:
    created = await create_test_agent(client, executor=executor, **agent)
    return await create_session_for_agent(client, created["id"])


_RUNNER_ID = "runner_activity"


class _Heartbeats(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"type":"session.heartbeat"}\n\n'
        await asyncio.Future()


@contextlib.asynccontextmanager
async def _runner(
    app: FastAPI,
    db_uri: str,
    session_id: str,
    answer: Callable[[httpx.Request], httpx.Response | None] | None = None,
) -> AsyncIterator[None]:
    """Bind *session_id* to an in-process runner that takes what it's sent.

    *answer* may answer a request itself; it returns ``None`` to leave it to the default.
    """

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stream"):
            return httpx.Response(
                200, stream=_Heartbeats(), headers={"content-type": "text/event-stream"}
            )
        answered = answer(request) if answer is not None else None
        if answered is not None:
            return answered
        if request.url.path == "/v1/sessions":
            return httpx.Response(201, json={})
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://runner"
    ) as runner:
        register_test_runner(app, _RUNNER_ID, harnesses=["claude-sdk", "codex"])
        app.state.runner_router._clients[_RUNNER_ID] = runner
        assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
        try:
            yield
        finally:
            relays = {
                sid: relay.task
                for sid, relay in orchestration._runner_relay_tasks.items()
                if relay.runner_id == _RUNNER_ID
            }
            orchestration._cancel_runner_relays(list(relays))
            await asyncio.gather(*relays.values(), return_exceptions=True)
            app.state.runner_router._clients.pop(_RUNNER_ID, None)
            app.state.tunnel_registry.deregister(_RUNNER_ID)


async def _settle_live_state() -> None:
    """Wait for the ordered live-state writes queued so far, so a count includes them."""
    done = threading.Event()
    session_live_state.submit("test_barrier", done.set)
    assert await asyncio.to_thread(done.wait, 10)


@contextlib.contextmanager
def _triggers_on(db_uri: str) -> Iterator[None]:
    """Turn session triggers on with real stores, so an idle status resolves its harness."""
    session_triggers.configure(
        SqlAlchemyScheduledTaskStore(db_uri), SqlAlchemyConversationStore(db_uri)
    )
    try:
        assert session_triggers.enabled()
        yield
    finally:
        session_triggers.configure(None)


@pytest.fixture
def policy_handlers() -> Iterator[None]:
    """Allow the test-only fixed-action handler, as an operator's policy_modules entry would."""
    load_registry(extra_modules=["omnigent._e2e_policy_callables"])
    yield
    load_registry()


async def _attach_policy(client: httpx.AsyncClient, session_id: str, action: str) -> None:
    response = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json={
            "name": f"fixed_{action}",
            "type": "python",
            "handler": "omnigent.policies.function.make_fixed_action_callable",
            "factory_params": {"action": action, "reason": f"Fixed {action}"},
        },
    )
    assert response.status_code == 200, response.text


def _assert_input(
    activity: ServerActivity,
    session_id: str,
    event: dict[str, Any],
    *,
    outcome: str,
    policy_verdict: str | None,
) -> InputReceived:
    """Check *activity* reports *event*'s *outcome* on *session_id*, and return it."""
    assert isinstance(activity, InputReceived)
    assert (activity.session_id, activity.http_status, activity.actor_id) == (
        session_id,
        202,
        None,
    )
    assert (activity.outcome, activity.policy_verdict) == (outcome, policy_verdict)
    assert activity.body.type == event["type"]
    assert activity.conversation.id == session_id
    return activity


# -- inputs -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "policy_verdict"),
    [
        (_message(origin="loop"), "allow"),
        (_message(role="assistant", agent="helper"), None),
    ],
    ids=["user", "assistant"],
)
async def test_a_message_the_runner_takes_reports_accepted(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    event: dict[str, Any],
    policy_verdict: str | None,
) -> None:
    session_id = await _session(client)
    observer = RecordingObserver()
    _observe(observer)

    async with _runner(app, db_uri, session_id):
        response = await _post(client, session_id, event)

    assert response.status_code == 202, response.text
    assert response.json().get("rejected") is None
    (reported,) = observer.of(InputReceived)
    _assert_input(reported, session_id, event, outcome="accepted", policy_verdict=policy_verdict)
    assert reported.body.data["role"] == event["data"]["role"]
    assert reported.body.data.get("origin") == event["data"].get("origin")


async def test_a_denied_message_reports_the_verdict_and_what_it_carried(
    policy_client: httpx.AsyncClient, db_uri: str, policy_handlers: None
) -> None:
    session_id = await _session(policy_client)
    await _attach_policy(policy_client, session_id, "deny")
    event = {
        **_message(),
        "model_override": "gpt-5",
        "tools": [{"type": "function", "function": {"name": "get_weather"}}],
    }
    uploaded = await policy_client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("notes.txt", b"Notes.", "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    event["data"]["content"] += [
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
        {"type": "input_file", "file_id": uploaded.json()["id"]},
    ]
    observer = RecordingObserver()
    _observe(observer)

    response = await _post(policy_client, session_id, event)

    assert response.status_code == 202, response.text
    assert response.json()["denied"] is True
    (reported,) = observer.activities
    _assert_input(reported, session_id, event, outcome="denied", policy_verdict="deny")
    assert reported.body.model_override == "gpt-5"
    assert len(reported.body.tools or []) == 1
    assert reported.body.data["content"] == event["data"]["content"]


async def test_a_denied_slash_command_reports_the_verdict(
    policy_client: httpx.AsyncClient, db_uri: str, policy_handlers: None
) -> None:
    session_id = await _session(policy_client, skills=[_SKILL])
    await _attach_policy(policy_client, session_id, "deny")
    observer = RecordingObserver()
    _observe(observer)
    event = {"type": "slash_command", "data": {"kind": "skill", "name": "review"}}

    response = await _post(policy_client, session_id, event)

    assert response.status_code == 202, response.text
    assert response.json()["denied"] is True
    (reported,) = observer.activities
    _assert_input(reported, session_id, event, outcome="denied", policy_verdict="deny")


async def test_an_asked_slash_command_reports_the_verdict_and_its_approval_reports_accepted(
    policy_client: httpx.AsyncClient, db_uri: str, policy_handlers: None
) -> None:
    session_id = await _session(policy_client, skills=[_SKILL])
    await _attach_policy(policy_client, session_id, "ask")
    observer = RecordingObserver()
    _observe(observer)
    event = {"type": "slash_command", "data": {"kind": "skill", "name": "review"}}

    asked = asyncio.create_task(_post(policy_client, session_id, event))
    try:
        await poll_until_async(
            lambda: asked.done() or pending_elicitations.snapshot_for(session_id)
        )
        [elicitation] = pending_elicitations.snapshot_for(session_id)
        approval = await _post(
            policy_client,
            session_id,
            {
                "type": "approval",
                "data": {"elicitation_id": elicitation["elicitation_id"], "action": "decline"},
            },
        )
        response = await asyncio.wait_for(asked, 10)
    finally:
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)

    assert approval.status_code == 202, approval.text
    assert response.status_code == 202, response.text
    assert response.json()["denied"] is True
    by_type = {a.body.type: a for a in observer.of(InputReceived)}
    assert len(observer.activities) == len(by_type) == 2
    _assert_input(
        by_type["slash_command"], session_id, event, outcome="denied", policy_verdict="deny"
    )
    approved = _assert_input(
        by_type["approval"],
        session_id,
        {"type": "approval"},
        outcome="accepted",
        policy_verdict=None,
    )
    assert approved.body.data["action"] == "decline"


async def test_a_slash_command_the_runner_takes_reports_accepted_with_the_passed_policy(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _session(client, skills=[_SKILL])
    observer = RecordingObserver()
    _observe(observer)
    event = {"type": "slash_command", "data": {"kind": "skill", "name": "review"}}

    def answer(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/skills/resolve"):
            skill = SkillSpec(**_SKILL)
            return httpx.Response(200, json={"meta_text": format_skill_meta_text(skill, "")})
        return None

    async with _runner(app, db_uri, session_id, answer):
        response = await _post(client, session_id, event)

    assert response.status_code == 202, response.text
    assert response.json()["queued"] is True
    (reported,) = observer.activities
    _assert_input(reported, session_id, event, outcome="accepted", policy_verdict="allow")


async def test_a_slash_command_with_no_agent_is_refused_before_any_outcome(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    observer = RecordingObserver()
    _observe(observer)

    async with _runner(app, db_uri, session_id):
        response = await _post(
            client, session_id, {"type": "slash_command", "data": {"kind": "skill", "name": "x"}}
        )

    assert response.status_code == 400, response.text
    assert observer.activities == []


@pytest.mark.parametrize("batched", [False, True], ids=["single", "batch"])
@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_an_interrupt_or_stop_reports_accepted_with_no_policy_step(
    client: httpx.AsyncClient, db_uri: str, event_type: str, batched: bool
) -> None:
    session_id = await _session(client)
    observer = RecordingObserver()
    _observe(observer)
    event = {"type": event_type, "data": {}}

    # A batch's entry reports the status the route answers with, as a single event does.
    response = await client.post(
        f"/v1/sessions/{session_id}/events", json=[event] if batched else event
    )

    assert response.status_code == 202, response.text
    (reported,) = observer.activities
    _assert_input(reported, session_id, event, outcome="accepted", policy_verdict=None)


async def test_an_input_reports_who_posted_it_not_the_actor_its_runner_names(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session_id = conversations.create_conversation().id
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in ("alice@example.com", "bob@example.com"):
        permissions.ensure_user(user)
        permissions.grant(user, session_id, LEVEL_EDIT)
    assert conversations.set_runner_id(session_id, token_bound_runner_id("runner-token"))
    observer = RecordingObserver()
    _observe(observer)

    # The runner bound to the session may name the actor; the report keeps the poster.
    response = await auth_client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "interrupt", "created_by": "bob@example.com", "data": {}},
        headers={
            "X-Forwarded-Email": "alice@example.com",
            RUNNER_TUNNEL_TOKEN_HEADER: "runner-token",
        },
    )

    assert response.status_code == 202, response.text
    (reported,) = observer.of(InputReceived)
    assert (reported.actor_id, reported.outcome) == ("alice@example.com", "accepted")


async def test_a_codex_side_chat_with_no_turn_reports_each_interrupt_and_stop_accepted(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """With no turn to stop, the first stop closes the side chat and a second finds it closed."""
    parent_id = await _session(client, _CODEX)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent_id, {"omnigent.wrapper": "codex-native-ui"})
    store.set_runner_id(parent_id, "runner_parent")
    started = await _post(
        client,
        parent_id,
        {
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread-side", "agent_nickname": "Side chat"},
        },
    )
    assert started.status_code == 202, started.text
    side_chat_id = started.json()["child_session_id"]
    observer = RecordingObserver()
    _observe(observer)
    events = [
        {"type": "interrupt", "data": {}},
        {"type": "stop_session", "data": {}},
        {"type": "stop_session", "data": {}},
    ]

    for event in events:
        response = await _post(client, side_chat_id, event)
        assert response.status_code == 202, response.text
        assert response.json() == {"queued": False}

    side_chat = store.get_conversation(side_chat_id)
    assert side_chat is not None
    assert side_chat.labels[CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE
    assert len(observer.activities) == len(events)
    for reported, event in zip(observer.activities, events, strict=True):
        _assert_input(reported, side_chat_id, event, outcome="accepted", policy_verdict=None)


async def test_a_native_message_with_no_runner_reports_persisted_as_failure(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    created = await create_test_agent(client)
    response = await client.post(
        "/v1/sessions",
        json={"agent_id": created["id"], "labels": {"omnigent.wrapper": "claude-code-native-ui"}},
    )
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    observer = RecordingObserver()
    _observe(observer)
    event = _message()

    response = await _post(client, session_id, event)

    assert response.status_code == 202, response.text
    assert response.json()["rejected"] is True
    (reported,) = observer.activities
    _assert_input(
        reported, session_id, event, outcome="persisted_as_failure", policy_verdict="allow"
    )


async def test_a_native_message_whose_terminal_fails_to_start_reports_rejected(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _session(client, _CODEX)
    observer = RecordingObserver()
    _observe(observer)
    event = _message()

    def answer(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/resources/terminals"):
            error = {"code": "native_terminal_start_failed", "message": "No codex CLI."}
            return httpx.Response(503, json={"error": error})
        return None

    async with _runner(app, db_uri, session_id, answer):
        response = await _post(client, session_id, event)

    assert response.status_code == 202, response.text
    assert response.json()["rejected"] is True
    (reported,) = observer.activities
    _assert_input(reported, session_id, event, outcome="rejected", policy_verdict="allow")


async def test_with_the_default_an_input_runs_the_statements_it_runs_observed(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    sessions = [await _session(client) for _ in range(3)]
    # Warm per-process caches first, so the two measured inputs match.
    assert (await _post(client, sessions[0], {"type": "interrupt"})).status_code == 202

    await _settle_live_state()
    with recorded_statements(db_uri, own_work_only=True) as default, no_report_built():
        assert (await _post(client, sessions[1], {"type": "interrupt"})).status_code == 202
        await _settle_live_state()
    observer = RecordingObserver()
    _observe(observer)
    with recorded_statements(db_uri, own_work_only=True) as observed:
        assert (await _post(client, sessions[2], {"type": "interrupt"})).status_code == 202
        await _settle_live_state()

    assert len(observer.of(InputReceived)) == 1
    assert default
    assert Counter(observed) == Counter(default)


# -- session statuses ---------------------------------------------------------------


async def test_a_status_reports_what_the_route_has_in_hand(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    session_id = await _session(client, _CODEX)
    observer = RecordingObserver()
    _observe(observer)
    event = _status("idle", response_id="resp_1", turn_completed=True, turn_outcome="completed")

    response = await _post(client, session_id, event)

    assert response.status_code == 202, response.text
    (reported,) = observer.activities
    assert isinstance(reported, SessionStatusReported)
    assert (reported.session_id, reported.http_status) == (session_id, None)
    assert reported.conversation.id == session_id
    assert (reported.status, reported.response_id, reported.error) == ("idle", "resp_1", None)
    assert reported.data["turn_outcome"] == "completed"
    assert reported.data["turn_completed"] is True
    assert reported.agent_store is app.state.agent_store
    # No trigger or recovery needs the harness, so the route didn't resolve it.
    assert (reported.harness, reported.harness_resolved) == (None, False)


async def test_a_status_reports_the_harness_the_route_resolved(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _session(client, _CODEX)
    observer = RecordingObserver()
    _observe(observer)

    with _triggers_on(db_uri):
        response = await _post(
            client, session_id, _status("idle", response_id="resp_1", turn_completed=True)
        )

    assert response.status_code == 202, response.text
    (reported,) = observer.of(SessionStatusReported)
    assert (reported.harness, reported.harness_resolved) == ("codex-native", True)


async def test_a_failed_status_reports_its_error(client: httpx.AsyncClient) -> None:
    session_id = await _session(client, _OPENCODE)
    observer = RecordingObserver()
    _observe(observer)

    response = await _post(
        client, session_id, _status("failed", response_id="resp_1", output="It broke.")
    )

    assert response.status_code == 202, response.text
    (reported,) = observer.of(SessionStatusReported)
    assert reported.status == "failed"
    assert reported.error is not None
    assert reported.error.code == "native_turn_error"


async def test_each_status_reports_once_in_order(client: httpx.AsyncClient) -> None:
    session_id = await _session(client, _CODEX)
    observer = RecordingObserver()
    _observe(observer)
    events = [
        _status("running", response_id="resp_1"),
        _status("idle", response_id="resp_1", turn_completed=True),
        _status("running", response_id="resp_2"),
        _status("failed", response_id="resp_2"),
    ]

    for event in events:
        assert (await _post(client, session_id, event)).status_code == 202

    assert [(a.status, a.response_id) for a in observer.of(SessionStatusReported)] == [
        ("running", "resp_1"),
        ("idle", "resp_1"),
        ("running", "resp_2"),
        ("failed", "resp_2"),
    ]


# The route lets a cancel through. The app answers a cancel that escaped its route with 499.
_CANCELLED_REQUEST = 499


async def test_an_observer_cancelled_leaves_the_route(client: httpx.AsyncClient) -> None:
    session_id = await _session(client, _CODEX)
    _observe(_Raising(asyncio.CancelledError()))

    response = await _post(client, session_id, _status("failed", response_id="resp_1"))

    assert response.status_code == _CANCELLED_REQUEST, response.text


async def test_a_native_sub_agent_status_returns_to_its_parent_as_it_does_unobserved(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    created = await create_test_agent(client, executor=_CODEX)
    store = SqlAlchemyConversationStore(db_uri)
    edge = _status("idle", response_id="resp_1", turn_completed=True, turn_outcome="completed")

    async def returned_edges(observer: RecordingObserver | None) -> list[tuple[str, Any]]:
        parent_id = await create_session_for_agent(client, created["id"])
        child = store.create_conversation(
            kind="sub_agent", parent_conversation_id=parent_id, agent_id=created["id"]
        )
        _observe(observer)
        async with _runner(app, db_uri, child.id):
            assert (await _post(client, child.id, edge)).status_code == 202
        return [
            (row.data.event_type, row.data.resource.get("status"))
            for row in store.list_items(parent_id).data
            if isinstance(row.data, ResourceEventData) and row.data.resource_id == child.id
        ]

    unobserved = await returned_edges(None)
    observer = RecordingObserver()
    observed = await returned_edges(observer)

    assert unobserved == [("session.subagent.returned", "completed")]
    assert observed == unobserved
    (reported,) = observer.of(SessionStatusReported)
    assert reported.conversation.kind == "sub_agent"


# Statement budget for a no-observer status post, for each edge below.
_STATUS_STATEMENT_BUDGET = {"failed": 26, "turn-completed": 26}


@pytest.mark.parametrize(
    "edge",
    [
        pytest.param(_status("failed", response_id="resp_1"), id="failed"),
        pytest.param(
            _status("idle", response_id="resp_1", turn_completed=True), id="turn-completed"
        ),
    ],
)
async def test_a_status_runs_its_statement_budget_with_and_without_an_observer(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    request: pytest.FixtureRequest,
    edge: dict[str, Any],
) -> None:
    """No observer: the statement budget. An observer runs the same."""
    assert getattr(app.state, "host_session_recoverer", None) is None
    assert not session_triggers.enabled()
    sessions = [await _session(client, _CODEX) for _ in range(3)]
    # Warm per-process caches first, so the measured edges match.
    assert (await _post(client, sessions[0], edge)).status_code == 202
    await _settle_live_state()

    with recorded_statements(db_uri, own_work_only=True) as default, no_report_built():
        assert (await _post(client, sessions[1], edge)).status_code == 202
        await _settle_live_state()
    observer = RecordingObserver()
    _observe(observer)
    with recorded_statements(db_uri, own_work_only=True) as observed:
        assert (await _post(client, sessions[2], edge)).status_code == 202
        await _settle_live_state()

    assert len(default) == _STATUS_STATEMENT_BUDGET[request.node.callspec.id], default
    assert Counter(observed) == Counter(default)
    assert len(observer.of(SessionStatusReported)) == 1
