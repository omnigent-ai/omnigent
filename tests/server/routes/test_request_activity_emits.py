"""Route-level tests that pin where the server emits request activity records.

Each test turns the records on with an in-memory logger provider, drives a real
route, and asserts the record's event name and attributes. Where a record needs
a session's row or harness, the tests also check it was not read on the event
loop.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from omnigent.db.utils import generate_agent_id
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.request_activity import (
    COMMENT_CREATED,
    EVENT_CREATED,
    FILE_UPLOADED,
    SESSION_CREATED,
    SESSION_MODEL_SET,
    SESSION_PERMISSION_SET,
    SHELL_RUN,
    TURN_COMPLETED,
)
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server._request_activity_capture import CapturedRecords
from tests.server._request_activity_capture import (
    request_activity_records as request_activity_records,
)
from tests.server.helpers import create_test_agent
from tests.server.integration._session_continuation import LiveRunner, create_placed_session
from tests.server.integration._session_continuation import (
    live_runner as live_runner,
)
from tests.server.routes.test_sessions_upload_limits import (
    _upload,
    upload_client,  # noqa: F401
)

_TIMING_KEYS = (
    "omnigent.turn.duration_ms",
    "omnigent.turn.time_to_first_token_ms",
    "omnigent.turn.tool_call_count",
)


@pytest.fixture()
def records_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Request activity records left at their default: off."""
    monkeypatch.delenv("OMNIGENT_OTEL_REQUEST_ACTIVITY_LOGS", raising=False)
    monkeypatch.delenv("OMNIGENT_TELEMETRY_ENABLED", raising=False)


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


async def test_comment_create_records_comment_created(
    client: httpx.AsyncClient,
    comment_session_id: str,
    request_activity_records: CapturedRecords,
) -> None:
    resp = await client.post(
        f"/v1/sessions/{comment_session_id}/comments", json=_comment_payload()
    )

    assert resp.status_code == 200
    (attributes,) = request_activity_records.named(COMMENT_CREATED)
    assert attributes == {
        "session.id": comment_session_id,
        "http.response.status_code": 200,
        "omnigent.comment.id": resp.json()["id"],
    }


def test_file_upload_records_file_uploaded(
    upload_client,  # noqa: F811
    request_activity_records: CapturedRecords,
) -> None:
    client, session_id = upload_client

    resp = _upload(client, session_id, "notes.txt", data=b"hello", content_type="text/plain")

    assert resp.status_code == 201
    (attributes,) = request_activity_records.named(FILE_UPLOADED)
    assert attributes == {
        "session.id": session_id,
        "http.response.status_code": 201,
        "omnigent.file.id": resp.json()["id"],
        "omnigent.file.size_bytes": len(b"hello"),
        "omnigent.file.content_type": "text/plain",
    }


def test_records_off_leave_upload_unchanged(
    upload_client,  # noqa: F811
    records_off: None,
) -> None:
    client, session_id = upload_client

    resp = _upload(client, session_id, "notes.txt", data=b"hello", content_type="text/plain")

    assert resp.status_code == 201


@pytest.mark.parametrize(("level", "name"), [(1, "read"), (2, "edit"), (3, "manage")])
async def test_permission_grant_records_permission_set(
    auth_client: httpx.AsyncClient,
    owned_session_id: str,
    request_activity_records: CapturedRecords,
    loop_reads: set[str],
    level: int,
    name: str,
) -> None:
    resp = await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": level},
        headers={"X-Forwarded-Email": OWNER},
    )

    assert resp.status_code == 200, resp.text
    (attributes,) = request_activity_records.named(SESSION_PERMISSION_SET)
    assert attributes == {
        "session.id": owned_session_id,
        "http.response.status_code": 200,
        # A top-level session is its own root.
        "omnigent.session.root_id": owned_session_id,
        "omnigent.permission.level": name,
    }
    assert owned_session_id not in loop_reads


@pytest.mark.parametrize("revoker", [OWNER, GRANTEE], ids=["manager", "leave"])
async def test_permission_revoke_records_none_level(
    auth_client: httpx.AsyncClient,
    owned_session_id: str,
    request_activity_records: CapturedRecords,
    loop_reads: set[str],
    revoker: str,
) -> None:
    """A manager's revoke and a grantee leaving both record the "none" level."""
    await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 1},
        headers={"X-Forwarded-Email": OWNER},
    )
    request_activity_records.clear()

    resp = await auth_client.delete(
        f"/v1/sessions/{owned_session_id}/permissions/{GRANTEE}",
        headers={"X-Forwarded-Email": revoker},
    )

    assert resp.status_code == 204, resp.text
    (attributes,) = request_activity_records.named(SESSION_PERMISSION_SET)
    assert attributes["omnigent.session.root_id"] == owned_session_id
    assert attributes["omnigent.permission.level"] == "none"
    assert attributes["http.response.status_code"] == 204
    assert owned_session_id not in loop_reads


