"""Guard cited router answers, cross-replica delivery, privacy and first-answer ownership."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from asgiref.testing import ApplicationCommunicator
from starlette.requests import Request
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
from omnigent.server.session_live_state import settle_pending_count_writes
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.host_store import HostStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_endpoints import (
    _COST_GUARD_SOFT_GUARDRAILS,
    _evaluate_tool,
)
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
from tests.server.test_factory_tools import _rpc, _session_of, _with_tools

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
    published = max(
        (
            pending_elicitations.published_at_for(sid, p["elicitation_id"]) or 0
            for sid in pending_elicitations.pending_session_ids()
            for p in pending_elicitations.snapshot_for(sid)
        ),
        default=0,
    )
    await poll_until_async(lambda: now_epoch() > published, timeout_s=3)
    response = await board.client.post(
        f"/v1/projects/{project or board.project}/tickets/{ticket or board.ticket}/comments",
        headers=headers or HEADERS,
        json={"text": "I approve this exact action."},
    )
    assert response.status_code == 200, response.text
    event = response.json()["comment"]
    return {"kind": "ticket_comment", "ticket_id": ticket or board.ticket, "event_id": event["id"]}


def _park(board, kind="permission", *, target=None, elicitation_id=None):
    target = target or board.target
    eid = elicitation_id or "elicit_" + uuid.uuid4().hex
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
    response = await _rpc(
        board.client,
        board.lead,
        "tools/call",
        {"name": "session_prompt_answer", "arguments": {**args, "action": action, **extra}},
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    output = result["content"][0]["text"]
    with contextlib.suppress(json.JSONDecodeError):
        output = json.loads(output)
    return bool(result.get("isError")), output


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
    changes = []
    stop = board.app.state.factory.on_ticket_events(changes.append)
    try:
        error, result = await _answer(board, args, "accept", citation=citation)
    finally:
        stop()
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
        emitted = [event for change in changes for event in change.events]
        assert [e.payload["outcome"] for e in emitted] == ["delivery_unknown"]
        assert event.payload["outcome"] == "accepted"
        records = board.app.state.factory.conversation_store.list_items(board.target).data
        record = next(item for item in records if item.type == "resource_event")
        assert record.data.resource == {
            "action": "accept",
            "actor": {
                "user_id": HEADERS["X-Forwarded-Email"],
                "session_id": board.lead[ORCHESTRATION_SOURCE_HEADER],
            },
        }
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


@pytest.mark.parametrize(
    "kind,action",
    [("permission", "decline"), ("mcp", "cancel"), ("url", "decline"), ("unknown", "cancel")],
)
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
    assert error and result["outcome"] == ("expired" if state == "expired" else "stale"), result
    assert not future.done()
    assert _harness_pre_resolved_elicitations.get(args["elicitation_id"]) is None


@asynccontextmanager
async def _tunnel(
    client,
    headers,
    *,
    lose_receipt=False,
    network_fault=None,
    network_restored=None,
    request_gate=None,
    on_resolve_receipt=None,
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
        if request_gate is not None and scope["path"].endswith(request_gate[0]):
            request_gate[1].set()
            await request_gate[2].wait()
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

            async def receipt(message):
                if (
                    on_resolve_receipt is not None
                    and scope["path"].endswith("/resolve")
                    and message["type"] == "http.response.start"
                    and message["status"] == 200
                ):
                    on_resolve_receipt()
                await send(message)

            await runner(scope, receive, receipt)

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


@asynccontextmanager
async def _uds_server(app, path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await poll_until_async(lambda: server.started)
        yield path
    finally:
        server.should_exit = True
        await task
        sock.close()


@contextlib.contextmanager
def _record_lineage_reads(db_uri):
    """Distinguish single-session lineage SQL from transcript/batched reads."""
    reads: list[str] = []
    owned = ContextVar("lineage_sql", default=False)
    engine = get_or_create_engine(db_uri)

    def record(_conn, _cursor, sql, *_args):
        if (
            owned.get()
            and (current_query_name() or "").endswith(".select_conversation_by_id")
            and sql.lstrip().upper().startswith("SELECT")
        ):
            reads.append(sql)

    sa.event.listen(engine, "before_cursor_execute", record)
    token = owned.set(True)
    try:
        yield reads
    finally:
        owned.reset(token)
        sa.event.remove(engine, "before_cursor_execute", record)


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
        "uds-host-routed",
        "unavailable-unmarked",
        "worst",
    ],
)
async def test_cross_host_child_journey(client_for, db_uri, replicas, request, tmp_path):  # noqa: F811
    """Route an inherited child answer through the private plane and the real runner tunnel."""
    board = await _board(client_for, db_uri)
    source = board.app
    local = replicas in ("same", "worst")
    target_client = board.client if local else client_for("factory")
    store = source.state.factory.conversation_store
    parent = board.target
    for _ in range(31 if replicas == "worst" else 1):
        child = _agent_in(db_uri, None, parent_session_id=parent, sub_agent_name="worker")
        parent = child[ORCHESTRATION_SOURCE_HEADER]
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
    citation = None
    if replicas == "worst":
        args["ticket_ids"] = []
        for _ in range(10):
            ticket = await _ticket(board.client, board.project)
            linked = await board.client.put(
                f"/v1/projects/{board.project}/tickets/{ticket}/sessions/{board.target}",
                headers=HEADERS,
                json={},
            )
            assert linked.status_code == 200, linked.text
            args["ticket_ids"].append(ticket)
        citation = await _citation(board)
    plane = None
    stack = contextlib.AsyncExitStack()
    if not local:
        private = create_session_plane_app(
            target_client._transport.app, auth=SharedTokenAuth(TOKEN)
        )
        if replicas == "old-receiver":
            private.router.routes[:] = []
        source_private = create_session_plane_app(source, auth=SharedTokenAuth(TOKEN))

        async def ingress(scope, receive, send):
            if replicas in ("unavailable", "unavailable-unmarked"):
                await JSONResponse(
                    {"error": "unavailable", "delivery_refused": replicas == "unavailable"},
                    status_code=503,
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
        elif replicas == "uds-host-routed":
            await plane.aclose()
            plane = HttpTurnDelivery(
                token=TOKEN,
                host_routed=True,
                transport=httpx.AsyncHTTPTransport(uds=str(tmp_path / "plane.sock")),
            )
        source.state.turn_delivery = plane
    receipts: list[int] = []
    lineage_reads: list[str] = []
    try:
        async with _tunnel(
            target_client,
            child,
            lose_receipt=replicas == "lost-receipt",
            network_fault=replicas,
            on_resolve_receipt=lambda: receipts.append(len(lineage_reads)),
        ):
            await settle_pending_count_writes()
            assert store.get_conversation(child_id).project_id is None
            if not local:
                assert not source.state.runner_router.runner_is_online(
                    store.get_conversation(child_id).runner_id
                )
            with (
                _record_lineage_reads(db_uri) as lineage_reads,
                recorded_statements(db_uri, own_work_only=True) as statements,
            ):
                if replicas == "uds-host-routed":
                    # The receiver inherits this operation's SQL recording context.
                    await stack.enter_async_context(_uds_server(ingress, tmp_path / "plane.sock"))
                error, result = await _answer(
                    board, args, "accept", content={"value": "chosen"}, citation=citation
                )
            # Initial authorization reads exist; publication must add no second traversal.
            assert lineage_reads
            for offset in receipts:
                assert not lineage_reads[offset:], lineage_reads[offset:]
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
                "same": (64, 8, 86),
                "remote": (66, 8, 90),
                "old-receiver": (42, 0, 52),
                "lost-receipt": (65, 2, 84),
                "connect-error": (65, 3, 84),
                "runner-old": (65, 3, 84),
                "unavailable": (42, 0, 52),
                "unavailable-unmarked": (42, 0, 52),
                "uds": (39, 0, 46),
                "uds-host-routed": (62, 8, 82),
                "worst": (278, 68, 320),
            }
            if db_uri.startswith("sqlite:") and replicas in budgets:
                assert all(
                    actual <= ceiling
                    for actual, ceiling in zip(
                        (selects, writes, control), budgets[replicas], strict=True
                    )
                )
            expected = {
                "old-receiver": "unsupported",
                "lost-receipt": "delivery_unknown",
                "connect-error": "not_delivered",
                "runner-old": "unsupported",
                "unavailable": "not_delivered",
                "unavailable-unmarked": "delivery_unknown",
                "uds": "unsupported",
            }
            assert error is (replicas in expected), result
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
            elif replicas in ("old-receiver", "unavailable-unmarked"):
                assert not wait.done()
            else:
                verdict = await wait
                assert verdict.approved and verdict.content == {"value": "chosen"}
            if replicas == "lost-receipt":
                error, retry = await _answer(board, args, "accept", content={"value": "again"})
                assert error and retry["outcome"] == "stale", retry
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
        await stack.aclose()


@pytest.mark.parametrize("entry", ["url", "event"])
async def test_ui_and_router_have_one_winner(client_for, db_uri, entry):  # noqa: F811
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
            (
                f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve"
                if entry == "url"
                else f"/v1/sessions/{board.target}/events"
            ),
            headers=HEADERS,
            json=(
                {"action": "accept"}
                if entry == "url"
                else {
                    "type": "approval",
                    "data": {"elicitation_id": args["elicitation_id"], "action": "accept"},
                }
            ),
        )
        assert (
            response.status_code == 409
            and response.headers["Retry-After"] == "2"
            and response.json()["error"]["code"] == "parent_answer_in_flight"
            and not future.done()
        )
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
        "owner-off",
    ],
)
async def test_receiver_rechecks_authority(client_for, db_uri, change):  # noqa: F811
    """Trusted plane delivery cannot retain authority or evidence that has since changed."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    citation = await _citation(board)
    body = _plane_body(board, args, citation=citation)
    store = board.app.state.factory.conversation_store
    if change == "owner-off":
        from omnigent.server.feature_flags import Feature, FeatureFlags

        class OwnerOff(FeatureFlags):
            def enabled_for(self, feature, user_id):
                return (
                    False
                    if feature == Feature.FACTORY and user_id == body.principal_id
                    else super().enabled_for(feature, user_id)
                )

        board.app.state.feature_flags = OwnerOff(board.app.state.feature_flags.enabled_features)
    elif change == "workspace":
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
        with recorded_statements(db_uri, own_work_only=True) as statements:
            response = await client.post(
                SESSION_PROMPT_ANSWER_PATH,
                headers={PLANE_TOKEN_HEADER: TOKEN},
                json=body.model_dump(),
            )
    if change == "owner-off":
        assert not any("conversation" in sql.lower() for sql in statements), statements
        assert not any(map(is_write_statement, statements))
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


