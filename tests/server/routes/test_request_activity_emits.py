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
import time
from collections import Counter
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from omnigent._wrapper_labels import CLAUDE_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from omnigent.db.utils import generate_agent_id
from omnigent.llms import context_window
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
        bundled["omnigent.host.type"],
        bundled["omnigent.session.has_host"],
        bundled["omnigent.session.has_git_workspace"],
        bundled["http.response.status_code"],
    ) == (agent["id"], "bundled", "codex", "external", False, False, 201)
    assert created["session.id"] == resp.json()["id"]
    assert created["omnigent.agent.id"] == agent["id"]
    assert created["omnigent.session.is_fork"] is False
    assert created["omnigent.session.agent_source"] == "existing"
    assert created["omnigent.session.harness"] == resp.json()["harness"] == "codex"
    assert created["http.response.status_code"] == 201
    assert {bundled["session.id"], created["session.id"]}.isdisjoint(loop_reads)


@pytest.mark.parametrize("command", ["rewind", "clear"])
async def test_continuation_records_session_created_for_the_fork(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    request_activity_records: CapturedRecords,
    loop_reads: set[str],
    command: str,
) -> None:
    """``/rewind`` and a claude-sdk ``/clear`` record the fork they continue in, once."""
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        client, store, executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
    )
    second_prompt = store.list_items(source_id).data[2].id
    request_activity_records.clear()

    if command == "rewind":
        resp = await client.post(
            f"/v1/sessions/{source_id}/rewind", json={"item_id": second_prompt}
        )
    else:
        resp = await client.post(
            f"/v1/sessions/{source_id}/events", json={"type": "clear", "data": {}}
        )

    status = 200 if command == "rewind" else 202
    assert resp.status_code == status, resp.text
    (attributes,) = request_activity_records.named(SESSION_CREATED)
    assert attributes["session.id"] == resp.json()["session_id"] != source_id
    assert (
        attributes["omnigent.session.is_fork"],
        attributes["omnigent.session.harness"],
        attributes["omnigent.host.type"],
        attributes["http.response.status_code"],
    ) == (True, "claude-sdk", "external", status)
    assert attributes["session.id"] not in loop_reads


async def test_continuation_with_the_feature_off_runs_no_record_statement(
    client: httpx.AsyncClient,
    db_uri: str,
    live_runner: LiveRunner,
    request_activity_records: CapturedRecords,
    session_reads: list[SessionRead],
) -> None:
    """With the feature off, a ``/rewind`` runs the statements it runs with the
    feature on, less the record's one label-free read of the fork's row."""
    store = SqlAlchemyConversationStore(db_uri)

    def selected_tables(statements: list[str]) -> Counter[str]:
        return Counter(
            match.group(1)
            for sql in statements
            if (match := re.match(r"\s*SELECT\b.*?\bFROM\s+(\w+)", sql, re.S | re.I))
        )

    async def rewind(records_on: bool) -> tuple[str, Counter[str], list[SessionRead]]:
        """Rewind a new placed session; return the fork's id, the tables its
        SELECTs read, and the reads only a record makes."""
        request_activity_records.served.on = False
        source_id = await create_placed_session(
            client, store, executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
        )
        second_prompt = store.list_items(source_id).data[2].id
        request_activity_records.served.on = records_on
        session_reads.clear()
        # Only this rewind's statements: other tests' threads run on the same
        # Engine class.
        with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
            resp = await client.post(
                f"/v1/sessions/{source_id}/rewind", json={"item_id": second_prompt}
            )
        assert resp.status_code == 200, resp.text
        return resp.json()["session_id"], selected_tables(statements), _record_reads(session_reads)

    # The first rewind fills the caches every later one reuses.
    await rewind(records_on=False)
    request_activity_records.clear()
    _, selects_off, record_reads_off = await rewind(records_on=False)
    assert request_activity_records.names() == []
    fork_id, selects_on, record_reads_on = await rewind(records_on=True)
    assert len(request_activity_records.named(SESSION_CREATED)) == 1
    with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
        store.get_conversation(fork_id, label_keys=())
    row_read = selected_tables(statements)

    assert record_reads_off == []
    assert record_reads_on == [("conversation", (), False)]
    assert "conversations" in row_read
    assert selects_on - selects_off == row_read
    assert not selects_off - selects_on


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
        "omnigent.model.silent": False,
    }


