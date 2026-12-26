"""Guard cited router answers, cross-replica delivery, privacy and first-answer ownership."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
import pytest
import sqlalchemy as sa
from asgiref.testing import ApplicationCommunicator
from starlette.responses import JSONResponse

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.db.db_models import SqlProject, SqlProjectTicketEvent, current_workspace_id
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.factory.board_scan import SYSTEM_ACTOR
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.ticket_store import EventActor
from omnigent.planes.api import (
    PLANE_TOKEN_HEADER,
    SESSION_PROMPT_ANSWER_PATH,
    SessionPromptAnswer,
    SessionPromptAnswerRequest,
)
from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
from omnigent.planes.http_client import HttpTurnDelivery
from omnigent.runner import create_runner_app, pending_approvals
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_pre_resolved_elicitations,
)
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.host_store import HostStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.integration.test_sessions_tunnel_three_layer import (
    _forward_requests_to_runner,
    _send_hello_and_wait,
    _websocket_scope,
)
from tests.server.routes.test_factory_identity_sessions import (
    HEADERS,
    _agent_in,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import BOB, _project, _share
from tests.server.test_factory_tools import _call, _rpc, _session_of, _with_tools

pytestmark = pytest.mark.asyncio
TOKEN = "test-plane-token"
HOST = "d123456789abcdef0123456789abcdef"
PERMISSION = {
    "mode": "form",
    "message": "Private command",
    "phase": "pre_tool_use",
    "tool_name": "Bash",
}
QUESTION = {
    "mode": "form",
    "message": "Private question",
    "phase": "mcp_elicitation",
    "requestedSchema": {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    },
}
KINDS = {
    "permission": PERMISSION,
    "mcp": QUESTION,
    "codex-question": {
        "mode": "form",
        "phase": "codex_request_user_input",
        "message": "Choose",
        "ask_user_question": {
            "questions": [{"id": "0", "question": "Choose", "options": [{"label": "One"}]}]
        },
    },
    "pi-confirm": {"mode": "form", "message": "Confirm", "pi_extension_ui": {"method": "confirm"}},
    "plan": {
        "mode": "form",
        "message": "Plan",
        "phase": "pre_tool_use",
        "tool_name": "ExitPlanMode",
    },
    "codex-profile": {
        "mode": "form",
        "message": "Permissions",
        "phase": "codex_permissions_approval",
    },
    "url": {"mode": "url", "message": "External", "url": "https://example.test/consent"},
    "unknown": {"mode": "form", "message": "Unknown"},
    "unknown-schema": {**QUESTION, "phase": "future_approval_kind"},
}


@dataclass
class Board:
    client: httpx.AsyncClient
    project: str
    lead: dict[str, str]
    worker: dict[str, str]
    ticket: str

    @property
    def app(self):
        return self.client._transport.app

    @property
    def target(self):
        return self.worker[ORCHESTRATION_SOURCE_HEADER]


async def _ticket(client, project):
    response = await client.post(
        f"/v1/projects/{project}/tickets", headers=HEADERS, json={"title": "Work"}
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _board(client_for, db_uri):  # noqa: F811
    client = client_for("factory")
    _with_tools(client, db_uri)
    project, identity = await _project_with_identity(client, db_uri, factory_on=True)
    lead = _agent_in(db_uri, project)
    HostStore(db_uri).upsert_on_connect(HOST, "target-host", HEADERS["X-Forwarded-Email"])
    worker = _agent_in(db_uri, project, host_id=HOST)
    factory = client._transport.app.state.factory
    for headers, role in ((lead, LEAD_IDENTITY_UUID), (worker, identity)):
        sid, _ = _session_of(headers)
        factory.conversation_store.set_labels(sid, {PROJECT_IDENTITY_LABEL_KEY: role})
        assert factory.identities.set_active_session(project, role, sid, expected=None)
    ticket = await _ticket(client, project)
    response = await client.put(
        f"/v1/projects/{project}/tickets/{ticket}/sessions/{worker[ORCHESTRATION_SOURCE_HEADER]}",
        headers=HEADERS,
        json={},
    )
    assert response.status_code == 200, response.text
    return Board(client, project, lead, worker, ticket)


async def _citation(board, *, headers=None, ticket=None, project=None):
    response = await board.client.post(
        f"/v1/projects/{project or board.project}/tickets/{ticket or board.ticket}/comments",
        headers=headers or HEADERS,
        json={"text": "I approve this exact action."},
    )
    assert response.status_code == 200, response.text
    event = response.json()["comment"]
    return {"kind": "ticket_comment", "ticket_id": ticket or board.ticket, "event_id": event["id"]}


def _park(board, kind="permission", *, target=None):
    target = target or board.target
    eid = "elicit_" + uuid.uuid4().hex
    future = asyncio.get_running_loop().create_future()
    _harness_elicitation_registry[eid] = future
    _harness_elicitation_owners[eid] = target
    session_stream.publish(
        target,
        {
            "type": "response.elicitation_request",
            "elicitation_id": eid,
            "params": dict(KINDS[kind]),
        },
    )
    generation = next(
        event["generation"]
        for event in pending_elicitations.snapshot_for(target, include_generation=True)
        if event["elicitation_id"] == eid
    )
    return {
        "session_id": target,
        "elicitation_id": eid,
        "generation": generation,
        "ticket_ids": [board.ticket],
    }, future


async def _answer(board, args, action="decline", **extra):
    return await _call(
        board.client, board.lead, "session_prompt_answer", **args, action=action, **extra
    )


@pytest.mark.parametrize(
    "actor",
    [
        "owner",
        "agent-owner",
        "system",
        "manager",
        "other-project",
        "unlinked",
        "old",
        "future",
        "missing",
        "chat",
    ],
)
async def test_citation_provenance_grid(client_for, db_uri, actor):  # noqa: F811
    """Owner-valued agent/system attribution must not turn a comment into human permission."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    if actor == "other-project":
        project = await _project(board.client, db_uri)
        ticket = await _ticket(board.client, project)
        citation = await _citation(board, ticket=ticket, project=project)
    elif actor == "unlinked":
        citation = await _citation(board, ticket=await _ticket(board.client, board.project))
    elif actor == "system":
        event = board.app.state.factory.tickets.append_event(
            board.project,
            board.ticket,
            kind="comment",
            payload={"text": "Approved"},
            actor=EventActor(user_id=HEADERS["X-Forwarded-Email"], agent_id=SYSTEM_ACTOR),
        )
        citation = {"kind": "ticket_comment", "ticket_id": board.ticket, "event_id": event.id}
    else:
        headers = board.lead if actor == "agent-owner" else HEADERS
        if actor == "manager":
            _share(db_uri, board.project, LEVEL_MANAGE)
            headers = {"X-Forwarded-Email": BOB}
        citation = await _citation(board, headers=headers)
    if actor in ("old", "future"):
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicketEvent)
                .where(SqlProjectTicketEvent.id == citation["event_id"])
                .values(created_at=now_epoch() + (60 if actor == "future" else -86401))
            )
    if actor == "missing":
        citation["event_id"] = uuid.uuid4().hex
    if actor == "chat":
        citation = {
            "kind": "router_message",
            "ticket_id": board.ticket,
            "event_id": uuid.uuid4().hex,
        }
    error, result = await _answer(board, args, "accept", citation=citation)
    assert error is (actor != "owner"), result
    if actor == "owner":
        assert result["outcome"] == "accepted"
        verdict = await future
        assert verdict.action == "accept" and verdict.content is None and verdict.meta is None
        event = board.app.state.factory.tickets.list_events(board.project, board.ticket).items[-1]
        assert (
            event.kind == "execution"
            and event.actor.session_id == board.lead[ORCHESTRATION_SOURCE_HEADER]
        )
        assert event.payload["citation"] == citation and event.payload["content_recorded"] is False
        assert "Private" not in json.dumps(event.payload)
    else:
        assert not future.done()
        assert not [
            event
            for event in board.app.state.factory.tickets.list_events(
                board.project, board.ticket
            ).items
            if event.payload.get("type") == "prompt_answer"
        ]