@pytest.mark.parametrize("native", [False, True], ids=["resolved", "native-sending"])
async def test_mirror_resolves_only_real_child(client_for, db_uri, native):  # noqa: F811
    """A role's mirrored prompt uses its child's generation, waiter and audit identity."""
    board = await _board(client_for, db_uri)
    child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
    child_id = child[ORCHESTRATION_SOURCE_HEADER]
    args, future = _park(board, "mcp", target=child_id)
    params = {**QUESTION, **({"native_delivery": {"state": "pending"}} if native else {})}
    if native:
        session_stream.publish(
            child_id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": args["elicitation_id"],
                "params": params,
            },
        )
        args["generation"] = pending_elicitations.snapshot_for(child_id, include_generation=True)[
            0
        ]["generation"]
    session_stream.publish(
        board.target,
        {
            "type": "response.elicitation_request",
            "elicitation_id": args["elicitation_id"],
            "params": {**params, "target_session_id": child_id},
        },
    )
    snapshot = pending_elicitations.snapshot_for(board.target, include_generation=True)[0]
    assert snapshot["generation"] == args["generation"]
    args["session_id"] = board.target
    sending: list[int] = []
    lineage_reads: list[str] = []

    def observe(session_id, event):
        if previous_observer is not None:
            previous_observer(session_id, event)
        if (
            session_id == child_id
            and event.get("params", {}).get("native_delivery", {}).get("state") == "sending"
        ):
            sending.append(len(lineage_reads))

    previous_observer = pending_elicitations.set_elicitation_observer(observe)
    try:
        with _record_lineage_reads(db_uri) as lineage_reads:
            error, result = await _answer(board, args, "accept", content={"value": "chosen"})
    finally:
        pending_elicitations.set_elicitation_observer(previous_observer)
    assert not error and result["outcome"] == "accepted", result
    assert (await future).content == {"value": "chosen"}
    if native:
        assert sending
        assert lineage_reads and not lineage_reads[sending[0] :], lineage_reads[sending[0] :]
        mirrored = pending_elicitations.lookup(
            args["elicitation_id"], conversation_id=board.target
        )
        assert mirrored[1]["params"]["native_delivery"]["state"] == "sending"
    else:
        assert (
            pending_elicitations.lookup(args["elicitation_id"], conversation_id=child_id) is None
        )
    event = board.app.state.factory.tickets.list_events(board.project, board.ticket).items[-1]
    assert event.payload["target_session_id"] == child_id


