"""Activity reports from the session events route: inputs and native turn ends.

An input is reported once its outcome is known. A native harness's status that
proves the turn's outcome reports the turn's end, once the observer says it takes
it. With the do-nothing default, the route builds no report and resolves no
harness for one, so it runs the statements it always ran.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import ResourceEventData
from omnigent.policies.registry import load_registry
from omnigent.runtime import pending_elicitations
from omnigent.server import activity_reporting, session_live_state
from omnigent.server.activity_reporting import (
    InputReceived,
    ServerActivity,
    SessionFacts,
    TurnEnded,
)
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import routes_events
from omnigent.server.scheduled import session_triggers
from omnigent.spec.types import SkillSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.tools.builtins.load_skill import format_skill_meta_text
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server._activity_capture import RecordingObserver, SelectiveObserver, TakesCall
from tests.server.helpers import (
    create_session_for_agent,
    create_test_agent,
    register_test_runner,
)

_CODEX = {"type": "omnigent", "config": {"harness": "codex-native"}}
_OPENCODE = {"type": "omnigent", "config": {"harness": "opencode-native"}}
_SKILL = {"name": "review", "description": "Review the change.", "content": "Look hard."}


def _observe(observer: object) -> None:
    """Install *observer* the way an embedding application does, after the app is built.

    ``create_app`` installs its own observer, the default for the shared app
    fixtures, so an observer installed before the app would be replaced.
    """
    activity_reporting.install_server_activity_observer(observer)  # type: ignore[arg-type]


def _takes_everything(_call: TakesCall) -> bool:
    return True


def _declines_status_turn_ends(call: TakesCall) -> bool:
    return not (call.activity_type is TurnEnded and call.observed_at == "status")


def _facts(db_uri: str, session_id: str) -> SessionFacts:
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    return SessionFacts.of(conv)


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
def harness_resolves(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sessions whose native harness the route resolved, in order. The resolve still runs."""
    resolves: list[str] = []
    resolve = routes_events._native_pane_harness

    def spy(conv: Any, **kwargs: Any) -> str | None:
        resolves.append(conv.id)
        return resolve(conv, **kwargs)

    monkeypatch.setattr(routes_events, "_native_pane_harness", spy)
    return resolves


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


def _input(
    db_uri: str,
    session_id: str,
    event: dict[str, Any],
    *,
    outcome: str,
    policy_verdict: str | None,
    **fields: Any,
) -> InputReceived:
    data = event.get("data", {})
    role = data.get("role") if event["type"] == "message" else None
    return InputReceived(
        session_id=session_id,
        http_status=202,
        actor_id=None,
        outcome=outcome,
        session=_facts(db_uri, session_id),
        event_type=event["type"],
        role=role,
        policy_verdict=policy_verdict,
        input_bytes=len(json.dumps(data)),
        **fields,
    )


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
    assert observer.of(InputReceived) == [
        _input(
            db_uri,
            session_id,
            event,
            outcome="accepted",
            policy_verdict=policy_verdict,
            message_origin=event["data"].get("origin"),
        )
    ]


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
    assert observer.activities == [
        _input(
            db_uri,
            session_id,
            event,
            outcome="denied",
            policy_verdict="deny",
            model_override_present=True,
            client_tool_count=1,
            attachment_count=2,
            has_image=True,
        )
    ]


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
    assert observer.activities == [
        _input(db_uri, session_id, event, outcome="denied", policy_verdict="deny")
    ]


