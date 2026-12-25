"""Activity logs from the server's routes, with a row for each place that logs.

Each operation logs once it ends, to the observer an embedding application
passes, with the session it concerns, the status the route answers with and the
decisions it made. A refused or failed operation logs the error it raised.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.policies.registry import load_registry
from omnigent.runtime import get_runner_client, pending_elicitations, set_runner_client
from omnigent.server.activity_logging import ActivityLog
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.routes.sessions import routes_core
from omnigent.server.scheduled import session_triggers
from omnigent.server.sharing_settings import DefaultPublicSessions
from omnigent.spec.types import SkillSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.session_journal_store import SessionJournalStore
from omnigent.tools.builtins.load_skill import format_skill_meta_text
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests._helpers.polling import poll_until_async
from tests.server.helpers import (
    RecordingObserver,
    build_agent_bundle,
    create_session_for_agent,
    create_test_agent,
    observe_activity,
    register_test_runner,
)
from tests.server.integration._session_continuation import (
    LiveRunner,
    continue_session,
    create_placed_session,
)
from tests.server.integration._session_continuation import (
    live_runner as live_runner,
)
from tests.server.routes.test_factory_identity_sessions import (
    HEADERS,
    PROJECT_AGENT_ID,
    _project_with_identity,
    _start,
)
from tests.server.routes.test_factory_identity_sessions import (
    client_for as client_for,
)
from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient
from tests.server.test_factory_tools import restart_case as restart_case

_CLAUDE_SDK = {"type": "omnigent", "config": {"harness": "claude-sdk"}}
_CODEX = {"type": "omnigent", "config": {"harness": "codex-native"}}
_OPENCODE = {"type": "omnigent", "config": {"harness": "opencode-native"}}
_ALICE = "alice@example.com"
_BOB = "bob@example.com"
_AS_ALICE = {"X-Forwarded-Email": _ALICE}
_RUNNER_ID = "runner_activity"
# The server config's sandbox section, with one provider.
_SANDBOXES = {
    "server_url": "https://managed-test.example.com",
    "providers": [{"provider": "daytona"}],
}
_SKILL = {"name": "review", "description": "Review the change.", "content": "Look hard."}
_SKILL_COMMAND = {"type": "slash_command", "data": {"kind": "skill", "name": "review"}}
_SHELL_RESULT = {
    "object": "session.environment.shell_result",
    "stdout": "hello\n",
    "stderr": "",
    "exit_code": 0,
    "timed_out": False,
    "cwd": "/workspace",
}

# Drives one operation on an app, its client and their database; returns the observer
# that saw it and the session the operation's log must name.
_Run = Callable[[FastAPI, httpx.AsyncClient, str], Awaitable[tuple[RecordingObserver, str | None]]]
# As a _Run, and also returns the response the operation answered with.
_AnsweredRun = Callable[
    [FastAPI, httpx.AsyncClient, str],
    Awaitable[tuple[RecordingObserver, str | None, httpx.Response]],
]


def _logged(
    observer: RecordingObserver,
    name: str,
    session_id: str | None,
    status: int | None,
    attributes: dict[str, Any],
) -> ActivityLog:
    """Check *observer* saw one *name* log as given, and return it.

    A log with an error status must carry the error it logs.
    """
    (activity,) = observer.named(name)
    assert (activity.session_id, activity.http_status, activity.attributes) == (
        session_id,
        status,
        attributes,
    )
    assert (activity.error is not None) is (status is not None and status >= 400), activity.error
    return activity


def _message() -> dict[str, Any]:
    return {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    }


async def _post(client: httpx.AsyncClient, session_id: str, event: Any) -> httpx.Response:
    return await client.post(f"/v1/sessions/{session_id}/events", json=event)


async def _session(
    client: httpx.AsyncClient, executor: dict[str, Any] | None = None, **agent: Any
) -> str:
    created = await create_test_agent(client, executor=executor, **agent)
    return await create_session_for_agent(client, created["id"])


class _Heartbeats(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"type":"session.heartbeat"}\n\n'
        await asyncio.Future()


@contextlib.asynccontextmanager
async def _runner(
    app: FastAPI,
    db_uri: str,
    session_id: str | None,
    answer: Callable[[httpx.Request], httpx.Response | None] | None = None,
) -> AsyncIterator[None]:
    """Bind *session_id* to an in-process runner that takes what it's sent, and make it
    the runner the server reaches a session's resources through.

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
        if session_id is not None:
            assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
        resource_runner = get_runner_client()
        set_runner_client(runner)
        try:
            yield
        finally:
            set_runner_client(resource_runner)
            relays = {
                sid: relay.task
                for sid, relay in orchestration._runner_relay_tasks.items()
                if relay.runner_id == _RUNNER_ID
            }
            orchestration._cancel_runner_relays(list(relays))
            await asyncio.gather(*relays.values(), return_exceptions=True)
            app.state.runner_router._clients.pop(_RUNNER_ID, None)
            app.state.tunnel_registry.deregister(_RUNNER_ID)