@pytest.mark.parametrize(
    "actor",
    [
        "role",
        "side-chat",
        "stale-router",
        "forged-runner",
        "other-project",
        "conflicting-child",
        "capped",
        "unlinked",
    ],
)
async def test_authorization_grid(client_for, db_uri, actor):  # noqa: F811
    """Only the current router may act on linked sessions with verified project ancestry."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    store = board.app.state.factory.conversation_store
    if actor == "role":
        board.lead = board.worker
    elif actor == "side-chat":
        original = board.lead[ORCHESTRATION_SOURCE_HEADER]
        board.lead = _agent_in(db_uri, board.project)
        store.set_labels(
            board.lead[ORCHESTRATION_SOURCE_HEADER], {SIDE_CHAT_SOURCE_LABEL_KEY: original}
        )
    elif actor == "stale-router":
        board.app.state.factory.identities.set_active_session(
            board.project,
            LEAD_IDENTITY_UUID,
            _agent_in(db_uri, board.project)[ORCHESTRATION_SOURCE_HEADER],
            expected=board.lead[ORCHESTRATION_SOURCE_HEADER],
        )
    elif actor == "forged-runner":
        board.lead[RUNNER_TUNNEL_TOKEN_HEADER] = "runner-another-source"
        response = await _rpc(
            board.client,
            board.lead,
            "tools/call",
            {"name": "session_prompt_answer", "arguments": {**args, "action": "decline"}},
        )
        assert response.status_code in (403, 404) and not future.done()
        return
    elif actor in ("other-project", "conflicting-child"):
        other = await _project(board.client, db_uri)
        target = _agent_in(
            db_uri, other, parent_session_id=board.target if actor == "conflicting-child" else None
        )
        args["session_id"] = target[ORCHESTRATION_SOURCE_HEADER]
    elif actor == "capped":
        from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

        store.set_labels(board.lead[ORCHESTRATION_SOURCE_HEADER], {TURN_LEVEL_CAP_LABEL: "0"})
    else:
        args["ticket_ids"] = [await _ticket(board.client, board.project)]
    error, result = await _answer(board, args)
    assert error, result
    assert not future.done()


@pytest.mark.parametrize("kind", list(KINDS))
@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_denial_kind_grid(client_for, db_uri, kind, action):  # noqa: F811
    """Negative answers work independently of kind, confirmation policy and external URLs."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, kind)
    # The server-side hook can own a waiter even when its runner is on another host.
    error, result = await _answer(board, args, action, content={"remember": True})
    assert not error and result["outcome"] == "accepted", result
    verdict = await future
    assert verdict.action == action and verdict.content is None