@pytest.mark.parametrize(
    "case", ["before", "same-second", "reused", "republished", "missing-time"]
)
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
    if case in ("before", "same-second"):
        with get_or_create_engine(db_uri).begin() as conn:
            conn.execute(
                sa.update(SqlProjectTicketEvent)
                .where(SqlProjectTicketEvent.id == citation["event_id"])
                .values(
                    created_at=pending_elicitations.published_at_for(
                        board.target, args["elicitation_id"]
                    )
                    - (case == "before")
                )
            )
    elif case == "republished":
        session_stream.publish(
            board.target,
            {
                "type": "response.elicitation_request",
                "elicitation_id": args["elicitation_id"],
                "params": {**PERMISSION, "message": "A changed action"},
            },
        )
        replacement = pending_elicitations.snapshot_for(board.target, include_generation=True)[0]
        assert replacement["generation"] != args["generation"]
        args["generation"] = replacement["generation"]
    elif case == "missing-time":
        from omnigent.factory.session_prompts import CitationRefusal
        from omnigent.factory.session_prompts import _citation as verify_citation

        # Resolution removes the trusted publish time through the real event path.
        session_stream.publish(
            board.target,
            {"type": "response.elicitation_resolved", "elicitation_id": args["elicitation_id"]},
        )
        factory = board.app.state.factory
        with pytest.raises(CitationRefusal) as refused:
            verify_citation(
                factory,
                factory.project(board.project),
                SessionPromptAnswer(**args, action="accept", citation=citation),
            )
        assert refused.value.reply.reason_code == "citation_publish_time_missing"
        assert not future.done()
        return
    else:
        error, first = await _answer(board, args, "accept", citation=citation)
        assert not error and first["outcome"] == "accepted", first
        assert (await future).action == "accept"
        args, future = other
    if case == "reused":
        for event_id in (
            citation["event_id"].upper(),
            str(uuid.UUID(citation["event_id"])),
            str(uuid.UUID(citation["event_id"])).upper(),
        ):
            alternate = {
                **citation,
                "ticket_id": str(uuid.UUID(citation["ticket_id"])).upper(),
                "event_id": event_id,
            }
            error, result = await _answer(board, args, "accept", citation=alternate)
            assert error and result == {"outcome": "refused", "reason_code": "citation_reused"}
            assert not future.done()
    error, result = await _answer(board, args, "accept", citation=citation)
    reasons = {
        "before": "citation_before_prompt",
        "same-second": "citation_before_prompt",
        "reused": "citation_reused",
        "republished": "citation_before_prompt",
    }
    assert error and result == {"outcome": "refused", "reason_code": reasons[case]}, result
    assert not future.done()


async def test_live_flag_read_does_not_hold_project_write_lock(client_for, db_uri):  # noqa: F811
    """A slow external flag provider can write another project ticket before returning."""
    from omnigent.server.feature_flags import Feature, FeatureFlags

    board = await _board(client_for, db_uri)
    other = await _ticket(board.client, board.project)
    tickets = board.app.state.factory.tickets
    before = tickets.get_ticket(board.project, other).updated_at
    original = board.app.state.feature_flags

    class WritingFlagProvider(FeatureFlags):
        def enabled_for(self, feature, user_id):
            if feature == Feature.FACTORY:
                with sqlite3.connect(db_uri.removeprefix("sqlite:///"), timeout=0.1) as conn:
                    conn.execute(
                        "UPDATE project_tickets SET updated_at = updated_at + 1 WHERE id = ?",
                        (uuid.UUID(other).bytes,),
                    )
            return super().enabled_for(feature, user_id)

    board.app.state.feature_flags = WritingFlagProvider(original.enabled_features)
    args, future = _park(board, "mcp")
    try:
        error, result = await _answer(board, args, "accept", content={"value": "chosen"})
        assert not error and result["outcome"] == "accepted", result
        assert (await future).content == {"value": "chosen"}
        assert tickets.get_ticket(board.project, other).updated_at > before
    finally:
        board.app.state.feature_flags = original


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