# -- the shared app ---------------------------------------------------------------------


async def _create(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, **create: Any
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    agent = await create_test_agent(client)
    observer = observe_activity()
    response = await client.post("/v1/sessions", json={"agent_id": agent["id"], **create})
    return observer, response.json().get("id"), response


async def _bundled_create(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, bundle: bytes | None = None
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    if bundle is None:
        bundle = build_agent_bundle("activity-agent", executor=_CLAUDE_SDK)
    observer = observe_activity()
    response = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({})},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    return observer, response.json().get("session_id"), response


async def _update(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    patch: dict[str, Any] | None = None,
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    session_id = await _session(client)
    observer = observe_activity()
    response = await client.patch(
        f"/v1/sessions/{session_id}", json=patch or {"model_override": "gpt-5.6-sol"}
    )
    assert response.json().get("id") == session_id, response.text
    return observer, session_id, response


async def _update_the_runner_refuses_in_part(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    """The runner takes the model change, then refuses the Plan mode the same PATCH asks for."""

    def answer(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/events") and b"plan_mode_change" in request.content:
            return httpx.Response(503, json={"error": "codex_native_settings_update_failed"})
        return httpx.Response(200, json={"queued": True})

    agent = await create_test_agent(client)
    labels = {"omnigent.ui": "terminal", "omnigent.wrapper": "codex-native-ui"}
    async with _runner(app, db_uri, None, answer):
        created = await client.post(
            "/v1/sessions", json={"agent_id": agent["id"], "labels": labels}
        )
        session_id = created.json()["id"]
        observer = observe_activity()
        response = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"model_override": "gpt-5.6-sol", "collaboration_mode": "plan"},
        )
    return observer, session_id, response


async def _fork(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        client, store, host=False, runner_id=None, executor=_CLAUDE_SDK
    )
    observer = observe_activity()
    response = await client.post(
        f"/v1/sessions/{source_id}/fork", json={"up_to_response_id": "resp_1"}
    )
    return observer, response.json().get("id"), response


async def _upload(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    session_id = await _session(client)
    observer = observe_activity()
    response = await client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": ("notes.txt", b"data", "text/plain")},
    )
    assert response.json().get("session_id") == session_id, response.text
    return observer, session_id, response


async def _shell(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, runner_status: int = 200
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response | None:
        if not request.url.path.endswith("/shell"):
            return None
        if runner_status >= 400:
            return httpx.Response(runner_status, json={"error": {"message": "refused"}})
        return httpx.Response(200, json=_SHELL_RESULT)

    session_id = await _session(client)
    observer = observe_activity()
    async with _runner(app, db_uri, session_id, answer):
        response = await client.post(
            f"/v1/sessions/{session_id}/resources/environments/default/shell",
            json={"command": "echo hello"},
        )
    return observer, session_id, response


async def _message_the_runner_takes(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    session_id = await _session(client)
    observer = observe_activity()
    async with _runner(app, db_uri, session_id):
        response = await _post(client, session_id, _message())
    return observer, session_id, response


async def _control(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    event_type: str = "interrupt",
    batched: bool = False,
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    session_id = await _session(client)
    observer = observe_activity()
    event = {"type": event_type, "data": {}}
    # A batch's entry logs the status the route answers with, as a single event does.
    response = await _post(client, session_id, [event] if batched else event)
    return observer, session_id, response


async def _transcript_items_in_a_batch(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    session_id = await _session(client)
    observer = observe_activity()
    item_data = {
        "role": "assistant",
        "content": [{"type": "output_text", "text": "Done."}],
        "agent": "test-agent",
    }
    item = {
        "type": "external_conversation_item",
        "data": {"item_type": "message", "item_data": item_data, "response_id": "resp_1"},
    }
    # A run of transcript items is stored in one call, and each logs once the run is stored.
    response = await _post(client, session_id, [item])
    assert response.status_code == 202, response.text
    (logged,) = observer.logs
    assert logged.body.data == item["data"]
    assert logged.conversation is not None and logged.conversation.id == session_id
    return observer, session_id, response


async def _side_chat_control(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, event_type: str, closed: bool = False
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    """A control event on a codex side chat with no turn; *closed* stops it first."""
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
    side_chat_id = started.json()["child_session_id"]
    if closed:
        assert (await _post(client, side_chat_id, {"type": "stop_session", "data": {}})).is_success
        side_chat = store.get_conversation(side_chat_id)
        assert side_chat is not None and side_chat.labels[CLOSED_LABEL_KEY] == CLOSED_LABEL_VALUE
    observer = observe_activity()
    response = await _post(client, side_chat_id, {"type": event_type, "data": {}})
    assert response.json() == {"queued": False}
    return observer, side_chat_id, response


def _resolve_the_skill(request: httpx.Request) -> httpx.Response | None:
    if request.url.path.endswith("/skills/resolve"):
        skill = SkillSpec(**_SKILL)
        return httpx.Response(200, json={"meta_text": format_skill_meta_text(skill, "")})
    return None


async def _skill_command_the_runner_takes(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    session_id = await _session(client, skills=[_SKILL])
    observer = observe_activity()
    async with _runner(app, db_uri, session_id, _resolve_the_skill):
        response = await _post(client, session_id, _SKILL_COMMAND)
    return observer, session_id, response


async def _message_whose_terminal_fails_to_start(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/resources/terminals"):
            error = {"code": "native_terminal_start_failed", "message": "No codex CLI."}
            return httpx.Response(503, json={"error": error})
        return None

    session_id = await _session(client, _CODEX)
    observer = observe_activity()
    async with _runner(app, db_uri, session_id, answer):
        response = await _post(client, session_id, _message())
    return observer, session_id, response


async def _native_message_with_no_runner(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "labels": {"omnigent.wrapper": "claude-code-native-ui"}},
    )
    session_id = created.json()["id"]
    observer = observe_activity()
    response = await _post(client, session_id, _message())
    return observer, session_id, response


async def _slash_command_with_no_agent(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> tuple[RecordingObserver, str | None, httpx.Response]:
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    observer = observe_activity()
    async with _runner(app, db_uri, session_id):
        response = await _post(
            client, session_id, {"type": "slash_command", "data": {"kind": "skill", "name": "x"}}
        )
    return observer, session_id, response


_ACCEPTED = {"outcome": "accepted"}
_ALLOWED = {"policy_verdict": "allow"}
_MODEL_SET = {"model": "gpt-5.6-sol", "clear_model": False, "deferred": False}
_FILE = {"size": 4, "content_type": "text/plain"}


@pytest.mark.parametrize(
    ("run", "name", "status", "attributes"),
    [
        pytest.param(_create, "session.created", 201, {}, id="create"),
        pytest.param(
            functools.partial(_create, host_id="no-such-host"),
            "session.created",
            400,
            {},
            id="create-refused",
        ),
        pytest.param(_bundled_create, "session.created", 201, {"bundled": True}, id="bundled"),
        pytest.param(
            functools.partial(_bundled_create, bundle=b"not a bundle"),
            "session.created",
            400,
            {"bundled": True},
            id="bundled-refused",
        ),
        pytest.param(_update, "session.updated", 200, _MODEL_SET, id="update"),
        pytest.param(
            functools.partial(_update, patch={"model_override": "default"}),
            "session.updated",
            200,
            {"model": None, "clear_model": True, "deferred": False},
            id="update-clear-model",
        ),
        pytest.param(
            functools.partial(_update, patch={"title": "Renamed"}),
            "session.updated",
            200,
            {},
            id="update-no-model",
        ),
        pytest.param(
            _update_the_runner_refuses_in_part,
            "session.updated",
            503,
            _MODEL_SET,
            id="update-refused",
        ),
        pytest.param(_fork, "session.forked", 201, {}, id="fork"),
        pytest.param(_upload, "file.uploaded", 201, _FILE, id="upload"),
        pytest.param(_shell, "shell.run", 200, {"environment_id": "default"}, id="shell"),
        pytest.param(
            functools.partial(_shell, runner_status=409),
            "shell.run",
            409,
            {"environment_id": "default"},
            id="shell-refused",
        ),
        pytest.param(
            _message_the_runner_takes,
            "session.input",
            202,
            {**_ACCEPTED, **_ALLOWED},
            id="input",
        ),
        pytest.param(
            _skill_command_the_runner_takes,
            "session.input",
            202,
            {**_ACCEPTED, **_ALLOWED},
            id="input-skill",
        ),
        pytest.param(_control, "session.input", 202, _ACCEPTED, id="input-interrupt"),
        pytest.param(
            functools.partial(_control, event_type="stop_session"),
            "session.input",
            202,
            _ACCEPTED,
            id="input-stop",
        ),
        pytest.param(
            functools.partial(_control, batched=True),
            "session.input",
            202,
            _ACCEPTED,
            id="input-batch",
        ),
        pytest.param(
            _transcript_items_in_a_batch, "session.input", 202, {}, id="input-transcript-batch"
        ),
        pytest.param(
            functools.partial(_side_chat_control, event_type="interrupt"),
            "session.input",
            202,
            _ACCEPTED,
            id="input-side-chat",
        ),
        pytest.param(
            functools.partial(_side_chat_control, event_type="stop_session", closed=True),
            "session.input",
            202,
            _ACCEPTED,
            id="input-closed-side-chat",
        ),
        pytest.param(
            _message_whose_terminal_fails_to_start,
            "session.input",
            202,
            {"outcome": "rejected", **_ALLOWED},
            id="input-rejected",
        ),
        pytest.param(
            _native_message_with_no_runner,
            "session.input",
            202,
            {"outcome": "persisted_as_failure", **_ALLOWED},
            id="input-failed-turn",
        ),
        pytest.param(_slash_command_with_no_agent, "session.input", 400, {}, id="input-refused"),
    ],
)
async def test_an_operation_logs_once_it_ends(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    run: _AnsweredRun,
    name: str,
    status: int | None,
    attributes: dict[str, Any],
) -> None:
    observer, session_id, response = await run(app, client, db_uri)

    activity = _logged(observer, name, session_id, status, attributes)
    assert activity.request is not None
    assert response.status_code == activity.http_status, response.text


def _status(status: str, response_id: str, **data: Any) -> dict[str, Any]:
    return {
        "type": "external_session_status",
        "data": {"status": status, "response_id": response_id, **data},
    }


def _logged_status(status: str, response_id: str, **logged: Any) -> dict[str, Any]:
    return {
        "status": status,
        "response_id": response_id,
        "turn_outcome": None,
        "turn_completed": None,
        "error_code": None,
        **logged,
    }


@contextlib.contextmanager
def _triggers_on(db_uri: str) -> Iterator[None]:
    """Turn session triggers on with real stores, so an idle status resolves its harness."""
    session_triggers.configure(
        SqlAlchemyScheduledTaskStore(db_uri), SqlAlchemyConversationStore(db_uri)
    )
    try:
        yield
    finally:
        session_triggers.configure(None)


async def test_each_status_logs_once_in_order(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _session(client, _OPENCODE)
    observer = observe_activity()
    events = [
        # Turn fields that aren't a string and a bool are logged as None.
        _status("running", "resp_1", turn_outcome={}, turn_completed=[]),
        _status("idle", "resp_1", turn_completed=True, turn_outcome="completed"),
        _status("running", "resp_2"),
        _status("failed", "resp_2", output="It broke."),
        # The session holds its failure over this idle, which still logs.
        _status("idle", "resp_2"),
    ]

    with _triggers_on(db_uri):
        for event in events:
            assert (await _post(client, session_id, event)).status_code == 202

    logged = observer.named("session.status")
    assert [r.attributes for r in logged] == [
        _logged_status("running", "resp_1"),
        _logged_status(
            "idle",
            "resp_1",
            turn_outcome="completed",
            turn_completed=True,
            harness="opencode-native",
        ),
        _logged_status("running", "resp_2"),
        _logged_status("failed", "resp_2", error_code="native_turn_error"),
        _logged_status("idle", "resp_2", harness="opencode-native"),
    ]
    assert _session_status_cache.get(session_id) == "failed"
    assert {(r.session_id, r.http_status, r.request) for r in logged} == {(session_id, None, None)}


# -- the app with sign-in ---------------------------------------------------------------


def _alices_session(db_uri: str, *, owned: bool = True, shared: bool = False) -> str:
    """A session Alice owns, unless not *owned*; *shared* read-only with Bob."""
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(_ALICE)
    if owned:
        permissions.grant(_ALICE, session_id, LEVEL_OWNER)
    if shared:
        permissions.ensure_user(_BOB)
        permissions.grant(_BOB, session_id, LEVEL_READ)
    return session_id


async def _comment(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, owned: bool = True
) -> tuple[RecordingObserver, str | None]:
    session_id = _alices_session(db_uri, owned=owned)
    observer = observe_activity()
    await client.post(
        f"/v1/sessions/{session_id}/comments",
        json={"path": "src/app.py", "body": "Looks good", "start_index": 0, "end_index": 5},
        headers=_AS_ALICE,
    )
    return observer, session_id


async def _grant(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, owned: bool = True
) -> tuple[RecordingObserver, str | None]:
    session_id = _alices_session(db_uri, owned=owned)
    observer = observe_activity()
    await client.put(
        f"/v1/sessions/{session_id}/permissions",
        json={"user_id": _BOB, "level": LEVEL_READ},
        headers=_AS_ALICE,
    )
    return observer, session_id


async def _revoke(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, owned: bool = True
) -> tuple[RecordingObserver, str | None]:
    session_id = _alices_session(db_uri, owned=owned, shared=owned)
    observer = observe_activity()
    await client.delete(f"/v1/sessions/{session_id}/permissions/{_BOB}", headers=_AS_ALICE)
    return observer, session_id


_REFUSED = functools.partial
_GRANTED = {"grantee": _BOB, "level": LEVEL_READ}
_REVOKED = {"grantee": _BOB, "level": None}


@pytest.mark.parametrize(
    ("run", "name", "status", "attributes"),
    [
        pytest.param(_comment, "comment.created", 200, {}, id="comment"),
        pytest.param(_grant, "session.permission_changed", 200, _GRANTED, id="grant"),
        pytest.param(_revoke, "session.permission_changed", 204, _REVOKED, id="revoke"),
        # Alice holds no grant on these sessions.
        pytest.param(
            _REFUSED(_comment, owned=False), "comment.created", 404, {}, id="comment-refused"
        ),
        pytest.param(
            _REFUSED(_grant, owned=False),
            "session.permission_changed",
            404,
            {},
            id="grant-refused",
        ),
        pytest.param(
            _REFUSED(_revoke, owned=False),
            "session.permission_changed",
            404,
            _REVOKED,
            id="revoke-refused",
        ),
    ],
)
async def test_a_signed_in_operation_logs_once_it_ends(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    run: _Run,
    name: str,
    status: int | None,
    attributes: dict[str, Any],
) -> None:
    observer, session_id = await run(auth_app, auth_client, db_uri)

    _logged(observer, name, session_id, status, attributes)


async def test_a_create_that_fails_once_its_session_stands_logs_that_session(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    # Every new session starts public, and the database refuses that grant, the create's
    # last step: the session stands and stays Alice's.
    auth_app.state.default_public_sessions = lambda: DefaultPublicSessions.ALL
    agent = await create_test_agent(auth_client, user=_ALICE)
    refused: list[str] = []

    def refuse_the_public_grant(_conn, _cursor, statement, params, context, _many) -> None:
        bound = context.compiled_parameters[0] if context.compiled_parameters else {}
        if "session_permissions" in statement and bound.get("user_id") == RESERVED_USER_PUBLIC:
            refused.append(bound["conversation_id"])
            raise sa.exc.OperationalError(statement, params, sqlite3.OperationalError("disk I/O"))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", refuse_the_public_grant)
    observer = observe_activity()
    try:
        response = await auth_client.post(
            "/v1/sessions", json={"agent_id": agent["id"]}, headers=_AS_ALICE
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", refuse_the_public_grant)

    assert response.status_code == 500, response.text
    [session_id] = refused
    assert SqlAlchemyPermissionStore(db_uri).get(_ALICE, session_id) is not None
    (failed,) = observer.named("session.created")
    assert failed.session_id == session_id
    assert isinstance(failed.error, sa.exc.OperationalError)
    # The error carries no status of its own; the app's handler answers 500.
    assert failed.http_status is None


# -- operations with apps or runners of their own ----------------------------------------


@pytest.fixture
def policy_handlers() -> Iterator[None]:
    """Allow the test-only fixed-action handler, as an operator's policy_modules entry would."""
    load_registry(extra_modules=["omnigent._e2e_policy_callables"])
    yield
    load_registry()


async def _policy_session(client: httpx.AsyncClient, action: str) -> str:
    session_id = await _session(client, skills=[_SKILL])
    attached = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json={
            "name": f"fixed_{action}",
            "type": "python",
            "handler": "omnigent.policies.function.make_fixed_action_callable",
            "factory_params": {"action": action, "reason": f"Fixed {action}"},
        },
    )
    assert attached.status_code == 200, attached.text
    return session_id


_DENIED = {"outcome": "denied", "policy_verdict": "deny"}


@pytest.mark.parametrize("event", [_message(), _SKILL_COMMAND], ids=["message", "skill"])
async def test_an_input_a_policy_denies_logs_the_verdict(
    policy_app: FastAPI,
    policy_client: httpx.AsyncClient,
    policy_handlers: None,
    event: dict[str, Any],
) -> None:
    session_id = await _policy_session(policy_client, "deny")
    observer = observe_activity()

    response = await _post(policy_client, session_id, event)

    assert response.json()["denied"] is True
    _logged(observer, "session.input", session_id, 202, _DENIED)


@pytest.mark.parametrize(
    ("action", "verdict"),
    [("decline", _DENIED), ("accept", {**_ACCEPTED, **_ALLOWED})],
    ids=["decline", "accept"],
)
async def test_an_approval_logs_accepted(
    policy_app: FastAPI,
    policy_client: httpx.AsyncClient,
    policy_handlers: None,
    db_uri: str,
    action: str,
    verdict: dict[str, str],
) -> None:
    session_id = await _policy_session(policy_client, "ask")
    observer = observe_activity()

    async with _runner(policy_app, db_uri, session_id, _resolve_the_skill):
        asked = asyncio.create_task(_post(policy_client, session_id, _SKILL_COMMAND))
        try:
            await poll_until_async(
                lambda: asked.done() or pending_elicitations.snapshot_for(session_id)
            )
            [elicitation] = pending_elicitations.snapshot_for(session_id)
            answer = {"elicitation_id": elicitation["elicitation_id"], "action": action}
            approval = await _post(policy_client, session_id, {"type": "approval", "data": answer})
            response = await asyncio.wait_for(asked, 10)
        finally:
            asked.cancel()
            await asyncio.gather(asked, return_exceptions=True)

    assert approval.status_code == 202, approval.text
    assert response.status_code == 202, response.text
    assert response.json().get("denied", False) is (action == "decline")
    logs = observer.named("session.input")
    assert sorted(r.body.type for r in logs) == ["approval", "slash_command"]
    by_type = {r.body.type: r for r in logs}
    assert by_type["slash_command"].attributes == verdict
    assert by_type["approval"].attributes == _ACCEPTED
    assert by_type["approval"].body.data["action"] == action


async def test_a_create_that_fails_once_stored_is_undone_before_it_is_logged(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "workflows"})
    agent = await create_test_agent(client)
    step = {"id": "review", "name": "Review the diff", "goal": "Find regressions."}
    saved = await client.post(
        "/v1/workflows",
        json={"name": "Review changes", "description": "Review it.", "steps": [step]},
    )
    assert saved.status_code == 200, saved.text
    store = SqlAlchemyConversationStore(db_uri)
    stored: list[str] = []
    fault = RuntimeError("journal unavailable")

    def failing_append(self: SessionJournalStore, session_id: str, *args: Any, **kwargs: Any):
        # The session's row is in; writing its plan is the step after.
        stored.append(session_id)
        raise fault

    left: list[bool] = []

    class _Checking(RecordingObserver):
        """Records whether the stored session was still there when each log came."""

        def handle(self, activity: ActivityLog) -> None:
            super().handle(activity)
            left.append(store.get_conversation(stored[0]) is not None)

    monkeypatch.setattr(SessionJournalStore, "append", failing_append)
    observer = observe_activity(_Checking())

    # The shared client raises what the app didn't handle.
    with pytest.raises(RuntimeError) as raised:
        await client.post(
            "/v1/sessions", json={"agent_id": agent["id"], "workflow_id": saved.json()["id"]}
        )

    assert raised.value is fault
    (failed,) = observer.logs
    assert (failed.session_id, failed.result, failed.error) == (None, None, fault)
    assert left == [False]


async def _sandbox_project(client: httpx.AsyncClient) -> str:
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
    return project_id


@pytest.mark.parametrize("step", ["grant", "launch"])
async def test_a_role_start_undone_by_a_later_step_logs_its_failure_with_no_session(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # A role's session is undone when its public grant or its sandbox launch fails.
    client = client_for("factory")
    reached: list[str] = []
    fault = OmnigentError(f"{step} unavailable", code=ErrorCode.INTERNAL_ERROR)

    def unavailable(session_id: str, *_: Any, **__: Any) -> None:
        reached.append(session_id)
        raise fault

    async def unavailable_grant(_state: Any, _permissions: Any, session_id: str, **_: Any) -> None:
        unavailable(session_id)

    if step == "grant":
        monkeypatch.setattr(routes_core, "_grant_default_public", unavailable_grant)
        project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    else:
        client._transport.app.state.sandbox_config = parse_sandbox_config(_SANDBOXES)
        monkeypatch.setattr(routes_core, "_start_managed_launch_task", unavailable)
        project_id, identity_id = await _sandbox_project(client), "orchestrator"
    observer = observe_activity()

    started = await _start(client, project_id, identity_id)

    assert started.status_code == 500, started.text
    [session_id] = reached
    assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id) is None
    (failed,) = observer.named("session.created")
    assert (failed.session_id, failed.result, failed.conversation) == (None, None, None)
    assert (failed.error, failed.http_status, failed.request) == (fault, 500, None)


async def test_a_rewind_logs_its_one_new_session(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, live_runner: LiveRunner
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(client, store, executor=_CLAUDE_SDK)
    observer = observe_activity()

    response = await continue_session(client, store, source_id, "rewind")

    assert response.status_code == 200, response.text
    new_id = response.json()["session_id"]
    activity = _logged(observer, "session.continued", new_id, 200, {"reason": "rewind"})
    assert activity.conversation is not None and activity.conversation.id == source_id
    # The fork that made it isn't logged on its own.
    assert observer.named("session.forked") == []


def _turn_start(response_id: str) -> dict[str, Any]:
    return {"type": "response.in_progress", "response": {"id": response_id, "model": "test"}}


def _turn_end(response_id: str, outcome: str = "completed") -> dict[str, Any]:
    return {"type": f"response.{outcome}", "response": {"id": response_id, "status": outcome}}


_TEXT = {"type": "response.output_text.delta", "item_id": "msg_1", "delta": "Hi"}


def _tool_call(status: str) -> dict[str, Any]:
    item = {"type": "function_call", "id": f"fc_{status}", "call_id": "call_1", "name": "ls"}
    item.update(arguments="{}", status=status)
    return {"type": "response.output_item.done", "item": item}


_TOOL_CALL = _tool_call("completed")
_UNDELIVERED_FAILURE = {
    "type": "response.failed",
    "response": {"status": "failed", "error": {"message": "Not sent.", "undelivered": True}},
}


@pytest.mark.parametrize(
    ("events", "ended"),
    [
        # The second turn starts its timing and its count over.
        (
            [
                _turn_start("r1"),
                _TEXT,
                _TOOL_CALL,
                _turn_end("r1"),
                _turn_start("r2"),
                _turn_end("r2"),
            ],
            [(_turn_end("r1"), 1, True), (_turn_end("r2"), 0, False)],
        ),
        ([_turn_end("r1")], [(_turn_end("r1"), None, False)]),
        # A restart times the turn's first token and counts its calls again, not from the
        # earlier start's text or calls.
        (
            [_turn_start("r1"), _TEXT, _TOOL_CALL, _turn_start("r1"), _turn_end("r1")],
            [(_turn_end("r1"), 0, False)],
        ),
        # A failure saying the harness never got the message, with no turn, ends no turn.
        ([_UNDELIVERED_FAILURE], []),
        # A call emitted in progress, or waiting on the client, and then completed counts once.
        (
            [_turn_start("r1"), _tool_call("in_progress"), _TOOL_CALL, _turn_end("r1")],
            [(_turn_end("r1"), 1, False)],
        ),
        (
            [_turn_start("r1"), _tool_call("action_required"), _TOOL_CALL, _turn_end("r1")],
            [(_turn_end("r1"), 1, False)],
        ),
        # A turn that fails, is stopped or is cut short ends too.
        *(
            ([_turn_start("r1"), _turn_end("r1", outcome)], [(_turn_end("r1", outcome), 0, False)])
            for outcome in ("failed", "cancelled", "incomplete")
        ),
    ],
    ids=[
        "turns",
        "no-start-seen",
        "restarted-after-text",
        "undelivered-failure",
        "call-in-two-steps",
        "client-call-in-two-steps",
        "failed",
        "cancelled",
        "incomplete",
    ],
)
async def test_a_relayed_turn_logs_its_end(
    db_uri: str,
    events: list[dict[str, Any]],
    ended: list[tuple[dict[str, Any], int | None, bool]],
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    release = asyncio.Event()
    release.set()
    observer = observe_activity()

    await orchestration._relay_runner_stream_once(
        session_id,
        _ScriptedRunnerClient(release, [*events, {"type": "session.status", "status": "idle"}]),
        store,  # type: ignore[arg-type]
    )

    logs = observer.named("session.turn_ended")
    assert len(logs) == len(ended)
    for activity, (end, tool_calls, texted) in zip(logs, ended, strict=True):
        assert (activity.session_id, activity.request, activity.http_status) == (
            session_id,
            None,
            None,
        )
        assert activity.body == end
        attributes = dict(activity.attributes)
        latency, first_token = attributes.pop("latency_ms"), attributes.pop("first_token_ms")
        assert attributes == {"response_id": end["response"]["id"], "tool_calls": tool_calls}
        assert (latency is None) is (tool_calls is None)
        assert (first_token is not None) is texted
        if texted:
            assert 0 <= first_token <= latency


async def test_a_role_start_logs_its_session_with_no_request(client_for: Any, db_uri: str) -> None:
    # The server starts a role's first session in process, on a request with no route.
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    observer = observe_activity()

    started = await _start(client, project_id, identity_id)

    assert started.status_code == 200, started.text
    session_id = started.json()["session_id"]
    assert _logged(observer, "session.created", session_id, None, {}).request is None


async def test_a_role_restart_logs_its_one_new_session(restart_case: Any) -> None:
    async with restart_case() as case:
        observer = observe_activity()

        failed, result = await case.replace()

        assert not failed, result
        attributes = {"reason": "role_restart"}
        activity = _logged(observer, "session.continued", result["session_id"], None, attributes)
        assert activity.conversation is not None and activity.conversation.id == case.source
        # The restart stops its source in process, so that stop has no response of its own.
        _logged(observer, "session.input", case.source, None, _ACCEPTED)