@pytest.mark.parametrize(
    "kind",
    ["pi-confirm", "plan", "codex-profile", "unknown", "unknown-schema", "url", "permission"],
)
async def test_held_or_uncited_accepts(client_for, db_uri, kind):  # noqa: F811
    """Affirmative answers cannot widen permission scope or bypass citation requirements."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, kind)
    citation = await _citation(board) if kind != "permission" else None
    error, result = await _answer(board, args, "accept", citation=citation)
    assert error, result
    assert not future.done()


@pytest.mark.parametrize("kind", ["permission", "mcp", "codex-question"])
async def test_minimal_accept_payloads(client_for, db_uri, kind):  # noqa: F811
    """Permission controls and private answers never travel into ticket audit payloads."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, kind)
    citation = await _citation(board) if kind == "permission" else None
    content = {
        "value": "private-answer",
        "remember": True,
        "allow_auto_mode": True,
        "allow_all_edits": True,
        "allow_directories": True,
        "execpolicy_amendment": "unsafe",
        "amendments": ["unsafe"],
        "permission_updates": ["unsafe"],
        "updatedPermissions": "unsafe",
        "_meta": "unsafe",
    }
    error, result = await _answer(board, args, "accept", content=content, citation=citation)
    assert not error and result["outcome"] == "accepted", result
    verdict = await future
    assert verdict.content == (None if kind == "permission" else {"value": "private-answer"})
    assert verdict.meta is None
    event = board.app.state.factory.tickets.list_events(board.project, board.ticket).items[-1]
    assert "private-answer" not in json.dumps(event.payload) and "unsafe" not in json.dumps(
        event.payload
    )