@pytest.mark.parametrize("point", ["before_cursor_execute", "after_cursor_execute"])
@pytest.mark.parametrize("fault", ["once", "always"])
async def test_receipt_failure_does_not_change_acceptance(
    client_for,  # noqa: F811
    db_uri,
    caplog,
    fault,
    point,
):
    """A failed receipt update cannot disguise a confirmed approval as failed delivery."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "mcp")

    failed = False

    def fail_receipt(_conn, _cursor, sql, *_args):
        nonlocal failed
        if (
            current_query_name() == "omnigent.factory.ticket_store.finish_prompt_answer"
            and (point == "before_cursor_execute" or is_write_statement(sql))
            and (fault == "always" or not failed)
        ):
            failed = True
            raise sqlite3.OperationalError("external database receipt write failed")

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, point, fail_receipt)
    try:
        error, result = await _answer(board, args, "accept", content={"value": "chosen"})
    finally:
        sa.event.remove(engine, point, fail_receipt)
    assert not error and result["outcome"] == "accepted", result
    assert (await future).content == {"value": "chosen"}
    audits = [
        e
        for e in board.app.state.factory.tickets.list_events(board.project, board.ticket).items
        if e.payload.get("type") == "prompt_answer"
    ]
    assert len(audits) == 1 and audits[0].payload["outcome"] == (
        "accepted" if fault == "once" else "delivery_unknown"
    )
    assert board.target in caplog.text and args["elicitation_id"] in caplog.text
    assert "OperationalError" in caplog.text
    assert "external database receipt write failed" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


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


@pytest.mark.parametrize("entry", ["url", "event"])
async def test_factory_off_ui_loser_cannot_consume_policy_writes(client_for, db_uri, entry):  # noqa: F811
    """Concurrent UI answers apply deferred policy writes only through their winning claim."""
    from omnigent.policies.builtins.cost import _ASK_APPROVED_KEY
    from omnigent.server.routes._sessions.common import _pending_policy_ask_writes

    client = client_for("")
    client.headers.update(HEADERS)
    agent = await create_test_agent(
        client, user=HEADERS["X-Forwarded-Email"], guardrails=_COST_GUARD_SOFT_GUARDRAILS
    )
    headers = _agent_in(db_uri, None, agent_id=agent["id"])
    sid = headers[ORCHESTRATION_SOURCE_HEADER]
    store = client._transport.app.state.factory.conversation_store
    store.set_session_usage(sid, {"total_cost_usd": 0.1})
    verdict = await _evaluate_tool(client, sid)
    assert verdict["verdict"] == "pending", verdict
    eid = verdict["elicitation_id"]
    wait = asyncio.create_task(
        pending_approvals.wait_for_user_verdict(
            elicitation_id=eid, conversation_id=sid, publish_event=session_stream.publish
        )
    )
    await poll_until_async(lambda: pending_approvals.has_pending(sid))
    started, release = asyncio.Event(), asyncio.Event()
    path = (
        f"/v1/sessions/{sid}/elicitations/{eid}/resolve"
        if entry == "url"
        else f"/v1/sessions/{sid}/events"
    )
    verdict_data = {"action": "accept"}
    body = (
        verdict_data
        if entry == "url"
        else {"type": "approval", "data": {"elicitation_id": eid, **verdict_data}}
    )
    winner = None
    try:
        async with _tunnel(client, headers, request_gate=("/events", started, release)):
            winner = asyncio.create_task(client.post(path, json=body))
            await asyncio.wait_for(started.wait(), 5)
            loser = await client.post(path, json=body)
            assert loser.status_code == 409, loser.text
            assert loser.headers["Retry-After"] == "2"
            assert loser.json()["error"]["code"] == "parent_answer_in_flight"
            assert eid in _pending_policy_ask_writes
            assert (store.get_conversation(sid).session_state or {}).get(_ASK_APPROVED_KEY) is None
            assert not wait.done()
            release.set()
            response = await winner
            assert response.status_code == 202, response.text
            assert (await wait).approved
        assert eid not in _pending_policy_ask_writes
        assert (store.get_conversation(sid).session_state or {})[_ASK_APPROVED_KEY] == 0.05
        assert (await _evaluate_tool(client, sid))["verdict"] == "allow"
    finally:
        release.set()
        if winner is not None:
            await winner
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)


@pytest.mark.parametrize("entry", ["url", "event"])
async def test_rejected_claim_holder_keeps_the_valid_contender_pending(client_for, db_uri, entry):  # noqa: F811
    """A failed fingerprint check cannot acknowledge a concurrent decline that never sent."""
    from tests.runtime.test_subagent_block_notifier import _held_claim_hop

    board = await _board(client_for, db_uri)
    args, future = _park(board)
    sid, eid = board.target, args["elicitation_id"]
    session_stream.publish(
        sid,
        {
            "type": "response.elicitation_request",
            "elicitation_id": eid,
            "params": {
                **PERMISSION,
                "phase": "codex_command_approval",
                "approval_request_fingerprint": "current",
            },
        },
    )
    client = client_for("")
    path = (
        f"/v1/sessions/{sid}/elicitations/{eid}/resolve"
        if entry == "url"
        else f"/v1/sessions/{sid}/events"
    )

    def body(verdict):
        return (
            verdict
            if entry == "url"
            else {"type": "approval", "data": {"elicitation_id": eid, **verdict}}
        )

    async with _held_claim_hop() as (entered, resume):
        winner = asyncio.create_task(
            client.post(
                path,
                headers=HEADERS,
                json=body(
                    {
                        "action": "accept",
                        "content": {"remember": True, "request_fingerprint": "obsolete"},
                    }
                ),
            )
        )
        try:
            await poll_until_async(entered.is_set)
            loser = await client.post(path, headers=HEADERS, json=body({"action": "decline"}))
            assert loser.status_code == 409, loser.text
            assert loser.headers["Retry-After"] == "2"
            assert loser.json()["error"]["code"] == "parent_answer_in_flight"
            assert not future.done()
        finally:
            resume.set()
            rejected = await winner
        assert rejected.status_code == 400, rejected.text
        assert "approval changed" in rejected.json()["error"]["message"]
        assert not future.done() and not pending_elicitations._answer_claims
    retried = await client.post(path, headers=HEADERS, json=body({"action": "decline"}))
    assert retried.status_code == 202, retried.text
    assert (await future).action == "decline"
    assert pending_elicitations.lookup(eid, conversation_id=sid) is None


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
            assert error is (outcome != "accepted") and result == {"outcome": outcome}, result
            if outcome == "not_delivered":
                assert not waits[0].done()
                restored.set()
                error, result = await _answer(board, prompts[0], "accept", citation=citation)
                assert not error and result == {"outcome": "accepted"}, result
            assert (await asyncio.wait_for(waits[0], timeout=10)).approved
            error, result = await _answer(board, prompts[1], "accept", citation=citation)
            assert error and result == {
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


async def test_audit_commit_past_deadline_releases_citation(client_for, db_uri):  # noqa: F811
    """An unsent audit that commits after cancellation releases its durable consent reservation."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    citation = await _citation(board)
    deadline = time.time() + 1.0
    body = _plane_body(board, args, citation=citation).model_copy(
        update={"deadline_epoch": deadline}
    )
    entered, release = threading.Event(), threading.Event()

    def slow_commit(_conn):
        if current_query_name() == "omnigent.factory.ticket_store.record_prompt_answer":
            entered.set()
            assert release.wait(5), "audit commit was not released"

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "commit", slow_commit)
    private = create_session_plane_app(board.app, auth=SharedTokenAuth(TOKEN))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=private), base_url="http://plane"
        ) as client:
            task = asyncio.create_task(
                client.post(
                    SESSION_PROMPT_ANSWER_PATH,
                    headers={PLANE_TOKEN_HEADER: TOKEN},
                    json=body.model_dump(),
                )
            )
            assert await asyncio.to_thread(entered.wait, 5)
            await poll_until_async(lambda: time.time() > deadline + 0.05)
            release.set()
            response = await task
        assert response.status_code == 200 and response.json() == {"outcome": "not_delivered"}
        audits = [
            e
            for e in board.app.state.factory.tickets.list_events(board.project, board.ticket).items
            if e.payload.get("type") == "prompt_answer"
        ]
        assert [e.payload["outcome"] for e in audits] == ["not_delivered"]
        assert not future.done()
        error, result = await _answer(board, args, "accept", citation=citation)
        assert not error and result["outcome"] == "accepted", result
        assert (await future).action == "accept"
    finally:
        release.set()
        sa.event.remove(engine, "commit", slow_commit)


