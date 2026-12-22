"""Route-level tests that pin where the server emits request activity records.

Each test turns the records on with an in-memory logger provider, drives a real
route, and asserts the record's event name and attributes. Where a record needs
a session's row or harness, the tests also check it was not read on the event
loop.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from omnigent._wrapper_labels import CLAUDE_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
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
from tests._helpers.statements import recorded_statements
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


SessionRead = tuple[str, "tuple[str, ...] | None", bool]


@pytest.fixture()
def session_reads(monkeypatch: pytest.MonkeyPatch) -> list[SessionRead]:
    """Every session row and placement read, as (kind, label keys, on the loop).

    A record's own row read loads no labels (``label_keys=()``), or only the wrapper
    label a turn record's native check needs; the routes' own reads load other named
    labels or all of them, so those label keys tell the record's read apart.
    """
    reads: list[SessionRead] = []
    get_conversation = SqlAlchemyConversationStore.get_conversation
    get_placement = SqlAlchemyConversationStore.get_conversation_placement

    def tracked_get_conversation(
        self: SqlAlchemyConversationStore,
        session_id: str,
        *,
        label_keys: tuple[str, ...] | None = None,
    ) -> Any:
        reads.append(("conversation", label_keys, _on_event_loop()))
        return get_conversation(self, session_id, label_keys=label_keys)

    def tracked_get_placement(self: SqlAlchemyConversationStore, session_id: str) -> Any:
        reads.append(("placement", (), _on_event_loop()))
        return get_placement(self, session_id)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", tracked_get_conversation)
    monkeypatch.setattr(
        SqlAlchemyConversationStore, "get_conversation_placement", tracked_get_placement
    )
    return reads


_TURN_RECORD_LABELS = (WRAPPER_LABEL_KEY,)


def _record_reads(reads: list[SessionRead]) -> list[SessionRead]:
    """The reads only a record makes: a placement, or a row without its labels or
    with the wrapper label alone."""
    return [
        read for read in reads if read[0] == "placement" or read[1] in ((), _TURN_RECORD_LABELS)
    ]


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


async def test_permission_grant_records_permission_set(
    auth_client: httpx.AsyncClient,
    owned_session_id: str,
    request_activity_records: CapturedRecords,
    loop_reads: set[str],
    session_reads: list[SessionRead],
) -> None:
    resp = await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 1},
        headers={"X-Forwarded-Email": OWNER},
    )

    assert resp.status_code == 200, resp.text
    (attributes,) = request_activity_records.named(SESSION_PERMISSION_SET)
    assert attributes == {
        "session.id": owned_session_id,
        "http.response.status_code": 200,
        # A top-level session is its own root.
        "omnigent.session.root_id": owned_session_id,
        "omnigent.permission.level": "read",
    }
    assert owned_session_id not in loop_reads
    # The root id comes from the row the access check read; the record reads nothing.
    assert _record_reads(session_reads) == []


async def test_admin_permission_grant_reads_only_the_session_placement(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    owned_session_id: str,
    request_activity_records: CapturedRecords,
    session_reads: list[SessionRead],
) -> None:
    """An admin's access check reads no row, so the record reads only the session's
    placement, off the event loop and without its labels."""
    admin = "activity-admin@example.com"
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.ensure_user(admin)
    permission_store.set_admin(admin, True)
    reads = session_reads

    resp = await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 1},
        headers={"X-Forwarded-Email": admin},
    )

    assert resp.status_code == 200, resp.text
    (attributes,) = request_activity_records.named(SESSION_PERMISSION_SET)
    assert attributes["omnigent.session.root_id"] == owned_session_id
    assert attributes["omnigent.permission.level"] == "read"
    # The record's one read, off the loop. The route's own reads load named labels
    # only; none loads every label.
    assert _record_reads(reads) == [("placement", (), False)]
    assert [read for read in reads if read[1] is None] == []


@pytest.mark.parametrize("revoker", [OWNER, GRANTEE], ids=["manager", "leave"])
async def test_permission_revoke_records_none_level(
    auth_client: httpx.AsyncClient,
    owned_session_id: str,
    request_activity_records: CapturedRecords,
    loop_reads: set[str],
    session_reads: list[SessionRead],
    revoker: str,
) -> None:
    """A manager's revoke and a grantee leaving both record the "none" level."""
    await auth_client.put(
        f"/v1/sessions/{owned_session_id}/permissions",
        json={"user_id": GRANTEE, "level": 1},
        headers={"X-Forwarded-Email": OWNER},
    )
    request_activity_records.clear()
    session_reads.clear()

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
    # The root id comes from a row the route already read (the access check's, or
    # the leaving user's own read); the record reads nothing.
    assert _record_reads(session_reads) == []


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


async def test_user_message_records_its_attachments(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    request_activity_records: CapturedRecords,
) -> None:
    """A user message's record counts its image and file blocks."""
    session_id = await create_placed_session(client, SqlAlchemyConversationStore(db_uri))
    request_activity_records.clear()
    content = [
        {"type": "input_text", "text": "see these"},
        {"type": "input_image", "image_url": "data:image/png;base64,aGVsbG8="},
        {
            "type": "input_file",
            "filename": "notes.txt",
            "file_data": "data:text/plain;base64,aGk=",
        },
    ]

    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "data": {"role": "user", "content": content}},
    )

    assert resp.status_code == 202, resp.text
    records = request_activity_records.named(EVENT_CREATED)
    assert len(records) == 1, resp.text
    (attributes,) = records
    assert attributes["omnigent.event.kind"] == "message"
    assert attributes["omnigent.event.attachment_count"] == 2
    assert attributes["omnigent.event.has_image"] is True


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