@pytest.mark.parametrize("state", ["unknown-id", "unknown-generation", "answered", "expired"])
@pytest.mark.parametrize("action", ["accept", "decline"])
async def test_unknown_openings_cannot_create_verdicts(client_for, db_uri, state, action):  # noqa: F811
    """A stale Factory call cannot seed a tombstone that later approves a different waiter."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    citation = await _citation(board) if action == "accept" else None
    if state == "unknown-id":
        args["elicitation_id"] = "elicit_" + uuid.uuid4().hex
    elif state == "unknown-generation":
        args["generation"] = uuid.uuid4().hex
    else:
        if state == "expired":
            session_stream.publish(
                board.target,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": args["elicitation_id"],
                    "params": {**PERMISSION, "native_delivery": {"state": "pending"}},
                },
            )
        session_stream.publish(
            board.target,
            {
                "type": "response.elicitation_resolved",
                "elicitation_id": args["elicitation_id"],
                "reason": "unanswered" if state == "expired" else None,
            },
        )
    async with _tunnel(board.client, board.worker):
        error, result = await _answer(board, args, action, citation=citation)
    assert not error and result["outcome"] == ("expired" if state == "expired" else "stale"), (
        result
    )
    assert not future.done()
    assert _harness_pre_resolved_elicitations.get(args["elicitation_id"]) is None


@asynccontextmanager
async def _tunnel(
    client, headers, *, lose_receipt=False, network_fault=None, network_restored=None
):
    app = client._transport.app
    runner_id = app.state.factory.conversation_store.get_conversation(
        headers[ORCHESTRATION_SOURCE_HEADER]
    ).runner_id
    scope = _websocket_scope(f"/v1/runners/{runner_id}/tunnel")
    scope["headers"] = [(key.lower().encode(), value.encode()) for key, value in headers.items()]
    communicator = ApplicationCommunicator(app, scope)
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=10)
    assert accepted["type"] == "websocket.accept", accepted
    await _send_hello_and_wait(communicator, app, runner_id, harnesses=["claude-sdk"])
    manager = HarnessProcessManager()
    await manager.start()
    runner = create_runner_app(server_client=client, process_manager=manager)
    boundary_client = None
    previous_client = None
    if network_fault == "connect-error":

        async def unreachable(request):
            if request.url.path.endswith("/resolve") and not (
                network_restored is not None and network_restored.is_set()
            ):
                raise httpx.ConnectError("Connection failed before sending", request=request)
            return await httpx.ASGITransport(app=runner).handle_async_request(request)

        boundary_client = httpx.AsyncClient(
            transport=httpx.MockTransport(unreachable), base_url="http://runner"
        )
        previous_client = app.state.runner_router._clients.get(runner_id)
        app.state.runner_router._clients[runner_id] = boundary_client

    async def runner_network(scope, receive, send):
        if network_fault == "runner-old" and scope["path"].endswith("/resolve"):
            await JSONResponse({"error": "old runner"}, status_code=404)(scope, receive, send)
            return
        if lose_receipt and scope["path"].endswith("/resolve"):
            # A genuine external fault: run the request, then lose its receipt.
            async def discard(_message):
                pass

            await runner(scope, receive, discard)
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b"receipt lost"})
        else:
            await runner(scope, receive, send)

    pump = asyncio.create_task(_forward_requests_to_runner(communicator, runner_network))
    try:
        yield
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=10)
        if boundary_client is not None:
            await boundary_client.aclose()
            if previous_client is not None:
                app.state.runner_router._clients[runner_id] = previous_client
            else:
                app.state.runner_router._clients.pop(runner_id, None)
        await manager.shutdown()


@pytest.mark.parametrize(
    "replicas",
    [
        "same",
        "remote",
        "old-receiver",
        "lost-receipt",
        "connect-error",
        "runner-old",
        "unavailable",
        "uds",
    ],
)
async def test_cross_host_child_journey(client_for, db_uri, replicas, request, tmp_path):  # noqa: F811
    """Route an inherited child answer through the private plane and the real runner tunnel."""
    board = await _board(client_for, db_uri)
    source = board.app
    target_client = client_for("factory") if replicas != "same" else board.client
    store = source.state.factory.conversation_store
    child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
    child_id = child[ORCHESTRATION_SOURCE_HEADER]
    # The child inherits its role's host, but has its own runner and no project ID.
    HostStore(db_uri).upsert_on_connect(HOST, "target-host", HEADERS["X-Forwarded-Email"])
    ready = asyncio.Event()
    eid = "elicit_" + uuid.uuid4().hex

    async def published():
        session_stream.publish(
            child_id,
            {"type": "response.elicitation_request", "elicitation_id": eid, "params": QUESTION},
        )
        ready.set()

    def runner_events(session_id, event):
        if replicas != "lost-receipt" or event.get("type") != "response.elicitation_resolved":
            session_stream.publish(session_id, event)

    wait = asyncio.create_task(
        pending_approvals.wait_for_user_verdict(
            elicitation_id=eid,
            conversation_id=child_id,
            publish_event=runner_events,
            on_registered=published,
        )
    )
    await ready.wait()
    snapshot = pending_elicitations.snapshot_for(child_id, include_generation=True)[0]
    args = {
        "session_id": child_id,
        "elicitation_id": eid,
        "generation": snapshot["generation"],
        "ticket_ids": [board.ticket],
    }
    plane = None
    if replicas != "same":
        private = create_session_plane_app(
            target_client._transport.app, auth=SharedTokenAuth(TOKEN)
        )
        if replicas == "old-receiver":
            private.router.routes[:] = []
        source_private = create_session_plane_app(source, auth=SharedTokenAuth(TOKEN))

        async def ingress(scope, receive, send):
            if replicas == "unavailable":
                await JSONResponse(
                    {"error": "not admitted", "delivery_refused": True}, status_code=503
                )(scope, receive, send)
                return
            # Model the external host-sharding proxy, including a wrong-shard refusal.
            headers = dict(scope["headers"])
            selected = (
                private
                if headers.get(OMNIGENT_SLICE_KEY_HEADER.lower().encode()) == HOST.encode()
                else source_private
            )
            await selected(scope, receive, send)

        plane = HttpTurnDelivery(
            token=TOKEN, host_routed=True, transport=httpx.ASGITransport(app=ingress)
        )
        if replicas == "uds":
            await plane.aclose()
            plane = HttpTurnDelivery(
                token=TOKEN, transport=httpx.AsyncHTTPTransport(uds=str(tmp_path / "missing.sock"))
            )
        source.state.turn_delivery = plane
    try:
        async with _tunnel(
            target_client, child, lose_receipt=replicas == "lost-receipt", network_fault=replicas
        ):
            assert store.get_conversation(child_id).project_id is None
            if replicas != "same":
                assert not source.state.runner_router.runner_is_online(
                    store.get_conversation(child_id).runner_id
                )
            with recorded_statements(db_uri, own_work_only=True) as statements:
                error, result = await _answer(board, args, "accept", content={"value": "chosen"})
            selects = sum(sql.lstrip().upper().startswith("SELECT") for sql in statements)
            writes = sum(map(is_write_statement, statements))
            control = len(statements) - selects - writes
            request.node.user_properties.extend(
                [
                    ("sql_select", selects),
                    ("sql_write", writes),
                    ("sql_control", control),
                ]
            )
            budgets = {
                "same": (69, 4, 87),
                "remote": (71, 4, 91),
                "old-receiver": (42, 0, 52),
                "lost-receipt": (65, 2, 84),
            }
            if db_uri.startswith("sqlite:") and replicas in budgets:
                assert all(
                    actual <= ceiling
                    for actual, ceiling in zip(
                        (selects, writes, control), budgets[replicas], strict=True
                    )
                )
            assert not error, result
            expected = {
                "old-receiver": "unsupported",
                "lost-receipt": "delivery_unknown",
                "connect-error": "not_delivered",
                "runner-old": "unsupported",
                "unavailable": "not_delivered",
                "uds": "unsupported",
            }
            assert result["outcome"] == expected.get(replicas, "accepted")
            if replicas in ("connect-error", "runner-old", "unavailable", "uds"):
                assert not wait.done()
                with pending_elicitations.claim_answer(
                    child_id, eid, args["generation"]
                ) as claimed:
                    assert claimed
                ui = await target_client.post(
                    f"/v1/sessions/{child_id}/elicitations/{eid}/resolve",
                    headers=HEADERS,
                    json={"action": "accept", "content": {"value": "human"}},
                )
                assert ui.status_code == 202, ui.text
                assert (await asyncio.wait_for(wait, timeout=10)).content == {"value": "human"}
            elif replicas == "old-receiver":
                assert not wait.done()
            else:
                verdict = await wait
                assert verdict.approved and verdict.content == {"value": "chosen"}
            if replicas == "lost-receipt":
                error, retry = await _answer(board, args, "accept", content={"value": "again"})
                assert not error and retry["outcome"] == "stale", retry
                ui = await target_client.post(
                    f"/v1/sessions/{child_id}/elicitations/{eid}/resolve",
                    headers=HEADERS,
                    json={"action": "accept", "content": {"value": "again"}},
                )
                assert ui.status_code == 202
                events = source.state.factory.tickets.list_events(board.project, board.ticket)
                audits = [e for e in events.items if e.payload.get("type") == "prompt_answer"]
                assert len(audits) == 1 and audits[0].payload["outcome"] == "delivery_unknown"
    finally:
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait
        if plane is not None:
            await plane.aclose()


async def test_ui_and_router_have_one_winner(client_for, db_uri):  # noqa: F811
    """A UI answer cannot replace a router verdict while its audit commit is held."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    entered, release = threading.Event(), threading.Event()

    def barrier(_conn, _cursor, _sql, *_args):
        if (
            current_query_name() == "omnigent.factory.ticket_store.record_prompt_answer"
            and not entered.is_set()
        ):
            entered.set()
            assert release.wait(10), "audit barrier not released"

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", barrier)
    task = asyncio.create_task(_answer(board, args))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        response = await board.client.post(
            f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve",
            headers=HEADERS,
            json={"action": "accept"},
        )
        assert response.status_code == 202 and not future.done()
        release.set()
        error, result = await task
        assert not error and result["outcome"] == "accepted", result
        assert (await future).action == "decline"
    finally:
        release.set()
        await task
        sa.event.remove(engine, "before_cursor_execute", barrier)