@pytest.mark.parametrize("delivered", [True, False], ids=["runner-accepts", "connect-error"])
async def test_hook_is_unreachable_while_reaping(client_for, db_uri, delivered):  # noqa: F811
    """A timed-out long-poll cannot accept a router verdict during its awaited cleanup."""
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    board = await _board(client_for, db_uri)
    eid = "elicit_claude_" + uuid.uuid4().hex
    reaping = asyncio.get_running_loop().create_future()
    finish_reaping = asyncio.Event()

    async def held_receive():
        # The ASGI peer delays cancellation acknowledgement while the hook reaps it.
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            reaping.set_result(
                (eid in _harness_elicitation_registry, eid in _harness_elicitation_owners)
            )
            await finish_reaping.wait()
            raise

    hook = asyncio.create_task(
        _publish_and_wait_for_harness_elicitation(
            Request({"type": "http"}, receive=held_receive),
            session_id=board.target,
            params=ElicitationRequestParams.model_validate(PERMISSION),
            timeout_s=3,
            conversation_store=board.app.state.factory.conversation_store,
            elicitation_id=eid,
        )
    )
    await poll_until_async(lambda: eid in _harness_elicitation_registry)
    args = {
        "session_id": board.target,
        "elicitation_id": eid,
        "generation": pending_elicitations.snapshot_for(board.target, include_generation=True)[0][
            "generation"
        ],
        "ticket_ids": [board.ticket],
    }
    citation = await _citation(board)
    entered, release = threading.Event(), threading.Event()

    def audit_barrier(_conn):
        if current_query_name() == "omnigent.factory.ticket_store.record_prompt_answer":
            entered.set()
            assert release.wait(5), "audit commit was not released"

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "commit", audit_barrier)
    wait = asyncio.create_task(
        pending_approvals.wait_for_user_verdict(
            elicitation_id=eid, conversation_id=board.target, publish_event=session_stream.publish
        )
    )
    await poll_until_async(lambda: pending_approvals.has_pending(board.target))
    answer = None
    try:
        async with _tunnel(
            board.client, board.worker, network_fault=None if delivered else "connect-error"
        ):
            answer = asyncio.create_task(_answer(board, args, "accept", citation=citation))
            assert await asyncio.to_thread(entered.wait, 5)
            assert await asyncio.wait_for(reaping, 5) == (False, False)
            release.set()
            error, result = await answer
            assert error is not delivered
            assert result == {"outcome": "accepted" if delivered else "not_delivered"}, result
            events = board.app.state.factory.tickets.list_events(board.project, board.ticket).items
            assert [
                e.payload["outcome"] for e in events if e.payload.get("type") == "prompt_answer"
            ] == [result["outcome"]]
            records = board.app.state.factory.conversation_store.list_items(board.target).data
            assert sum(item.type == "resource_event" for item in records) == int(delivered)
            if delivered:
                assert (await wait).approved
            else:
                assert not wait.done()
    finally:
        release.set()
        finish_reaping.set()
        if answer is not None:
            await answer
        assert await hook is None
        sa.event.remove(engine, "commit", audit_barrier)
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)


@pytest.mark.parametrize(
    "delivered,repark",
    [(True, False), (False, False), (True, True)],
    ids=["runner-accepts", "connect-error", "repark-during-post"],
)
async def test_hook_disconnect_during_audit_uses_runner(client_for, db_uri, delivered, repark):  # noqa: F811
    """A vanished hook needs a real runner receipt before consent or attribution is consumed."""
    board = await _board(client_for, db_uri)
    eid = "elicit_claude_" + uuid.uuid4().hex
    path = f"/v1/sessions/{board.target}/hooks/permission-request"
    hook = ApplicationCommunicator(
        board.app,
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(key.lower().encode(), value.encode()) for key, value in HEADERS.items()]
            + [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        },
    )
    await hook.send_input(
        {
            "type": "http.request",
            "body": json.dumps({"tool_name": "Bash", "_omnigent_elicitation_id": eid}).encode(),
            "more_body": False,
        }
    )
    await poll_until_async(
        lambda: pending_elicitations.lookup(eid, conversation_id=board.target) is not None
    )
    args = {
        "session_id": board.target,
        "elicitation_id": eid,
        "generation": pending_elicitations.snapshot_for(board.target, include_generation=True)[0][
            "generation"
        ],
        "ticket_ids": [board.ticket],
    }
    citation = await _citation(board)
    entered, release = threading.Event(), threading.Event()

    def audit_barrier(_conn):
        if (
            current_query_name() == "omnigent.factory.ticket_store.record_prompt_answer"
            and not entered.is_set()
        ):
            entered.set()
            assert release.wait(5), "audit commit was not released"

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "commit", audit_barrier)
    restored = asyncio.Event()
    post_started, post_release = asyncio.Event(), asyncio.Event()
    wait = asyncio.create_task(
        pending_approvals.wait_for_user_verdict(
            elicitation_id=eid,
            conversation_id=board.target,
            publish_event=session_stream.publish,
        )
    )
    await poll_until_async(lambda: pending_approvals.has_pending(board.target))
    task = None
    retry = None
    try:
        async with _tunnel(
            board.client,
            board.worker,
            network_fault=None if delivered else "connect-error",
            network_restored=restored,
            request_gate=("/resolve", post_started, post_release) if repark else None,
        ):
            task = asyncio.create_task(_answer(board, args, "accept", citation=citation))
            assert await asyncio.to_thread(entered.wait, 5)
            await hook.send_input({"type": "http.disconnect"})
            start = await hook.receive_output(timeout=5)
            assert start["type"] == "http.response.start" and start["status"] == 200
            end = await hook.receive_output(timeout=5)
            assert end["type"] == "http.response.body" and end["body"] == b""
            await hook.wait(timeout=5)
            assert eid not in _harness_elicitation_registry
            assert pending_elicitations.generation_is_current(
                board.target, eid, args["generation"]
            )
            release.set()
            if repark:
                await asyncio.wait_for(post_started.wait(), 5)
                retry = asyncio.create_task(
                    board.client.post(
                        path,
                        headers=HEADERS,
                        json={"tool_name": "Bash", "_omnigent_elicitation_id": eid},
                    )
                )
                await poll_until_async(lambda: eid in _harness_elicitation_registry)
                post_release.set()
            error, result = await task
            assert error is not delivered
            assert result == {"outcome": "accepted" if delivered else "not_delivered"}, result
            audits = [
                event
                for event in board.app.state.factory.tickets.list_events(
                    board.project, board.ticket
                ).items
                if event.payload.get("type") == "prompt_answer"
            ]
            assert [event.payload["outcome"] for event in audits] == [result["outcome"]]
            records = [
                item
                for item in board.app.state.factory.conversation_store.list_items(
                    board.target
                ).data
                if item.type == "resource_event" and item.data.resource_id == eid
            ]
            assert len(records) == int(delivered)
            if repark:
                retried = await asyncio.wait_for(retry, 5)
                assert retried.status_code == 200 and retried.content == b""
                replay = await board.client.post(
                    path,
                    headers=HEADERS,
                    json={"tool_name": "Bash", "_omnigent_elicitation_id": eid},
                )
                assert replay.status_code == 200 and replay.content == b""
            if not delivered:
                assert not wait.done()
                assert _harness_pre_resolved_elicitations.get(eid) is None
                # A definite unsent answer leaves this owner's consent available to retry.
                restored.set()
                error, result = await _answer(board, args, "accept", citation=citation)
                assert not error and result == {"outcome": "accepted"}, result
            assert (await asyncio.wait_for(wait, 5)).approved
    finally:
        release.set()
        post_release.set()
        if task is not None:
            await task
        sa.event.remove(engine, "commit", audit_barrier)
        await hook.wait(timeout=5)
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait
        if retry is not None:
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)