async def test_model_change_records_the_override_in_force_not_the_created_one(
    client: httpx.AsyncClient, request_activity_records: CapturedRecords
) -> None:
    """The record carries the cost-control override the PATCH found, which an
    earlier PATCH can have changed since the create."""
    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "cost_control_mode_override": "on"}
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    found = []
    for override, model in (("off", "gpt-5.6-sol"), ("on", "gpt-5.6-luna")):
        resp = await client.patch(
            f"/v1/sessions/{session_id}", json={"cost_control_mode_override": override}
        )
        assert resp.status_code == 200, resp.text
        request_activity_records.clear()
        resp = await client.patch(f"/v1/sessions/{session_id}", json={"model_override": model})
        assert resp.status_code == 200, resp.text
        (attributes,) = request_activity_records.named(SESSION_MODEL_SET)
        found.append(attributes["omnigent.session.previous_cost_control_mode_override"])

    assert found == ["off", "on"]


async def test_model_change_in_a_failed_patch_records_nothing(
    client: httpx.AsyncClient, request_activity_records: CapturedRecords
) -> None:
    """A model change is recorded only when its whole PATCH succeeds: here the runner
    takes the model change, then refuses the Plan mode the same PATCH asks for."""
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
        agent = await create_test_agent(client)
        created = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "labels": {"omnigent.ui": "terminal", "omnigent.wrapper": "codex-native-ui"},
            },
        )
        assert created.status_code == 201, created.text
        request_activity_records.clear()

        resp = await client.patch(
            f"/v1/sessions/{created.json()['id']}",
            json={"model_override": "gpt-5.6-sol", "collaboration_mode": "plan"},
        )
    finally:
        await fake_runner.aclose()
        set_runner_client(None)

    assert resp.status_code == 503, resp.text
    assert forwarded == ["model_change", "plan_mode_change"]
    assert request_activity_records.named(SESSION_MODEL_SET) == []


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


class _RelayClock:
    """The relay's ``time`` module, with ``monotonic()`` reading :attr:`now`."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)

    def monotonic(self) -> float:
        return self.now


async def _relay_on_a_clock(
    session_id: str,
    store: SqlAlchemyConversationStore,
    timed_events: list[tuple[float, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    *,
    bookkeeping_s: float = 0.0,
) -> None:
    """Relay *timed_events* once, the relay's clock reading each event's time
    (seconds after the stream starts) while that event is handled.

    *bookkeeping_s* is how far the clock moves while the relay stores a turn's
    end, after its terminal event arrived."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions import orchestration
    from tests.server.routes.test_sessions_runner_relay import (
        _ScriptedRunnerClient,
        _ScriptedStreamResponse,
    )

    clock = _RelayClock()
    start = clock.now
    monkeypatch.setattr(orchestration, "time", clock)
    stored_turn_end = orchestration.notify_stored_turn_end

    async def _slow_stored_turn_end(*args: Any, **kwargs: Any) -> None:
        clock.now += bookkeeping_s
        await stored_turn_end(*args, **kwargs)

    monkeypatch.setattr(orchestration, "notify_stored_turn_end", _slow_stored_turn_end)

    class _ClockedStreamResponse(_ScriptedStreamResponse):
        async def aiter_text(self):  # type: ignore[override]
            yield 'data: {"type": "session.heartbeat"}\n\n'
            for at, event in timed_events:
                clock.now = start + at
                yield f"data: {json.dumps(event)}\n\n"
            yield "data: [DONE]\n\n"

    class _ClockedRunnerClient(_ScriptedRunnerClient):
        def stream(self, method, path, *, timeout):  # type: ignore[override]
            del method, path, timeout
            return _ClockedStreamResponse(self._release, self._events)

    release = asyncio.Event()
    release.set()
    try:
        await asyncio.wait_for(
            orchestration._relay_runner_stream_once(
                session_id,
                _ClockedRunnerClient(release, [event for _, event in timed_events]),
                store,  # type: ignore[arg-type]
            ),
            timeout=30,
        )
    finally:
        session_stream.close(session_id)