async def test_an_asked_slash_command_reports_the_verdict_and_its_approval_reports_nothing(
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
    assert observer.activities == [
        _input(db_uri, session_id, event, outcome="denied", policy_verdict="deny")
    ]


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
    assert observer.activities == [
        _input(db_uri, session_id, event, outcome="accepted", policy_verdict="allow")
    ]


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


@pytest.mark.parametrize("event_type", ["interrupt", "stop_session"])
async def test_an_interrupt_or_stop_reports_accepted_with_no_policy_step(
    client: httpx.AsyncClient, db_uri: str, event_type: str
) -> None:
    session_id = await _session(client)
    observer = RecordingObserver()
    _observe(observer)
    event = {"type": event_type, "data": {}}

    response = await _post(client, session_id, event)

    assert response.status_code == 202, response.text
    assert observer.activities == [
        _input(db_uri, session_id, event, outcome="accepted", policy_verdict=None)
    ]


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
    assert observer.activities == [
        _input(db_uri, session_id, event, outcome="persisted_as_failure", policy_verdict="allow")
    ]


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
    assert observer.activities == [
        _input(db_uri, session_id, event, outcome="rejected", policy_verdict="allow")
    ]


async def test_an_observer_that_raises_never_fails_an_input(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    class Failing:
        def handle(self, activity: ServerActivity) -> None:
            raise RuntimeError(f"observer down on {activity.name}")

    session_id = await _session(client)
    _observe(Failing())

    with caplog.at_level(logging.WARNING):
        response = await _post(client, session_id, {"type": "interrupt"})

    assert response.status_code == 202, response.text
    assert "observer down on omnigent.session.input_received" in caplog.text


async def test_with_the_default_an_input_runs_the_statements_it_runs_observed(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    sessions = [await _session(client) for _ in range(3)]
    # Warm per-process caches first, so the two measured inputs match.
    assert (await _post(client, sessions[0], {"type": "interrupt"})).status_code == 202

    await _settle_live_state()
    with recorded_statements(db_uri, own_work_only=True) as default:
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


# -- native turn ends ---------------------------------------------------------------


_PROVED_EDGES = [
    pytest.param("idle", {"turn_outcome": "completed"}, "response.completed", id="completed"),
    pytest.param("running", {"turn_outcome": "failed"}, "response.failed", id="failed-on-running"),
    pytest.param("idle", {"turn_outcome": "cancelled"}, "response.cancelled", id="cancelled"),
    pytest.param("failed", {}, "response.failed", id="failed"),
    pytest.param("idle", {"turn_completed": True}, "response.completed", id="turn-completed"),
]


@pytest.mark.parametrize(("status", "data", "terminal_event"), _PROVED_EDGES)
async def test_a_native_status_that_proves_the_turn_reports_its_end(
    client: httpx.AsyncClient,
    db_uri: str,
    harness_resolves: list[str],
    status: str,
    data: dict[str, Any],
    terminal_event: str,
) -> None:
    """An observer without ``takes`` takes the status turn end: one resolve, one report."""
    session_id = await _session(client, _CODEX)
    observer = RecordingObserver()
    _observe(observer)

    response = await _post(client, session_id, _status(status, response_id="resp_1", **data))

    assert response.status_code == 202, response.text
    assert harness_resolves == [session_id]
    assert observer.of(TurnEnded) == [
        TurnEnded(
            session_id=session_id,
            http_status=None,
            response_id="resp_1",
            terminal_event=terminal_event,
            observed_at="status",
            session=_facts(db_uri, session_id),
            harness="codex-native",
            status=status,
            turn_outcome=data.get("turn_outcome"),
            turn_completed=data.get("turn_completed", False),
        )
    ]


async def test_a_failed_native_status_reports_its_error_code(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _session(client, _OPENCODE)
    observer = RecordingObserver()
    _observe(observer)

    response = await _post(
        client, session_id, _status("failed", response_id="resp_1", output="It broke.")
    )

    assert response.status_code == 202, response.text
    [turn_end] = observer.of(TurnEnded)
    assert turn_end.error_code == "native_turn_error"
    assert (turn_end.terminal_event, turn_end.harness) == ("response.failed", "opencode-native")


@pytest.mark.parametrize(
    ("status", "data"),
    [
        pytest.param("idle", {"response_id": "resp_1"}, id="idle-without-turn-completed"),
        pytest.param("running", {"response_id": "resp_1"}, id="running"),
        pytest.param(
            "idle", {"response_id": "resp_1", "turn_outcome": "paused"}, id="unknown-outcome"
        ),
        pytest.param("idle", {"turn_completed": True}, id="no-response-id"),
        pytest.param("failed", {"response_id": ""}, id="empty-response-id"),
    ],
)
async def test_a_native_status_that_proves_no_turn_end_is_neither_asked_nor_reported(
    client: httpx.AsyncClient,
    harness_resolves: list[str],
    status: str,
    data: dict[str, Any],
) -> None:
    session_id = await _session(client, _CODEX)
    observer = SelectiveObserver(_takes_everything)
    _observe(observer)

    response = await _post(client, session_id, _status(status, **data))

    assert response.status_code == 202, response.text
    assert observer.takes_calls == []
    assert harness_resolves == []
    assert observer.activities == []


async def test_takes_is_asked_once_for_each_proved_status_turn_end(
    client: httpx.AsyncClient, harness_resolves: list[str]
) -> None:
    session_id = await _session(client, _CODEX)
    observer = SelectiveObserver(_takes_everything)
    _observe(observer)

    for event in (
        _status("running", response_id="resp_1"),
        _status("idle", response_id="resp_1", turn_completed=True),
        _status("running", response_id="resp_2"),
        _status("failed", response_id="resp_2"),
    ):
        assert (await _post(client, session_id, event)).status_code == 202

    assert observer.takes_calls == [TakesCall(TurnEnded, "status"), TakesCall(TurnEnded, "status")]
    assert harness_resolves == [session_id, session_id]
    assert [(a.response_id, a.terminal_event) for a in observer.of(TurnEnded)] == [
        ("resp_1", "response.completed"),
        ("resp_2", "response.failed"),
    ]


async def test_a_non_native_status_turn_end_is_resolved_but_not_reported(
    client: httpx.AsyncClient, harness_resolves: list[str]
) -> None:
    session_id = await _session(client)
    observer = RecordingObserver()
    _observe(observer)

    response = await _post(
        client, session_id, _status("idle", response_id="resp_1", turn_completed=True)
    )

    assert response.status_code == 202, response.text
    assert harness_resolves == [session_id]
    assert observer.activities == []


@pytest.mark.parametrize("harness_resolved", [False, True], ids=["unresolved", "resolved"])
async def test_an_observer_that_declines_status_turn_ends_gets_no_resolve_and_no_report(
    client: httpx.AsyncClient,
    db_uri: str,
    harness_resolves: list[str],
    harness_resolved: bool,
) -> None:
    session_id = await _session(client, _CODEX)
    observer = SelectiveObserver(_declines_status_turn_ends)
    _observe(observer)

    with _triggers_on(db_uri) if harness_resolved else contextlib.nullcontext():
        response = await _post(
            client, session_id, _status("idle", response_id="resp_1", turn_completed=True)
        )

    assert response.status_code == 202, response.text
    assert observer.takes_calls == [TakesCall(TurnEnded, "status")]
    # Only an idle status that a trigger or recovery needs resolves the harness, as before.
    assert harness_resolves == ([session_id] if harness_resolved else [])
    assert observer.activities == []


async def test_a_takes_that_raises_counts_as_declined(
    client: httpx.AsyncClient,
    harness_resolves: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    def takes(_call: TakesCall) -> bool:
        raise RuntimeError("takes down")

    session_id = await _session(client, _CODEX)
    observer = SelectiveObserver(takes)
    _observe(observer)

    with caplog.at_level(logging.WARNING):
        response = await _post(client, session_id, _status("failed", response_id="resp_1"))

    assert response.status_code == 202, response.text
    assert len(observer.takes_calls) == 1
    assert caplog.text.count("takes failed for") == 1
    assert harness_resolves == []
    assert observer.activities == []


# The route lets a cancel through. The app answers a cancel that escaped its route with 499.
_CANCELLED_REQUEST = 499


async def test_a_takes_cancelled_leaves_the_route(
    client: httpx.AsyncClient, harness_resolves: list[str]
) -> None:
    def takes(_call: TakesCall) -> bool:
        raise asyncio.CancelledError

    session_id = await _session(client, _CODEX)
    observer = SelectiveObserver(takes)
    _observe(observer)

    response = await _post(client, session_id, _status("failed", response_id="resp_1"))

    assert response.status_code == _CANCELLED_REQUEST, response.text
    assert len(observer.takes_calls) == 1
    assert harness_resolves == []
    assert observer.activities == []


async def test_a_resolve_cancelled_leaves_the_route_before_any_report(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cancelled(_conv: Any, **_kwargs: Any) -> str | None:
        raise asyncio.CancelledError

    session_id = await _session(client, _CODEX)
    monkeypatch.setattr(routes_events, "_native_pane_harness", cancelled)
    observer = SelectiveObserver(_takes_everything)
    _observe(observer)

    response = await _post(client, session_id, _status("failed", response_id="resp_1"))

    assert response.status_code == _CANCELLED_REQUEST, response.text
    assert observer.takes_calls == [TakesCall(TurnEnded, "status")]
    assert observer.activities == []


async def test_a_resolve_that_fails_is_logged_and_reports_nothing(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fails(_conv: Any, **_kwargs: Any) -> str | None:
        raise RuntimeError("agent store down")

    session_id = await _session(client, _CODEX)
    monkeypatch.setattr(routes_events, "_native_pane_harness", fails)
    observer = SelectiveObserver(_takes_everything)
    _observe(observer)

    with caplog.at_level(logging.WARNING):
        response = await _post(client, session_id, _status("failed", response_id="resp_1"))

    assert response.status_code == 202, response.text
    assert f"Couldn't resolve the harness of {session_id} for its turn end" in caplog.text
    assert observer.activities == []


async def test_a_native_sub_agent_turn_end_resolves_its_harness_once(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, harness_resolves: list[str]
) -> None:
    """The sub-agent block reuses the resolve, so its outcome is the one it records unobserved."""
    created = await create_test_agent(client, executor=_CODEX)
    store = SqlAlchemyConversationStore(db_uri)
    edge = _status("idle", response_id="resp_1", turn_completed=True, turn_outcome="completed")

    async def returned_edges(observer: SelectiveObserver | None) -> list[tuple[str, Any]]:
        parent_id = await create_session_for_agent(client, created["id"])
        child = store.create_conversation(
            kind="sub_agent", parent_conversation_id=parent_id, agent_id=created["id"]
        )
        _observe(observer)
        harness_resolves.clear()
        async with _runner(app, db_uri, child.id):
            assert (await _post(client, child.id, edge)).status_code == 202
        assert harness_resolves == [child.id]
        return [
            (row.data.event_type, row.data.resource.get("status"))
            for row in store.list_items(parent_id).data
            if isinstance(row.data, ResourceEventData) and row.data.resource_id == child.id
        ]

    unobserved = await returned_edges(None)
    observer = SelectiveObserver(_takes_everything)
    observed = await returned_edges(observer)

    assert unobserved == [("session.subagent.returned", "completed")]
    assert observed == unobserved
    [turn_end] = observer.of(TurnEnded)
    assert (turn_end.harness, turn_end.session.kind) == ("codex-native", "sub_agent")


# Measured on main, before the status route reported turn ends, for each edge below.
_MAIN_STATUS_STATEMENTS = {"failed": 26, "turn-completed": 26}


@pytest.mark.parametrize(
    "edge",
    [
        pytest.param(_status("failed", response_id="resp_1"), id="failed"),
        pytest.param(
            _status("idle", response_id="resp_1", turn_completed=True), id="turn-completed"
        ),
    ],
)
async def test_with_the_default_a_status_turn_end_runs_mains_statements(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    harness_resolves: list[str],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    edge: dict[str, Any],
) -> None:
    """No observer: no resolve, no report, and main's statements. A declining one runs the same."""
    assert getattr(app.state, "host_session_recoverer", None) is None
    assert not session_triggers.enabled()
    reported: list[ServerActivity] = []
    report = routes_events.report_server_activity

    def spy(activity: ServerActivity) -> None:
        reported.append(activity)
        report(activity)

    monkeypatch.setattr(routes_events, "report_server_activity", spy)
    sessions = [await _session(client, _CODEX) for _ in range(3)]
    # Warm per-process caches first, so the measured edges match.
    assert (await _post(client, sessions[0], edge)).status_code == 202
    await _settle_live_state()
    harness_resolves.clear()

    with recorded_statements(db_uri, own_work_only=True) as default:
        assert (await _post(client, sessions[1], edge)).status_code == 202
        await _settle_live_state()
    assert harness_resolves == []
    assert reported == []
    _observe(SelectiveObserver(_declines_status_turn_ends))
    with recorded_statements(db_uri, own_work_only=True) as declined:
        assert (await _post(client, sessions[2], edge)).status_code == 202
        await _settle_live_state()

    assert len(default) == _MAIN_STATUS_STATEMENTS[request.node.callspec.id], default
    assert Counter(declined) == Counter(default)
    assert harness_resolves == []
    assert reported == []