async def test_prior_hook_tombstone_is_not_a_new_router_acceptance(client_for, db_uri):  # noqa: F811
    """A prior UI verdict cannot acknowledge a later undelivered router approval."""
    board = await _board(client_for, db_uri)
    eid = "elicit_claude_" + uuid.uuid4().hex
    args, first = _park(board, elicitation_id=eid)
    response = await board.client.post(
        f"/v1/sessions/{board.target}/elicitations/{eid}/resolve",
        headers=HEADERS,
        json={"action": "decline"},
    )
    assert response.status_code == 202 and (await first).action == "decline"
    # A stale local waiter must not inherit acceptance from an older verdict receipt.
    args, future = _park(board, elicitation_id=eid)
    retry, other = _park(board)
    citation = await _citation(board)
    error, result = await _answer(board, args, "accept", citation=citation)
    assert error and result == {"outcome": "stale"}, result
    assert not future.done()
    audits = [
        event
        for event in board.app.state.factory.tickets.list_events(board.project, board.ticket).items
        if event.payload.get("type") == "prompt_answer"
    ]
    assert [event.payload["outcome"] for event in audits] == ["stale"]
    assert not [
        item
        for item in board.app.state.factory.conversation_store.list_items(board.target).data
        if item.type == "resource_event"
    ]
    error, result = await _answer(board, retry, "accept", citation=citation)
    assert not error and result == {"outcome": "accepted"}, result
    assert (await other).action == "accept"


async def test_two_router_requests_reserve_one_citation(client_for, db_uri):  # noqa: F811
    """Concurrent router requests cannot spend the same owner's consent on two prompts."""
    board = await _board(client_for, db_uri)
    first, second = _park(board), _park(board)
    citation = await _citation(board)
    alternate = {
        **citation,
        "ticket_id": str(uuid.UUID(citation["ticket_id"])).upper(),
        "event_id": str(uuid.UUID(citation["event_id"])).upper(),
    }
    replies = await asyncio.gather(
        _answer(board, first[0], "accept", citation=citation),
        _answer(board, second[0], "accept", citation=alternate),
    )
    assert sorted(result["outcome"] for _, result in replies) == ["accepted", "refused"]
    assert next(result for error, result in replies if error)["reason_code"] == "citation_reused"
    assert sum(future.done() for _, future in (first, second)) == 1
    audits = [
        e
        for e in board.app.state.factory.tickets.list_events(board.project, board.ticket).items
        if e.payload.get("type") == "prompt_answer"
    ]
    assert len(audits) == 1 and audits[0].payload["outcome"] == "accepted"
    assert audits[0].payload["citation"] == citation


@pytest.mark.parametrize("features", ["", "factory"])
async def test_session_generations_stay_behind_factory(client_for, db_uri, features):  # noqa: F811
    """Factory-off snapshots retain main's pending prompt shape without generation metadata."""
    board = await _board(client_for, db_uri)
    _park(board)
    client = client_for(features)
    response = await client.get(f"/v1/sessions/{board.target}", headers=HEADERS)
    assert response.status_code == 200, response.text
    prompt = response.json()["pending_elicitations"][0]
    assert ("generation" in prompt) is bool(features)
    if not features:
        assert prompt == pending_elicitations.snapshot_for(board.target)[0]
        assert "generation" not in prompt