def _plane_body(board, args, *, citation=None):
    source = board.app.state.factory.conversation_store.get_conversation(
        board.lead[ORCHESTRATION_SOURCE_HEADER]
    )
    return SessionPromptAnswerRequest(
        workspace_id=current_workspace_id(),
        project_id=board.project,
        source_session_id=source.id,
        source_runner_id=source.runner_id,
        principal_id=HEADERS["X-Forwarded-Email"],
        user_id=HEADERS["X-Forwarded-Email"],
        level_cap=None,
        host_id=HOST,
        answer=SessionPromptAnswer(**args, action="accept", citation=citation),
    )


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "workspace",
        "project",
        "binding",
        "runner",
        "grant",
        "cap",
        "citation",
        "generation",
    ],
)
async def test_receiver_rechecks_authority(client_for, db_uri, change):  # noqa: F811
    """Trusted plane delivery cannot retain authority or evidence that has since changed."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    citation = await _citation(board)
    body = _plane_body(board, args, citation=citation)
    store = board.app.state.factory.conversation_store
    if change == "workspace":
        body = body.model_copy(update={"workspace_id": current_workspace_id() + 1})
    elif change == "project":
        body = body.model_copy(update={"project_id": await _project(board.client, db_uri)})
    elif change == "binding":
        board.app.state.factory.identities.set_active_session(
            board.project, LEAD_IDENTITY_UUID, board.target, expected=body.source_session_id
        )
    elif change == "runner":
        store.replace_runner_id(
            body.source_session_id, uuid.uuid4().hex, expected_runner_id=body.source_runner_id
        )
    elif change == "grant":
        board.app.state.permission_store.revoke(body.principal_id, body.source_session_id)
    elif change == "cap":
        from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

        store.set_labels(body.source_session_id, {TURN_LEVEL_CAP_LABEL: "0"})
    elif change == "citation":
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                sa.update(SqlProjectTicketEvent)
                .where(SqlProjectTicketEvent.id == citation["event_id"])
                .values(created_at=now_epoch() - 86401)
            )
    elif change == "generation":
        body = body.model_copy(
            update={"answer": body.answer.model_copy(update={"generation": uuid.uuid4().hex})}
        )
    private = create_session_plane_app(board.app, auth=SharedTokenAuth(TOKEN))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=private), base_url="http://plane"
    ) as client:
        response = await client.post(
            SESSION_PROMPT_ANSWER_PATH,
            headers={PLANE_TOKEN_HEADER: TOKEN},
            json=body.model_dump(),
        )
    if change == "none":
        assert response.status_code == 200 and response.json()["outcome"] == "accepted"
        assert (await future).action == "accept"
    elif change == "generation":
        assert response.status_code == 200 and response.json()["outcome"] == "stale"
        assert not future.done()
    else:
        assert response.status_code == 403, response.text
        assert not future.done()


@pytest.mark.parametrize("change", ["age", "owner", "citation-link"])
async def test_evidence_rechecked_at_commit(client_for, db_uri, change):  # noqa: F811
    """Evidence lost after preflight must roll back the audit and leave the waiter open."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    citation = await _citation(board)
    if change == "citation-link":
        # A second linked ticket can supply a citation without being an audit destination.
        ticket = await _ticket(board.client, board.project)
        board.app.state.factory.tickets.link_session(
            board.project,
            ticket,
            board.target,
        )
        citation = await _citation(board, ticket=ticket)
    injected = False

    def change_at_write(conn, _cursor, _sql, *_args):
        nonlocal injected
        if (
            injected
            or current_query_name() != "omnigent.factory.ticket_store.record_prompt_answer"
        ):
            return
        injected = True
        if change == "age":
            conn.execute(
                sa.update(SqlProjectTicketEvent)
                .where(SqlProjectTicketEvent.id == citation["event_id"])
                .values(created_at=now_epoch() - 86401)
            )
        elif change == "owner":
            conn.execute(
                sa.update(SqlProject).where(SqlProject.id == board.project).values(user_id=BOB)
            )
        else:
            from omnigent.db.db_models import SqlProjectTicketSession

            conn.execute(
                sa.delete(SqlProjectTicketSession).where(
                    SqlProjectTicketSession.ticket_id == citation["ticket_id"]
                )
            )

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", change_at_write)
    try:
        error, result = await _answer(board, args, "accept", citation=citation)
    finally:
        sa.event.remove(engine, "before_cursor_execute", change_at_write)
    assert error, result
    assert not future.done()
    assert not [
        event
        for event in board.app.state.factory.tickets.list_events(board.project, board.ticket).items
        if event.payload.get("type") == "prompt_answer"
    ]


