"""Route-level tests that pin where the sessions routes emit activity events.

Each test installs a recording observer, drives a real route, and asserts the
arm fired with the expected fields. The emit sites covered here (comment create,
file upload, shell run, permission grant and revoke) had no route test before.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator

import httpx
import pytest
import pytest_asyncio

from omnigent.db.utils import generate_agent_id
from omnigent.server.activity_observer import (
    ActivityObserver,
    CreateCommentActivity,
    CreateEventActivity,
    CreateSessionActivity,
    RunShellActivity,
    SetSessionPermissionActivity,
    UploadFileActivity,
    set_activity_observer,
)
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.routes.test_sessions_upload_limits import (
    _upload,
    upload_client,  # noqa: F401
)


class _RecordingObserver(ActivityObserver):
    """Keeps every emitted event, grouped by arm."""

    def __init__(self) -> None:
        self.events: list[object] = []
        self.turn_kwargs: dict[str, object] = {}

    def _record(self, event: object) -> None:
        self.events.append(event)

    def on_create_session(self, event: CreateSessionActivity) -> None:
        self._record(event)

    def on_create_event(self, event) -> None:
        self._record(event)

    def on_turn_completion(self, session_id, evt_type, event, conv, **kwargs) -> None:
        self._record(("turn", session_id, evt_type))
        self.turn_kwargs = kwargs

    def on_create_comment(self, event: CreateCommentActivity) -> None:
        self._record(event)

    def on_upload_file(self, event: UploadFileActivity) -> None:
        self._record(event)

    def on_run_shell(self, event: RunShellActivity) -> None:
        self._record(event)

    def on_set_session_permission(self, event: SetSessionPermissionActivity) -> None:
        self._record(event)

    def on_set_session_model(self, event) -> None:
        self._record(event)

    def of_type(self, kind: type) -> list:
        return [event for event in self.events if isinstance(event, kind)]


@pytest.fixture()
def recorder() -> Iterator[_RecordingObserver]:
    observer = _RecordingObserver()
    set_activity_observer(observer)
    try:
        yield observer
    finally:
        set_activity_observer(None)


@pytest_asyncio.fixture()
async def comment_session_id(db_uri: str) -> str:
    """A seeded session for the comment routes."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="activity-comment-agent", bundle_location="test:///bundle")
    return conv_store.create_conversation(agent_id=agent_id).id


OWNER = "activity-owner@example.com"
GRANTEE = "activity-grantee@example.com"