async def test_session_create_records_session_created(
    client: httpx.AsyncClient, request_activity_records: CapturedRecords, loop_reads: set[str]
) -> None:
    """A bundled create and a create from its agent both record the session's harness."""
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "codex"}}
    )
    resp = await client.post("/v1/sessions", json={"agent_id": agent["id"]})

    assert resp.status_code == 201, resp.text
    bundled, created = request_activity_records.named(SESSION_CREATED)
    assert (
        bundled["omnigent.agent.id"],
        bundled["omnigent.session.agent_source"],
        bundled["omnigent.session.harness"],
        bundled["http.response.status_code"],
    ) == (agent["id"], "bundled", "codex", 201)
    assert created["session.id"] == resp.json()["id"]
    assert created["omnigent.agent.id"] == agent["id"]
    assert created["omnigent.session.is_fork"] is False
    assert created["omnigent.session.agent_source"] == "existing"
    assert created["omnigent.session.harness"] == resp.json()["harness"] == "codex"
    assert created["http.response.status_code"] == 201
    assert {bundled["session.id"], created["session.id"]}.isdisjoint(loop_reads)


async def test_rewind_records_session_created_for_the_fork(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    request_activity_records: CapturedRecords,
    loop_reads: set[str],
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        client, store, executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
    )
    second_prompt = store.list_items(source_id).data[2].id
    request_activity_records.clear()

    resp = await client.post(f"/v1/sessions/{source_id}/rewind", json={"item_id": second_prompt})

    assert resp.status_code == 200, resp.text
    (attributes,) = request_activity_records.named(SESSION_CREATED)
    assert attributes["session.id"] == resp.json()["session_id"]
    assert (
        attributes["omnigent.session.is_fork"],
        attributes["omnigent.session.harness"],
        attributes["http.response.status_code"],
    ) == (True, "claude-sdk", 200)
    assert attributes["session.id"] not in loop_reads


async def test_fork_records_session_created(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    request_activity_records: CapturedRecords,
    loop_reads: set[str],
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        client, store, executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
    )
    request_activity_records.clear()

    resp = await client.post(f"/v1/sessions/{source_id}/fork", json={})

    assert resp.status_code == 201, resp.text
    (attributes,) = request_activity_records.named(SESSION_CREATED)
    assert attributes["session.id"] == resp.json()["id"] != source_id
    assert (
        attributes["omnigent.session.is_fork"],
        attributes["omnigent.session.harness"],
        attributes["omnigent.host.type"],
        attributes["omnigent.session.has_host"],
        attributes["http.response.status_code"],
    ) == (True, "claude-sdk", "external", False, 201)
    # A fork copies a session rather than choosing an agent.
    assert "omnigent.session.agent_source" not in attributes
    assert attributes["session.id"] not in loop_reads


async def test_model_change_records_model_set(
    client: httpx.AsyncClient, db_uri: str, request_activity_records: CapturedRecords
) -> None:
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    SqlAlchemyConversationStore(db_uri).update_conversation(
        session_id, model_override="gpt-5.6-luna"
    )
    request_activity_records.clear()

    resp = await client.patch(f"/v1/sessions/{session_id}", json={"model_override": "gpt-5.6-sol"})

    assert resp.status_code == 200, resp.text
    (attributes,) = request_activity_records.named(SESSION_MODEL_SET)
    assert attributes == {
        "session.id": session_id,
        "http.response.status_code": 200,
        "omnigent.session.root_id": session_id,
        "omnigent.session.is_sub_agent": False,
        "omnigent.model.change": "set",
        "omnigent.model.id": "gpt-5.6-sol",
        "omnigent.model.previous_id": "gpt-5.6-luna",
        "omnigent.session.created_with_smart_routing": False,
        "omnigent.model.silent": False,
    }


async def test_silent_model_change_records_nothing(
    client: httpx.AsyncClient, request_activity_records: CapturedRecords
) -> None:
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    request_activity_records.clear()

    resp = await client.patch(
        f"/v1/sessions/{session_id}", json={"model_override": "gpt-5.6-sol", "silent": True}
    )

    assert resp.status_code == 200, resp.text
    assert request_activity_records.named(SESSION_MODEL_SET) == []


async def test_shell_failure_records_shell_run_with_status(
    client: httpx.AsyncClient,
    comment_session_id: str,
    request_activity_records: CapturedRecords,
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
            json={"command": "echo café"},
        )

    assert resp.status_code == 409, resp.text
    (attributes,) = request_activity_records.named(SHELL_RUN)
    assert attributes == {
        "session.id": comment_session_id,
        "http.response.status_code": 409,
        "omnigent.environment.id": "env_probe",
        # Characters, not UTF-8 bytes (which would be 10).
        "omnigent.shell.command_length": 9,
        "omnigent.shell.succeeded": False,
    }