@pytest.mark.parametrize(
    "action,fault",
    [
        ("accept", None),
        ("decline", None),
        ("cancel", None),
        ("accept", "attribution"),
        ("accept", "stash"),
        ("accept", "slow-stash"),
        ("accept", "cancel-stash"),
        ("accept", "slow-publish"),
        ("accept", "cancel-publish"),
        ("accept", "local-slow-publish"),
        ("accept", "local-cancel-publish"),
        ("accept", "lost-receipt"),
        ("accept", "connect-error"),
    ],
)
async def test_router_relay_policy_checkpoint(client_for, db_uri, action, fault, caplog):  # noqa: F811
    """The target replica commits approved relay checkpoints and discards declined writes."""
    from omnigent.policies.builtins.cost import _ASK_APPROVED_KEY
    from omnigent.server.routes._sessions.common import _pending_policy_ask_writes

    board = await _board(client_for, db_uri)
    target_client = client_for("factory")
    target_client.headers.update(HEADERS)
    store = board.app.state.factory.conversation_store
    agent = await create_test_agent(
        board.client,
        user=HEADERS["X-Forwarded-Email"],
        guardrails=_COST_GUARD_SOFT_GUARDRAILS,
    )
    board.worker = _agent_in(
        db_uri, None, parent_session_id=board.target, sub_agent_name="worker", agent_id=agent["id"]
    )
    store.set_session_usage(board.target, {"total_cost_usd": 0.1})
    verdict = await _evaluate_tool(target_client, board.target)
    assert verdict["verdict"] == "pending", verdict
    eid = verdict["elicitation_id"]
    args = {
        "session_id": board.target,
        "elicitation_id": eid,
        "ticket_ids": [board.ticket],
        "generation": pending_elicitations.snapshot_for(board.target, include_generation=True)[0][
            "generation"
        ],
    }
    other = _park(board, target=board.target) if fault in ("attribution", "stash") else None
    citation = await _citation(board) if action == "accept" else None
    root_id = store.get_conversation(board.target).root_conversation_id
    engine = get_or_create_engine(db_uri)
    if fault in ("attribution", "stash"):
        if fault == "attribution":
            trigger = f"""CREATE TRIGGER deny_bookkeeping BEFORE INSERT ON conversation_items
                WHEN NEW.conversation_id = X'{board.target}' AND NEW.type = 8
                BEGIN SELECT RAISE(ABORT, 'resource insert denied'); END"""
        else:
            trigger = f"""CREATE TRIGGER deny_bookkeeping
                BEFORE UPDATE OF session_state ON omnigent_conversation_metadata
                WHEN OLD.id = X'{root_id}'
                BEGIN SELECT RAISE(ABORT, 'checkpoint write denied'); END"""
        with engine.begin() as conn:
            conn.exec_driver_sql(trigger)
    entered, release = threading.Event(), threading.Event()
    answer_context = ContextVar("answer_context", default=False)
    publication_fault = fault is not None and fault.endswith("publish")
    local = fault is not None and fault.startswith("local-")
    cancellation = fault is not None and "cancel-" in fault
    delayed = publication_fault or fault in ("slow-stash", "cancel-stash")

    def slow_checkpoint(_conn, _cursor, sql, *_args):
        if not entered.is_set() and sql.startswith(
            "UPDATE omnigent_conversation_metadata SET session_state"
        ):
            entered.set()
            assert release.wait(5), "checkpoint write was not released"

    def slow_publication(session_id, event):
        if previous_observer is not None:
            previous_observer(session_id, event)
        if (
            not entered.is_set()
            and answer_context.get()
            and session_id == board.target
            and event.get("type") == "response.elicitation_resolved"
        ):
            entered.set()
            assert release.wait(5), "publication was not released"

    previous_observer = None
    if publication_fault:
        # Stall an actual notification consumer, independent of ancestry discovery SQL.
        previous_observer = pending_elicitations.set_elicitation_observer(slow_publication)
    elif delayed:
        sa.event.listen(engine, "before_cursor_execute", slow_checkpoint)

    def runner_events(session_id, event):
        if fault != "lost-receipt" or event.get("type") != "response.elicitation_resolved":
            session_stream.publish(session_id, event)

    private = create_session_plane_app(target_client._transport.app, auth=SharedTokenAuth(TOKEN))
    plane = HttpTurnDelivery(
        token=TOKEN, host_routed=True, transport=httpx.ASGITransport(app=private)
    )
    board.app.state.turn_delivery = plane
    if local:
        wait = asyncio.get_running_loop().create_future()
        _harness_elicitation_registry[eid] = wait
        _harness_elicitation_owners[eid] = board.target
    else:
        wait = asyncio.create_task(
            pending_approvals.wait_for_user_verdict(
                elicitation_id=eid,
                conversation_id=board.target,
                publish_event=runner_events,
            )
        )
        await poll_until_async(lambda: pending_approvals.has_pending(board.target))
    try:
        async with _tunnel(
            target_client, board.worker, lose_receipt=fault == "lost-receipt", network_fault=fault
        ):
            if delayed:
                body = _plane_body(board, args, citation=citation).model_copy(
                    update={"deadline_epoch": time.time() + (10 if cancellation else 1.0)}
                )
                token = answer_context.set(True)
                if cancellation:
                    from omnigent.planes.inprocess import InProcessTurnDelivery

                    receiver = InProcessTurnDelivery(target_client._transport.app, None)
                    task = asyncio.create_task(receiver.answer_prompt(body))
                else:
                    task = asyncio.create_task(plane.answer_prompt(body))
                answer_context.reset(token)
                assert await asyncio.to_thread(entered.wait, 5)
                if cancellation:
                    task.cancel()
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    assert task.cancelled()
                else:
                    await poll_until_async(lambda: time.time() > body.deadline_epoch + 0.05)
                    release.set()
                    result = (await task).model_dump()
                    error = result["outcome"] != "accepted"
            else:
                error, result = await _answer(board, args, action, citation=citation)
            if fault in ("lost-receipt", "connect-error"):
                outcome = "delivery_unknown" if fault == "lost-receipt" else "not_delivered"
                assert error and result["outcome"] == outcome, result
                assert eid in _pending_policy_ask_writes
                ui_action = "accept" if fault == "lost-receipt" else "cancel"
                ui = await target_client.post(
                    f"/v1/sessions/{board.target}/elicitations/{eid}/resolve",
                    headers=HEADERS,
                    json={"action": ui_action},
                )
                assert ui.status_code == 202, ui.text
                action = ui_action
            elif not cancellation:
                assert not error and result["outcome"] == "accepted", result
            verdict = await wait
            if local:
                assert verdict.action == action
            else:
                assert verdict.approved is (action == "accept")
            assert pending_elicitations.lookup(eid, conversation_id=board.target) is None
            if fault in ("attribution", "stash"):
                assert board.target in caplog.text and eid in caplog.text
                retry_error, retry = await _answer(board, args, action, citation=citation)
                assert retry_error and retry["outcome"] == "stale", retry
                audits = [
                    e
                    for e in board.app.state.factory.tickets.list_events(
                        board.project, board.ticket
                    ).items
                    if e.payload.get("type") == "prompt_answer"
                ]
                assert len(audits) == 1 and audits[0].payload["outcome"] == "accepted"
                reuse_error, reuse = await _answer(board, other[0], "accept", citation=citation)
                assert reuse_error and reuse["reason_code"] == "citation_reused", reuse
                assert not other[1].done()
        assert eid not in _pending_policy_ask_writes
        if delayed:
            audits = [
                e
                for e in board.app.state.factory.tickets.list_events(
                    board.project, board.ticket
                ).items
                if e.payload.get("type") == "prompt_answer"
            ]
            assert len(audits) == 1 and audits[0].payload["outcome"] == "accepted"
            records = [
                item.data
                for item in store.list_items(board.target).data
                if item.type == "resource_event" and item.data.resource_id == eid
            ]
            assert len(records) == 1 and records[0].resource == {
                "action": "accept",
                "actor": {
                    "user_id": HEADERS["X-Forwarded-Email"],
                    "session_id": board.lead[ORCHESTRATION_SOURCE_HEADER],
                },
            }
        state = store.get_conversation(root_id).session_state or {}
        assert state.get(_ASK_APPROVED_KEY) == (
            0.05 if action == "accept" and fault != "stash" else None
        )
        if fault != "stash":
            assert (await _evaluate_tool(target_client, board.target))["verdict"] == (
                "allow" if action == "accept" else "pending"
            )
    finally:
        release.set()
        if fault in ("attribution", "stash"):
            with engine.begin() as conn:
                conn.exec_driver_sql("DROP TRIGGER deny_bookkeeping")
        if publication_fault:
            pending_elicitations.set_elicitation_observer(previous_observer)
        elif delayed:
            sa.event.remove(engine, "before_cursor_execute", slow_checkpoint)
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait
        await plane.aclose()