@pytest.mark.asyncio
async def test_relay_turn_completion_carries_timing_and_tool_count(
    db_uri: str, request_activity_records: CapturedRecords, session_reads: list[SessionRead]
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
    # The relay read no row at this terminal, so the record reads it once, off the
    # loop and with only the wrapper label its native check uses.
    assert _record_reads(session_reads) == [("conversation", _TURN_RECORD_LABELS, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        {"model": "test-model", "input_tokens": 3, "output_tokens": 5},
        # No model to persist: only pricing the usage reads the row.
        {"input_tokens": 3, "output_tokens": 5},
    ],
    ids=["model-read", "usage-read"],
)
async def test_relay_turn_completion_reuses_the_relays_row(
    usage: dict[str, Any],
    db_uri: str,
    request_activity_records: CapturedRecords,
    session_reads: list[SessionRead],
) -> None:
    """When the relay reads the session at the terminal, for the model the turn
    reports or to price its usage, the record reuses that row. Every statement
    counts, not just the record's reads: the relay runs the same SQL with the
    record on as with it off."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

    store = SqlAlchemyConversationStore(db_uri)
    events = [
        {"type": "response.in_progress", "response": {"id": "turn", "model": "test"}},
        {
            "type": "response.completed",
            "response": {"id": "turn", "status": "completed", "usage": usage},
        },
        {"type": "session.status", "status": "idle"},
    ]

    async def relay_selects(records_on: bool) -> tuple[str, list[str]]:
        """Relay one turn on a new session; return its id and the tables each
        SELECT read, in order."""
        request_activity_records.served.on = records_on
        session_id = store.create_conversation().id
        release = asyncio.Event()
        release.set()
        try:
            with recorded_statements(engines=[sa.Engine]) as statements:
                await _relay_runner_stream_once(
                    session_id,
                    _ScriptedRunnerClient(release, events),
                    store,  # type: ignore[arg-type]
                )
        finally:
            session_stream.close(session_id)
        return session_id, [
            match.group(1)
            for sql in statements
            if (match := re.match(r"\s*SELECT\b.*?\bFROM\s+(\w+)", sql, re.S | re.I))
        ]

    _, selects_off = await relay_selects(records_on=False)
    assert request_activity_records.names() == []
    session_reads.clear()
    session_id, selects_on = await relay_selects(records_on=True)

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["omnigent.session.root_id"] == session_id
    assert attributes["gen_ai.usage.input_tokens"] == 3
    assert attributes["gen_ai.usage.output_tokens"] == 5
    assert _record_reads(session_reads) == []
    assert "conversations" in selects_on
    assert selects_on == selects_off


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
async def test_turn_without_in_progress_leaves_timing_off(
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
@pytest.mark.parametrize(
    ("create", "acceptance_only"),
    [
        ({"harness_override": "claude-native"}, True),
        # A terminal-first wrapper session is native by its wrapper label alone.
        ({"labels": {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_WRAPPER_VALUE}}, True),
        ({"harness_override": "claude-sdk"}, None),
        ({}, None),
    ],
    ids=["native-harness", "native-wrapper", "sdk", "unbound"],
)
async def test_relay_marks_a_native_turns_acceptance(
    create: dict[str, Any],
    acceptance_only: bool | None,
    db_uri: str,
    request_activity_records: CapturedRecords,
) -> None:
    """A native harness's completion marks its prompt being accepted, not the
    turn's end: the record is kept, with its timing up to acceptance, and carries
    ``omnigent.turn.acceptance_only``. No other turn carries it."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(**create)
    release = asyncio.Event()
    release.set()
    events = [
        {"type": "response.in_progress", "response": {"id": "turn", "model": "test"}},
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
    assert attributes.get("omnigent.turn.acceptance_only") == acceptance_only
    assert attributes["omnigent.turn.final_status"] == "completed"
    assert isinstance(attributes["omnigent.turn.duration_ms"], int)
    assert attributes["omnigent.turn.tool_call_count"] == 0


@pytest.mark.asyncio
async def test_relay_collects_no_turn_timing_while_the_record_is_off(
    db_uri: str, request_activity_records: CapturedRecords
) -> None:
    """With the record off when a turn starts, the relay arms no timers and counts
    no tool calls. Turning the record on before the turn ends shows it: the record
    then written carries no timing or tool count."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from tests.server.routes.test_sessions_runner_relay import (
        _ScriptedRunnerClient,
        _ScriptedStreamResponse,
    )

    request_activity_records.served.on = False
    terminal = 3  # the response.completed

    class _TogglingStreamResponse(_ScriptedStreamResponse):
        async def aiter_text(self):  # type: ignore[override]
            yield 'data: {"type": "session.heartbeat"}\n\n'
            await self._release.wait()
            for index, event in enumerate(self._events):
                if index == terminal:
                    request_activity_records.served.on = True
                yield f"data: {json.dumps(event)}\n\n"
            yield "data: [DONE]\n\n"

    class _TogglingRunnerClient(_ScriptedRunnerClient):
        def stream(self, method, path, *, timeout):  # type: ignore[override]
            del method, path, timeout
            return _TogglingStreamResponse(self._release, self._events)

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
            _TogglingRunnerClient(release, events),
            store,  # type: ignore[arg-type]
        )
    finally:
        session_stream.close(session.id)

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["gen_ai.response.id"] == "turn"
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