@pytest_asyncio.fixture()
async def owned_session_id(db_uri: str) -> str:
    """A session whose owner is ``OWNER``, for the permission routes (manage access)."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(
        agent_id, name="activity-permission-agent", bundle_location="test:///bundle"
    )
    session_id = conv_store.create_conversation(agent_id=agent_id).id
    permission_store.ensure_user(OWNER)
    permission_store.grant(OWNER, session_id, LEVEL_OWNER)
    return session_id


def _comment_payload() -> dict:
    return {
        "path": "src/App.tsx",
        "body": "Fix the import",
        "start_index": 0,
        "end_index": 10,
        "anchor_content": "import React",
    }


async def test_comment_create_emits_create_comment(
    client: httpx.AsyncClient, comment_session_id: str, recorder: _RecordingObserver
) -> None:
    resp = await client.post(
        f"/v1/sessions/{comment_session_id}/comments", json=_comment_payload()
    )

    assert resp.status_code == 200
    (event,) = recorder.of_type(CreateCommentActivity)
    assert event.session_id == comment_session_id
    assert event.comment_id == resp.json()["id"]
    assert event.http_status == 200


def test_file_upload_emits_upload_file(
    upload_client,  # noqa: F811
    recorder: _RecordingObserver,
) -> None:
    client, session_id = upload_client

    resp = _upload(client, session_id, "notes.txt", data=b"hello", content_type="text/plain")

    assert resp.status_code == 201
    (event,) = recorder.of_type(UploadFileActivity)
    assert event.session_id == session_id
    assert event.file_id == resp.json()["id"]
    assert event.size_bytes == len(b"hello")
    assert event.content_type == "text/plain"
    assert event.http_status == 201


def test_no_observer_leaves_upload_unchanged(upload_client) -> None:  # noqa: F811
    client, session_id = upload_client
    set_activity_observer(None)

    resp = _upload(client, session_id, "notes.txt", data=b"hello", content_type="text/plain")

    assert resp.status_code == 201


async def test_permission_grant_emits_set_session_permission(
    auth_client: httpx.AsyncClient, owned_session_id: str, recorder: _RecordingObserver
) -> None:
    resp = await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 2},
        headers={"X-Forwarded-Email": OWNER},
    )

    assert resp.status_code == 200, resp.text
    (event,) = recorder.of_type(SetSessionPermissionActivity)
    assert event.session_id == owned_session_id
    assert event.level == "edit"
    assert event.http_status == 200


async def test_permission_revoke_emits_none_level(
    auth_client: httpx.AsyncClient, owned_session_id: str, recorder: _RecordingObserver
) -> None:
    await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 1},
        headers={"X-Forwarded-Email": OWNER},
    )
    recorder.events.clear()

    resp = await auth_client.delete(
        f"/v1/sessions/{owned_session_id}/permissions/{GRANTEE}",
        headers={"X-Forwarded-Email": OWNER},
    )

    assert resp.status_code == 204, resp.text
    (event,) = recorder.of_type(SetSessionPermissionActivity)
    assert event.level == "none"
    assert event.http_status == 204


async def test_session_create_emits_create_session(
    client: httpx.AsyncClient,
    comment_session_id: str,
    recorder: _RecordingObserver,
    db_uri: str,
) -> None:
    agent_id = SqlAlchemyConversationStore(db_uri).get_conversation(comment_session_id).agent_id
    resp = await client.post("/v1/sessions", json={"agent_id": agent_id})

    assert resp.status_code == 201, resp.text
    (event,) = recorder.of_type(CreateSessionActivity)
    assert event.session_id == resp.json()["id"]
    assert event.agent_id == agent_id
    assert event.is_fork is False
    assert event.agent_source == "existing"
    assert event.http_status == 201


async def test_shell_failure_emits_run_shell_with_status(
    client: httpx.AsyncClient, comment_session_id: str, recorder: _RecordingObserver
) -> None:
    resp = await client.post(
        f"/v1/sessions/{comment_session_id}/resources/environments/env_probe/shell",
        json={"command": "echo hi"},
    )

    assert resp.status_code >= 400
    (event,) = recorder.of_type(RunShellActivity)
    assert event.session_id == comment_session_id
    assert event.environment_id == "env_probe"
    assert event.command_byte_size == len("echo hi")
    assert event.succeeded is False
    # The recorded status is the raised error's http_status (500 when absent), which can
    # differ from the status the client sees after the error handler maps it.
    assert event.http_status is not None and event.http_status >= 400


async def test_interrupt_emits_create_event(
    client: httpx.AsyncClient, comment_session_id: str, recorder: _RecordingObserver
) -> None:
    resp = await client.post(
        f"/v1/sessions/{comment_session_id}/events",
        json={"type": "interrupt", "data": {}},
    )

    assert resp.status_code == 202, resp.text
    (event,) = recorder.of_type(CreateEventActivity)
    assert event.session_id == comment_session_id
    assert event.event_kind == "interrupt"
    assert event.http_status == 202


@pytest.mark.asyncio
async def test_relay_turn_completion_carries_timing_and_tool_count(
    db_uri: str, recorder: _RecordingObserver
) -> None:
    """A streamed turn reports timing and its tool-call count on turn completion."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    release = asyncio.Event()
    release.set()
    events = [
        {"type": "response.in_progress", "response": {"id": "turn", "model": "test"}},
        {"type": "response.output_text.delta", "delta": "hi", "response_id": "turn"},
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c1", "status": "completed"},
        },
        {"type": "response.completed", "response": {"id": "turn", "status": "completed"}},
        {"type": "session.status", "status": "idle"},
    ]
    try:
        await _relay_runner_stream_once(
            session.id,
            _ScriptedRunnerClient(release, events),
            store,  # type: ignore[arg-type]
        )
    finally:
        session_stream.close(session.id)

    turns = [e for e in recorder.events if isinstance(e, tuple) and e[0] == "turn"]
    assert turns == [("turn", session.id, "response.completed")]
    timing = recorder.turn_kwargs
    assert timing["tool_call_count"] == 1
    assert isinstance(timing["duration_ms"], int) and timing["duration_ms"] >= 0
    assert isinstance(timing["time_to_first_token_ms"], int)


