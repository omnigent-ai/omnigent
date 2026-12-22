"""Route-level tests that pin where the sessions routes emit activity events.

Each test installs a recording observer, drives a real route, and asserts the
arm fired with the expected fields. The emit sites covered here (comment create,
file upload, shell run, permission grant and revoke) had no route test before.
Where an emit needs a session's row or harness, the tests also check it was not
read on the event loop.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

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
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent
from tests.server.integration._session_continuation import LiveRunner, create_placed_session
from tests.server.integration._session_continuation import (
    live_runner as live_runner,
)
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


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.fixture()
def loop_reads(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Ids of the sessions whose row or harness was read on the event loop."""
    read_on_loop: set[str] = set()
    get_conversation = SqlAlchemyConversationStore.get_conversation
    resolve_harness = sessions_module._resolve_harness

    def tracked_get_conversation(
        self: SqlAlchemyConversationStore, session_id: str, *args: Any, **kwargs: Any
    ) -> Any:
        if _on_event_loop():
            read_on_loop.add(session_id)
        return get_conversation(self, session_id, *args, **kwargs)

    def tracked_resolve_harness(conv: Any, *args: Any, **kwargs: Any) -> str | None:
        if conv is not None and _on_event_loop():
            read_on_loop.add(conv.id)
        return resolve_harness(conv, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", tracked_get_conversation)
    monkeypatch.setattr(sessions_module, "_resolve_harness", tracked_resolve_harness)
    return read_on_loop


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
    auth_client: httpx.AsyncClient,
    owned_session_id: str,
    recorder: _RecordingObserver,
    loop_reads: set[str],
) -> None:
    resp = await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 2},
        headers={"X-Forwarded-Email": OWNER},
    )

    assert resp.status_code == 200, resp.text
    (event,) = recorder.of_type(SetSessionPermissionActivity)
    assert event.session_id == owned_session_id
    # A top-level session is its own root.
    assert event.root_conversation_id == owned_session_id
    assert event.level == "edit"
    assert event.http_status == 200
    assert owned_session_id not in loop_reads


@pytest.mark.parametrize("revoker", [OWNER, GRANTEE], ids=["manager", "leave"])
async def test_permission_revoke_emits_none_level(
    auth_client: httpx.AsyncClient,
    owned_session_id: str,
    recorder: _RecordingObserver,
    loop_reads: set[str],
    revoker: str,
) -> None:
    """A manager's revoke and a grantee leaving both record the "none" level."""
    await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 1},
        headers={"X-Forwarded-Email": OWNER},
    )
    recorder.events.clear()

    resp = await auth_client.delete(
        f"/v1/sessions/{owned_session_id}/permissions/{GRANTEE}",
        headers={"X-Forwarded-Email": revoker},
    )

    assert resp.status_code == 204, resp.text
    (event,) = recorder.of_type(SetSessionPermissionActivity)
    assert event.root_conversation_id == owned_session_id
    assert event.level == "none"
    assert event.http_status == 204
    assert owned_session_id not in loop_reads


async def test_session_create_emits_create_session(
    client: httpx.AsyncClient, recorder: _RecordingObserver, loop_reads: set[str]
) -> None:
    """A bundled create and a create from its agent both record the session's harness."""
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "codex"}}
    )
    resp = await client.post("/v1/sessions", json={"agent_id": agent["id"]})

    assert resp.status_code == 201, resp.text
    bundled, event = recorder.of_type(CreateSessionActivity)
    assert (bundled.agent_id, bundled.agent_source, bundled.harness) == (
        agent["id"],
        "bundled",
        "codex",
    )
    assert bundled.http_status == 201
    assert event.session_id == resp.json()["id"]
    assert event.agent_id == agent["id"]
    assert event.is_fork is False
    assert event.agent_source == "existing"
    assert event.harness == resp.json()["harness"] == "codex"
    assert event.http_status == 201
    assert {bundled.session_id, event.session_id}.isdisjoint(loop_reads)


async def test_rewind_emits_create_session_for_the_fork(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    recorder: _RecordingObserver,
    loop_reads: set[str],
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        client, store, executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
    )
    second_prompt = store.list_items(source_id).data[2].id
    recorder.events.clear()

    resp = await client.post(f"/v1/sessions/{source_id}/rewind", json={"item_id": second_prompt})

    assert resp.status_code == 200, resp.text
    (event,) = recorder.of_type(CreateSessionActivity)
    assert event.session_id == resp.json()["session_id"]
    assert (event.is_fork, event.harness, event.http_status) == (True, "claude-sdk", 200)
    assert event.session_id not in loop_reads


async def test_shell_failure_emits_run_shell_with_status(
    client: httpx.AsyncClient,
    comment_session_id: str,
    recorder: _RecordingObserver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runner's refusal is recorded with the status the runner answered."""
    refusal = httpx.Response(409, json={"error": {"message": "terminal busy"}})
    transport = httpx.MockTransport(lambda _request: refusal)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as runner:
        monkeypatch.setattr(
            sessions_module,
            "_get_runner_client_for_resource_access",
            AsyncMock(return_value=runner),
        )
        resp = await client.post(
            f"/v1/sessions/{comment_session_id}/resources/environments/env_probe/shell",
            json={"command": "echo hi"},
        )

    assert resp.status_code == 409, resp.text
    (event,) = recorder.of_type(RunShellActivity)
    assert event.session_id == comment_session_id
    assert event.environment_id == "env_probe"
    assert event.command_byte_size == len("echo hi")
    assert event.succeeded is False
    assert event.http_status == 409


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
    # The size the client sent.
    assert event.input_byte_size == len(resp.request.content)
    assert event.http_status == 202


async def test_no_observer_does_not_encode_a_user_message(
    client: httpx.AsyncClient, comment_session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no observer installed, an input is not re-encoded to size an activity record."""
    set_activity_observer(None)
    encoded: list[object] = []

    class _RecordingJson:
        def __getattr__(self, name: str) -> Any:
            return getattr(json, name)

        def dumps(self, obj: object, *args: Any, **kwargs: Any) -> str:
            encoded.append(obj)
            return json.dumps(obj, *args, **kwargs)

    monkeypatch.setattr(routes_events, "json", _RecordingJson())
    data = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}

    resp = await client.post(
        f"/v1/sessions/{comment_session_id}/events", json={"type": "message", "data": data}
    )

    assert resp.status_code == 202, resp.text
    assert data not in encoded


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
    and every tool call is counted once, though a call awaiting approval or
    still running is reported again when it completes. The scripted pause sits
    before the second in_progress, so a re-armed timer would report a much
    shorter duration.
    """
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import (
        _ScriptedRunnerClient,
        _ScriptedStreamResponse,
    )

    pause_before = 4  # the second response.in_progress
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
            "item": {"type": "function_call", "call_id": "c1", "status": "action_required"},
        },
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c1", "status": "completed"},
        },
        {"type": "response.in_progress", "response": {"id": "r2", "model": "test"}},
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c2", "status": "in_progress"},
        },
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c2", "status": "completed"},
        },
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c3", "status": "completed"},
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
    assert timing["tool_call_count"] == 3
    assert timing["duration_ms"] >= int(pause_s * 1000)
    assert timing["time_to_first_token_ms"] is not None
    assert timing["time_to_first_token_ms"] < timing["duration_ms"]