async def test_interrupt_records_event_created(
    client: httpx.AsyncClient,
    comment_session_id: str,
    request_activity_records: CapturedRecords,
) -> None:
    resp = await client.post(
        f"/v1/sessions/{comment_session_id}/events",
        json={"type": "interrupt", "data": {}},
    )

    assert resp.status_code == 202, resp.text
    (attributes,) = request_activity_records.named(EVENT_CREATED)
    assert attributes["session.id"] == comment_session_id
    assert attributes["omnigent.event.kind"] == "interrupt"
    # The size the client sent.
    assert attributes["omnigent.event.input_bytes"] == len(resp.request.content)
    assert attributes["http.response.status_code"] == 202


async def test_approval_records_event_created(
    client: httpx.AsyncClient,
    comment_session_id: str,
    request_activity_records: CapturedRecords,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An approval is recorded once its verdict is delivered, with no policy verdict."""
    resolve = AsyncMock()
    monkeypatch.setattr(routes_events, "_resolve_elicitation", resolve)

    resp = await client.post(
        f"/v1/sessions/{comment_session_id}/events",
        json={"type": "approval", "data": {"elicitation_id": "elicit_1", "action": "accept"}},
    )

    assert resp.status_code == 202, resp.text
    resolve.assert_awaited_once()
    (attributes,) = request_activity_records.named(EVENT_CREATED)
    assert attributes["session.id"] == comment_session_id
    assert attributes["omnigent.event.kind"] == "approval"
    assert "omnigent.policy.verdict" not in attributes
    assert attributes["http.response.status_code"] == 202


@pytest.mark.parametrize(
    ("policy_result", "verdict"),
    [({"verdict": "deny", "reason": "test policy"}, "deny"), (None, "allow")],
)
async def test_slash_command_records_its_input_policy_verdict(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    request_activity_records: CapturedRecords,
    monkeypatch: pytest.MonkeyPatch,
    policy_result: dict[str, str] | None,
    verdict: str,
) -> None:
    """A slash command's record carries the input policy's verdict, denied or let through."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = await create_placed_session(client, store)
    policy = AsyncMock(return_value=policy_result)
    monkeypatch.setattr(routes_events, "_evaluate_input_policy", policy)
    monkeypatch.setattr(routes_events, "_persist_policy_deny_sentinel", AsyncMock())
    # The runner resolves the skill's text; stand in for that dispatch.
    dispatch = AsyncMock(return_value="item_skill")
    monkeypatch.setattr(routes_events, "_dispatch_skill_slash_command_to_runner", dispatch)
    request_activity_records.clear()

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "slash_command", "data": {"kind": "skill", "name": "review"}},
    )

    assert resp.status_code == 202, resp.text
    policy.assert_awaited_once()
    assert resp.json().get("denied", False) is (verdict == "deny")
    assert dispatch.await_count == (verdict == "allow")
    (attributes,) = request_activity_records.named(EVENT_CREATED)
    assert attributes["session.id"] == session_id
    assert attributes["omnigent.event.kind"] == "slash_command"
    assert attributes["omnigent.policy.verdict"] == verdict
    assert attributes["http.response.status_code"] == 202


async def test_records_off_do_not_encode_a_user_message(
    client: httpx.AsyncClient,
    comment_session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    records_off: None,
) -> None:
    """With records off, an input is not re-encoded to size a record."""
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
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """A streamed turn records its timing and tool-call count when it completes."""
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

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["session.id"] == session.id
    # The terminal response's id, so a turn seen elsewhere too can be counted once.
    assert attributes["gen_ai.response.id"] == "turn"
    assert attributes["omnigent.turn.final_status"] == "completed"
    assert attributes["omnigent.turn.tool_call_count"] == 1
    duration_ms = attributes["omnigent.turn.duration_ms"]
    assert isinstance(duration_ms, int) and duration_ms >= 0
    assert isinstance(attributes["omnigent.turn.time_to_first_token_ms"], int)


@pytest.mark.asyncio
async def test_undelivered_failure_without_response_id_records_no_turn(
    db_uri: str, request_activity_records: CapturedRecords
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

    assert request_activity_records.named(TURN_COMPLETED) == []


@pytest.mark.asyncio
async def test_native_turn_without_in_progress_leaves_timing_off(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """A turn that never arms the timers leaves its timing unknown, not 0."""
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

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["omnigent.turn.final_status"] == "completed"
    assert [key for key in _TIMING_KEYS if key in attributes] == []


@pytest.mark.asyncio
async def test_relay_turn_timing_spans_every_response_of_the_turn(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """A turn with two responses records one duration, first token and tool count.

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

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["omnigent.turn.tool_call_count"] == 3
    assert attributes["omnigent.turn.duration_ms"] >= int(pause_s * 1000)
    assert (
        attributes["omnigent.turn.time_to_first_token_ms"]
        < attributes["omnigent.turn.duration_ms"]
    )