@pytest.mark.asyncio
async def test_relay_turn_completion_carries_timing_and_tool_count(
    db_uri: str,
    request_activity_records: CapturedRecords,
    session_reads: list[SessionRead],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A streamed turn records its timing and tool-call count when it completes."""
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    await _relay_on_a_clock(
        session.id,
        store,
        [
            (0.0, {"type": "response.in_progress", "response": {"id": "turn", "model": "test"}}),
            (0.25, {"type": "response.output_text.delta", "delta": "hi", "response_id": "turn"}),
            (
                0.5,
                {
                    "type": "response.output_item.done",
                    "item": {"type": "function_call", "call_id": "c1", "status": "completed"},
                },
            ),
            # A later token leaves the first token's time alone.
            (1.0, {"type": "response.output_text.delta", "delta": "!", "response_id": "turn"}),
            (
                1.5,
                {"type": "response.completed", "response": {"id": "turn", "status": "completed"}},
            ),
            (1.5, {"type": "session.status", "status": "idle"}),
        ],
        monkeypatch,
    )

    (attributes,) = request_activity_records.named(TURN_COMPLETED)
    assert attributes["session.id"] == session.id
    # The terminal response's id, so a turn seen elsewhere too can be counted once.
    assert attributes["gen_ai.response.id"] == "turn"
    assert attributes["omnigent.turn.final_status"] == "completed"
    assert attributes["omnigent.turn.tool_call_count"] == 1
    assert attributes["omnigent.turn.duration_ms"] == 1500
    assert attributes["omnigent.turn.time_to_first_token_ms"] == 250
    # The relay read no row at this terminal, so the record reads it once, off the
    # loop and with only the wrapper label its native check uses.
    assert _record_reads(session_reads) == [("conversation", _TURN_RECORD_LABELS, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("usage", "agent"),
    [
        ({"model": "test-model", "input_tokens": 3, "output_tokens": 5}, None),
        # No model to persist: only pricing the usage reads the row.
        ({"input_tokens": 3, "output_tokens": 5}, None),
        # Session triggers on and a runner-reported cost, so pricing resolves no
        # harness: the trigger's native check reads the bound agent, and the
        # record reuses its answer rather than reading the agent again.
        (
            {"model": "test-model", "input_tokens": 3, "output_tokens": 5, "cost_usd": 0.25},
            "trigger",
        ),
        # Session triggers off, a real agent and agent cache: pricing the usage at
        # catalog rates resolves the agent's harness, and the record reuses it.
        ({"model": "test-model", "input_tokens": 3, "output_tokens": 5}, "pricing"),
    ],
    ids=["model-read", "usage-read", "agent-bound-trigger", "agent-bound-pricing"],
)
async def test_relay_turn_completion_reuses_the_relays_row(
    usage: dict[str, Any],
    agent: str | None,
    client: httpx.AsyncClient,
    db_uri: str,
    request_activity_records: CapturedRecords,
    session_reads: list[SessionRead],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the relay reads the session at the terminal, for the model the turn
    reports or to price its usage, the record reuses that row. Every statement
    counts, not just the record's reads: the relay runs the same SQL with the
    record on as with it off."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once
    from omnigent.server.scheduled import session_triggers
    from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

    store = SqlAlchemyConversationStore(db_uri)
    agent_id: str | None = None
    triggered: list[str] = []
    if agent is not None:
        # A real agent, read through the server's own agent store and cache.
        agent_id = (await create_test_agent(client, name=f"activity-{agent}-agent"))["id"]
        request_activity_records.clear()  # the agent's own session create
    monkeypatch.setattr(session_triggers, "enabled", lambda: agent == "trigger")
    priced_with: list[str | None] = []
    fetch_pricing = context_window.fetch_model_pricing_with_provider

    def recording_fetch(*args: Any, **kwargs: Any) -> Any:
        priced_with.append(kwargs.get("harness"))
        return fetch_pricing(*args, **kwargs)

    monkeypatch.setattr(context_window, "fetch_model_pricing_with_provider", recording_fetch)
    monkeypatch.setattr(
        session_triggers,
        "notify",
        lambda event_type, *_args, **_kwargs: triggered.append(event_type),
    )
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
        session_id = store.create_conversation(agent_id=agent_id).id
        release = asyncio.Event()
        release.set()
        try:
            # Only this relay's statements: other tests' threads, and the
            # records-off relay's leftovers, run on the same Engine class.
            with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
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
    # With session triggers on, both relays told them of the turn, so both made the
    # native check.
    assert triggered == (["turn.completed", "turn.completed"] if agent == "trigger" else [])
    if agent is not None:
        # The relay read the bound agent, and the record added no read of it.
        assert "agents" in selects_on
    if agent == "pricing":
        # Catalog pricing got the bound agent's harness on both relays.
        assert priced_with == ["claude-sdk", "claude-sdk"]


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


_PRICED_USAGE = {"model": "test-model", "input_tokens": 3, "output_tokens": 5}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("create", "usage", "acceptance_only"),
    [
        ({"harness_override": "claude-native"}, None, True),
        # A terminal-first wrapper session is native by its wrapper label alone.
        ({"labels": {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_WRAPPER_VALUE}}, None, True),
        ({"harness_override": "claude-sdk"}, None, None),
        ({}, None, None),
        # Pricing the turn's usage resolves the harness; the record reuses it.
        ({"harness_override": "claude-native"}, _PRICED_USAGE, True),
        # Pricing resolves only the "auto" sentinel; the wrapper label names the pane.
        (
            {
                "harness_override": "auto",
                "labels": {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_WRAPPER_VALUE},
            },
            _PRICED_USAGE,
            True,
        ),
        # Pricing resolves no harness here, so the record still reads the wrapper label.
        ({"labels": {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_WRAPPER_VALUE}}, _PRICED_USAGE, True),
    ],
    ids=[
        "native-harness",
        "native-wrapper",
        "sdk",
        "unbound",
        "native-priced",
        "auto-priced",
        "wrapper-priced",
    ],
)
async def test_relay_marks_a_native_turns_acceptance(
    create: dict[str, Any],
    usage: dict[str, Any] | None,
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
    completed = {"id": "turn", "status": "completed", **({"usage": usage} if usage else {})}
    events = [
        {"type": "response.in_progress", "response": {"id": "turn", "model": "test"}},
        {"type": "response.completed", "response": completed},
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
    db_uri: str, request_activity_records: CapturedRecords, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn with two responses records one duration, first token and tool count.

    The timer arms on the first response.in_progress and is not re-armed by the
    second, so duration and first token are measured from the first in_progress
    (a re-armed timer would report 1000 ms) and every tool call is counted once,
    though a call awaiting approval or still running is reported again when it
    completes. The next turn arms its own timer and counts only its own calls.
    A turn ends when its terminal event arrives: the 7 s the relay then spends
    storing the turn's end is not part of it (else 10000 ms and 8000 ms).
    """

    def _call(call_id: str, status: str) -> dict[str, Any]:
        return {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": call_id, "status": status},
        }

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    await _relay_on_a_clock(
        session.id,
        store,
        [
            (0.0, {"type": "response.in_progress", "response": {"id": "r1", "model": "test"}}),
            (0.25, {"type": "response.output_text.delta", "delta": "hi", "response_id": "r1"}),
            (0.5, _call("c1", "action_required")),
            (1.0, _call("c1", "completed")),
            (2.0, {"type": "response.in_progress", "response": {"id": "r2", "model": "test"}}),
            # r2's first token is not the turn's first token.
            (2.25, {"type": "response.output_text.delta", "delta": "on", "response_id": "r2"}),
            (2.5, _call("c2", "in_progress")),
            (2.75, _call("c2", "completed")),
            (2.9, _call("c3", "completed")),
            (3.0, {"type": "response.completed", "response": {"id": "r2", "status": "completed"}}),
            (4.0, {"type": "response.in_progress", "response": {"id": "r3", "model": "test"}}),
            (4.5, {"type": "response.output_text.delta", "delta": "ok", "response_id": "r3"}),
            (4.75, _call("c4", "completed")),
            (5.0, {"type": "response.completed", "response": {"id": "r3", "status": "completed"}}),
            (5.0, {"type": "session.status", "status": "idle"}),
        ],
        monkeypatch,
        bookkeeping_s=7.0,
    )

    first, second = request_activity_records.named(TURN_COMPLETED)
    assert (
        first["omnigent.turn.tool_call_count"],
        first["omnigent.turn.duration_ms"],
        first["omnigent.turn.time_to_first_token_ms"],
    ) == (3, 3000, 250)
    assert (
        second["omnigent.turn.tool_call_count"],
        second["omnigent.turn.duration_ms"],
        second["omnigent.turn.time_to_first_token_ms"],
    ) == (1, 1000, 500)