@pytest.mark.asyncio
async def test_undelivered_failure_without_response_id_emits_no_turn_completion(
    db_uri: str, recorder: _RecordingObserver
) -> None:
    """An undelivered failure for a turn that never started is not a turn end."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    release = asyncio.Event()
    release.set()
    events = [
        {
            "type": "response.failed",
            "response": {"status": "failed", "error": {"undelivered": True, "message": "no"}},
        },
        {"type": "session.status", "status": "idle"},
    ]
    try:
        await _relay_runner_stream_once(
            session.id,
            _ScriptedRunnerClient(release, events),
            store,  # type: ignore[arg-type]
        )
    finally:
        session_stream.close(session.id)

    assert [e for e in recorder.events if isinstance(e, tuple) and e[0] == "turn"] == []


@pytest.mark.asyncio
async def test_native_turn_without_in_progress_reports_unknown_timing(
    db_uri: str, recorder: _RecordingObserver
) -> None:
    """A turn that never arms the timers reports None, not 0, for its timing."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    release = asyncio.Event()
    release.set()
    events = [
        {"type": "response.completed", "response": {"id": "turn", "status": "completed"}},
        {"type": "session.status", "status": "idle"},
    ]
    try:
        await _relay_runner_stream_once(
            session.id,
            _ScriptedRunnerClient(release, events),
            store,  # type: ignore[arg-type]
        )
    finally:
        session_stream.close(session.id)

    assert recorder.turn_kwargs == {
        "duration_ms": None,
        "time_to_first_token_ms": None,
        "tool_call_count": None,
    }


@pytest.mark.asyncio
async def test_relay_turn_timing_spans_every_response_of_the_turn(
    db_uri: str, recorder: _RecordingObserver
) -> None:
    """A turn with two responses reports one duration, first token and tool count.

    The timer arms on the first response.in_progress and is not re-armed by the
    second, so duration and first token are measured from the first in_progress
    and both tool calls are counted. The scripted pause sits before the second
    in_progress, so a re-armed timer would report a much shorter duration.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import (
        _ScriptedRunnerClient,
        _ScriptedStreamResponse,
    )

    pause_before = 3  # the second response.in_progress
    pause_s = 0.3

    class _PacedStreamResponse(_ScriptedStreamResponse):
        async def aiter_text(self):  # type: ignore[override]
            yield 'data: {"type": "session.heartbeat"}\n\n'
            await self._release.wait()
            for index, event in enumerate(self._events):
                if index == pause_before:
                    await asyncio.sleep(pause_s)
                yield f"data: {json.dumps(event)}\n\n"
            yield "data: [DONE]\n\n"

    class _PacedRunnerClient(_ScriptedRunnerClient):
        def stream(self, method, path, *, timeout):  # type: ignore[override]
            del method, path, timeout
            return _PacedStreamResponse(self._release, self._events)

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    release = asyncio.Event()
    release.set()
    events = [
        {"type": "response.in_progress", "response": {"id": "r1", "model": "test"}},
        {"type": "response.output_text.delta", "delta": "hi", "response_id": "r1"},
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c1", "status": "completed"},
        },
        {"type": "response.in_progress", "response": {"id": "r2", "model": "test"}},
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c2", "status": "completed"},
        },
        {"type": "response.completed", "response": {"id": "r2", "status": "completed"}},
        {"type": "session.status", "status": "idle"},
    ]
    try:
        await _relay_runner_stream_once(
            session.id,
            _PacedRunnerClient(release, events),
            store,  # type: ignore[arg-type]
        )
    finally:
        session_stream.close(session.id)

    timing = recorder.turn_kwargs
    assert timing["tool_call_count"] == 2
    assert timing["duration_ms"] >= int(pause_s * 1000)
    assert timing["time_to_first_token_ms"] is not None
    assert timing["time_to_first_token_ms"] < timing["duration_ms"]