async def test_lineage_free_snapshot_does_not_read_factory_availability(client_for, db_uri):  # noqa: F811
    """Unfiled root snapshots retain main's shape without reading the Factory flag source."""
    from omnigent.server.feature_flags import Feature, FeatureFlags

    client = client_for("")
    headers = _agent_in(db_uri, None)
    board = Board(client, "", headers, headers, "")
    _park(board, "mcp")
    reads = []

    class RecordingFlags(FeatureFlags):
        def may_be_enabled(self, feature):
            if feature == Feature.FACTORY:
                reads.append(feature)
            return super().may_be_enabled(feature)

    client._transport.app.state.feature_flags = RecordingFlags()
    response = await client.get(f"/v1/sessions/{board.target}", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert reads == []
    assert response.json()["pending_elicitations"] == pending_elicitations.snapshot_for(
        board.target
    )
    assert "generation" not in response.json()["pending_elicitations"][0]


async def test_content_bounds_reject_before_delivery(client_for, db_uri):  # noqa: F811
    """Oversized strings, keys, lists and aggregate answers cannot reach a live prompt."""
    from omnigent.planes.api import PROMPT_ANSWER_CONTENT_LIMIT

    board = await _board(client_for, db_uri)
    args, future = _park(board, "mcp")
    error, result = await _answer(
        board, args, "accept", content={"value": "x" * (PROMPT_ANSWER_CONTENT_LIMIT + 1)}
    )
    assert error and "Question answer is too large" in str(result)
    assert not future.done()
    assert not [
        event
        for event in board.app.state.factory.tickets.list_events(board.project, board.ticket).items
        if event.payload.get("type") == "prompt_answer"
    ]


@pytest.mark.parametrize(
    "phase,cancel",
    [("authorize", False), ("generation_is_current", False), ("generation_is_current", True)],
)
async def test_snapshot_lock_cannot_stall_prompt_answer_loop(client_for, db_uri, phase, cancel):  # noqa: F811
    """Real snapshot copying may delay an answer, but cannot block the loop or strand consent."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    armed, held, release, loop_blocked = (threading.Event() for _ in range(4))
    waiting = asyncio.Event()
    loop = asyncio.get_running_loop()
    owner_thread = threading.get_ident()
    original_lock = pending_elicitations._lock
    previous_executor = loop._default_executor
    selected_lock = threading.Lock()
    selected = False
    snapshot = None

    class SnapshotMessage(str):
        def __deepcopy__(self, memo):
            if armed.is_set():
                held.set()
                assert release.wait(10), "The test must release the snapshot reader"
            return self

    class ObservedLock:
        def __enter__(self):
            if held.is_set() and not release.is_set():
                loop.call_soon_threadsafe(waiting.set)
                if threading.get_ident() == owner_thread:
                    # An old synchronous acquisition must fail the test without hanging it.
                    loop_blocked.set()
                    release.set()
            return original_lock.__enter__()

        def __exit__(self, *values):
            return original_lock.__exit__(*values)

    copies = ThreadPoolExecutor(max_workers=1)

    class SnapshotExecutor(ThreadPoolExecutor):
        def submit(self, fn, /, *values, **kwargs):
            def run():
                nonlocal selected, snapshot
                result = fn(*values, **kwargs)
                operation = fn.args[0] if isinstance(fn, partial) else fn
                with selected_lock:
                    if selected or getattr(operation, "__name__", "") != phase:
                        return result
                    selected = True
                # Complete the actual worker job only after a real snapshot holds the lock.
                armed.set()
                snapshot = copies.submit(pending_elicitations.snapshot_for, board.target)
                assert held.wait(5), "Snapshot copying did not acquire the index"
                return result

            return super().submit(run)

    executor = SnapshotExecutor(max_workers=4)
    session_stream.publish(
        board.target,
        {
            "type": "response.elicitation_request",
            "elicitation_id": args["elicitation_id"],
            "params": {**PERMISSION, "message": SnapshotMessage("Question")},
        },
    )
    args["generation"] = pending_elicitations.snapshot_for(board.target, include_generation=True)[
        0
    ]["generation"]
    citation = await _citation(board)
    pending_elicitations._lock = ObservedLock()
    loop.set_default_executor(executor)
    answer = asyncio.create_task(_answer(board, args, "accept", citation=citation))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        response = await board.client.get("/health")
        assert response.status_code == 200, response.text
        assert held.is_set() and not release.is_set() and not loop_blocked.is_set()
        assert not future.done()
        if cancel:
            answer.cancel()
        release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await answer
            assert not future.done() and not pending_elicitations._answer_claims
            audits = [
                event
                for event in board.app.state.factory.tickets.list_events(
                    board.project, board.ticket
                ).items
                if event.payload.get("type") == "prompt_answer"
            ]
            assert [event.payload["outcome"] for event in audits] == ["not_delivered"]
            error, result = await _answer(board, args, "accept", citation=citation)
        else:
            error, result = await answer
        assert not error and result["outcome"] == "accepted", result
        assert (await future).action == "accept"
    finally:
        release.set()
        await asyncio.gather(answer, return_exceptions=True)
        if snapshot is not None:
            snapshot.result(timeout=5)
        loop.set_default_executor(previous_executor)
        executor.shutdown(wait=True)
        copies.shutdown(wait=True)
        pending_elicitations._lock = original_lock