async def test_mirror_resolves_only_real_child(client_for, db_uri):  # noqa: F811
    """A role's mirrored prompt uses its child's generation, waiter and audit identity."""
    board = await _board(client_for, db_uri)
    child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
    child_id = child[ORCHESTRATION_SOURCE_HEADER]
    args, future = _park(board, "mcp", target=child_id)
    session_stream.publish(
        board.target,
        {
            "type": "response.elicitation_request",
            "elicitation_id": args["elicitation_id"],
            "params": {**QUESTION, "target_session_id": child_id},
        },
    )
    snapshot = pending_elicitations.snapshot_for(board.target, include_generation=True)[0]
    assert snapshot["generation"] == args["generation"]
    args["session_id"] = board.target
    error, result = await _answer(board, args, "accept", content={"value": "chosen"})
    assert not error and result["outcome"] == "accepted", result
    assert (await future).content == {"value": "chosen"}
    assert pending_elicitations.lookup(args["elicitation_id"], conversation_id=child_id) is None
    event = board.app.state.factory.tickets.list_events(board.project, board.ticket).items[-1]
    assert event.payload["target_session_id"] == child_id


@pytest.mark.parametrize("case", ["before", "reused", "missing-time"])
async def test_citation_is_bound_to_one_opening(client_for, db_uri, case):  # noqa: F811
    """A genuine owner comment cannot preauthorize future prompts or authorize two openings."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    other = _park(board) if case == "reused" else None
    if other is not None:
        another_ticket = await _ticket(board.client, board.project)
        response = await board.client.put(
            f"/v1/projects/{board.project}/tickets/{another_ticket}/sessions/{board.target}",
            headers=HEADERS,
            json={},
        )
        assert response.status_code == 200, response.text
        other[0]["ticket_ids"] = [another_ticket]
    citation = await _citation(board)
    if case == "before":
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                sa.update(SqlProjectTicketEvent)
                .where(SqlProjectTicketEvent.id == citation["event_id"])
                .values(
                    created_at=pending_elicitations.published_at_for(
                        board.target, args["elicitation_id"]
                    )
                    - 1
                )
            )
    elif case == "missing-time":
        pending_elicitations._published_at.pop((board.target, args["elicitation_id"]))
    else:
        error, first = await _answer(board, args, "accept", citation=citation)
        assert not error and first["outcome"] == "accepted", first
        assert (await future).action == "accept"
        args, future = other
    error, result = await _answer(board, args, "accept", citation=citation)
    reasons = {
        "before": "citation_before_prompt",
        "reused": "citation_reused",
        "missing-time": "citation_publish_time_missing",
    }
    assert not error and result == {"outcome": "refused", "reason_code": reasons[case]}, result
    assert not future.done()


async def test_audit_transaction_has_no_cross_connection_authorization(client_for, db_uri):  # noqa: F811
    """The project write lock covers only atomic evidence and event work on one connection."""
    import traceback

    board = await _board(client_for, db_uri)
    args, future = _park(board, "mcp")
    connections, statements = set(), []

    def observe(conn, _cursor, statement, *_args):
        if any(
            frame.name == "record_prompt_answer"
            and frame.filename.endswith("factory/ticket_store.py")
            for frame in traceback.extract_stack()
        ):
            connections.add(id(conn))
            statements.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", observe)
    try:
        error, result = await _answer(board, args, "accept", content={"value": "chosen"})
    finally:
        sa.event.remove(engine, "before_cursor_execute", observe)
    assert not error and result["outcome"] == "accepted", result
    assert (await future).content == {"value": "chosen"}
    assert len(connections) == 1
    assert sum(map(is_write_statement, statements)) == 2
    assert not any(
        "conversation" in sql.lower()
        or "project_identities" in sql.lower()
        or "permission" in sql.lower()
        for sql in statements
    )


async def test_receiver_deadline_prevents_a_late_authorization(client_for, db_uri):  # noqa: F811
    """A blocked read cannot keep the caller waiting or accept after the receiver deadline."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    body = _plane_body(board, args, citation=await _citation(board)).model_copy(
        update={"deadline_epoch": time.time() + 1.0}
    )
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def slow_read(_conn, _cursor, _sql, *_args):
        if (
            current_query_name() == "omnigent.factory.runtime.select_factory_project"
            and not entered.is_set()
        ):
            entered.set()
            try:
                assert release.wait(10)
                raise sqlite3.OperationalError("delayed external database read failed")
            finally:
                finished.set()

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", slow_read)
    private = create_session_plane_app(board.app, auth=SharedTokenAuth(TOKEN))
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=private), base_url="http://plane"
        ) as client:
            response = await asyncio.wait_for(
                client.post(
                    SESSION_PROMPT_ANSWER_PATH,
                    headers={PLANE_TOKEN_HEADER: TOKEN},
                    json=body.model_dump(),
                ),
                timeout=5,
            )
        assert response.status_code == 200 and response.json()["outcome"] == "not_delivered", (
            response.text
        )
        assert entered.is_set() and not future.done() and time.monotonic() - started < 5
        ui = await board.client.post(
            f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve",
            headers=HEADERS,
            json={"action": "decline"},
        )
        assert ui.status_code == 202 and (await future).action == "decline"
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        sa.event.remove(engine, "before_cursor_execute", slow_read)


async def test_failure_after_acceptance_is_unknown(client_for, db_uri):  # noqa: F811
    """A failed receipt update cannot disguise a delivered approval as an authorization refusal."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "mcp")

    def fail_receipt(_conn, _cursor, _sql, *_args):
        if current_query_name() == "omnigent.factory.ticket_store.finish_prompt_answer":
            raise sqlite3.OperationalError("external database receipt write failed")

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", fail_receipt)
    try:
        error, result = await _answer(board, args, "accept", content={"value": "chosen"})
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_receipt)
    assert not error and result["outcome"] == "delivery_unknown", result
    assert (await future).content == {"value": "chosen"}
    audits = [
        e
        for e in board.app.state.factory.tickets.list_events(board.project, board.ticket).items
        if e.payload.get("type") == "prompt_answer"
    ]
    assert len(audits) == 1 and audits[0].payload["outcome"] == "delivery_unknown"


async def test_duplicate_ui_answers_keep_main_status(client_for, db_uri):  # noqa: F811
    """Duplicate UI approval events retain HTTP 202 and cannot replace the first verdict."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "mcp")
    for value in ("first", "second"):
        response = await board.client.post(
            f"/v1/sessions/{board.target}/events",
            headers=HEADERS,
            json={
                "type": "approval",
                "data": {
                    "elicitation_id": args["elicitation_id"],
                    "action": "accept",
                    "content": {"value": value},
                },
            },
        )
        assert response.status_code == 202, response.text
    assert (await future).content == {"value": "first"}


@pytest.mark.parametrize("fault", ["auth", "invalid", "database"])
async def test_plane_admission_errors_are_definite(client_for, db_uri, fault):  # noqa: F811
    """Pre-delivery 401, 422 and 503 responses leave the opening available to its owner."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    body = _plane_body(board, args, citation=await _citation(board))
    private = create_session_plane_app(board.app, auth=SharedTokenAuth(TOKEN))
    engine = get_or_create_engine(db_uri)

    def failed_read(_conn, _cursor, _sql, *_args):
        if current_query_name() == "omnigent.factory.runtime.select_factory_project":
            raise sqlite3.OperationalError("external database is unavailable")

    async def network(request):
        payload = json.loads(request.content)
        if fault == "invalid":
            payload.pop("source_session_id")
        forwarded = httpx.Request(
            request.method,
            request.url,
            headers={PLANE_TOKEN_HEADER: request.headers[PLANE_TOKEN_HEADER]},
            json=payload,
        )
        return await httpx.ASGITransport(app=private).handle_async_request(forwarded)

    delivery = HttpTurnDelivery(
        token="invalid-test-token" if fault == "auth" else TOKEN,
        host_routed=True,
        transport=httpx.MockTransport(network),
    )
    if fault == "database":
        sa.event.listen(engine, "before_cursor_execute", failed_read)
    try:
        result = await delivery.answer_prompt(body)
    finally:
        if fault == "database":
            sa.event.remove(engine, "before_cursor_execute", failed_read)
        await delivery.aclose()
    assert result.outcome == "not_delivered" and not future.done()
    with pending_elicitations.claim_answer(
        board.target, args["elicitation_id"], args["generation"]
    ) as claimed:
        assert claimed
    response = await board.client.post(
        f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve",
        headers=HEADERS,
        json={"action": "decline"},
    )
    assert response.status_code == 202 and (await future).action == "decline"


async def test_non_router_cannot_probe_a_remote_target(client_for, db_uri, request):  # noqa: F811
    """A role without router authority cannot distinguish a remote target's transport state."""
    board = await _board(client_for, db_uri)
    target_client = client_for("factory")
    child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
    child_id = child[ORCHESTRATION_SOURCE_HEADER]
    ready = asyncio.Event()
    eid = "elicit_" + uuid.uuid4().hex

    async def published():
        session_stream.publish(
            child_id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": eid,
                "params": QUESTION,
            },
        )
        ready.set()

    wait = asyncio.create_task(
        pending_approvals.wait_for_user_verdict(
            elicitation_id=eid,
            conversation_id=child_id,
            publish_event=session_stream.publish,
            on_registered=published,
        )
    )
    await ready.wait()
    args = {
        "session_id": child_id,
        "elicitation_id": eid,
        "ticket_ids": [board.ticket],
        "generation": pending_elicitations.snapshot_for(child_id, include_generation=True)[0][
            "generation"
        ],
    }
    board.lead = board.worker
    try:
        async with _tunnel(target_client, child):
            with recorded_statements(db_uri, own_work_only=True) as statements:
                error, result = await _answer(board, args, "accept", content={"value": "chosen"})
            selects = sum(sql.lstrip().upper().startswith("SELECT") for sql in statements)
            writes = sum(map(is_write_statement, statements))
            request.node.user_properties.extend(
                [
                    ("sql_select", selects),
                    ("sql_write", writes),
                    ("sql_control", len(statements) - selects - writes),
                ]
            )
            assert all(
                actual <= ceiling
                for actual, ceiling in zip(
                    (selects, writes, len(statements) - selects - writes), (20, 0, 24), strict=True
                )
            )
            assert error and "Only the project's router" in result, result
            assert not wait.done()
    finally:
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait


@pytest.mark.parametrize("outcome", ["not_delivered", "accepted", "delivery_unknown"])
async def test_citation_retry_after_delivery(client_for, db_uri, outcome):  # noqa: F811
    """Definite failures release owner consent; accepted and uncertain sends consume it."""
    board = await _board(client_for, db_uri)
    waits, prompts = [], []
    restored = asyncio.Event()

    def runner_events(session_id, event):
        if outcome != "delivery_unknown" or event.get("type") != "response.elicitation_resolved":
            session_stream.publish(session_id, event)

    for _ in range(2):
        ready = asyncio.Event()
        eid = "elicit_" + uuid.uuid4().hex

        async def published(eid=eid, ready=ready):
            session_stream.publish(
                board.target,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": eid,
                    "params": PERMISSION,
                },
            )
            ready.set()

        waits.append(
            asyncio.create_task(
                pending_approvals.wait_for_user_verdict(
                    elicitation_id=eid,
                    conversation_id=board.target,
                    publish_event=runner_events,
                    on_registered=published,
                )
            )
        )
        await ready.wait()
        prompts.append(
            {
                "session_id": board.target,
                "elicitation_id": eid,
                "generation": next(
                    p["generation"]
                    for p in pending_elicitations.snapshot_for(
                        board.target, include_generation=True
                    )
                    if p["elicitation_id"] == eid
                ),
                "ticket_ids": [board.ticket],
            }
        )
    citation = await _citation(board)
    try:
        async with _tunnel(
            board.client,
            board.worker,
            network_fault="connect-error" if outcome == "not_delivered" else None,
            network_restored=restored,
            lose_receipt=outcome == "delivery_unknown",
        ):
            error, result = await _answer(board, prompts[0], "accept", citation=citation)
            assert not error and result == {"outcome": outcome}, result
            if outcome == "not_delivered":
                assert not waits[0].done()
                restored.set()
                error, result = await _answer(board, prompts[0], "accept", citation=citation)
                assert not error and result == {"outcome": "accepted"}, result
            assert (await asyncio.wait_for(waits[0], timeout=10)).approved
            error, result = await _answer(board, prompts[1], "accept", citation=citation)
            assert not error and result == {
                "outcome": "refused",
                "reason_code": "citation_reused",
            }, result
            assert not waits[1].done()
            events = board.app.state.factory.tickets.list_events(board.project, board.ticket)
            audits = [
                event for event in events.items if event.payload.get("type") == "prompt_answer"
            ]
            assert [event.payload["outcome"] for event in audits] == (
                ["not_delivered", "accepted"] if outcome == "not_delivered" else [outcome]
            )
            assert len({event.id for event in audits}) == len(audits)
            public = await board.client.get(
                f"/v1/projects/{board.project}/tickets/{board.ticket}/events", headers=HEADERS
            )
            assert public.status_code == 200, public.text
            assert "prompt_answer_reservation" not in public.text
    finally:
        for wait in waits:
            wait.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await wait
