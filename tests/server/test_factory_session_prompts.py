"""Guard router authority, cross-replica delivery, privacy and first-answer ownership."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar, copy_context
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
from omnigent.db.db_models import current_workspace_id
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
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
from omnigent.server.auth import LEVEL_READ
from omnigent.server.session_live_state import settle_pending_count_writes
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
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
from tests.server.routes.test_factory_routes import _project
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
MCP_FORM = {
    "mode": "form",
    "message": "Private question",
    "phase": "mcp_elicitation",
    "requestedSchema": {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    },
}
QUESTION = {
    **MCP_FORM,
    "phase": "codex_request_user_input",
    "ask_user_question": {
        "questions": [{"id": "value", "question": "Choose", "options": [{"label": "One"}]}]
    },
}
KINDS = {
    "permission": PERMISSION,
    "question": QUESTION,
    "patch": {**PERMISSION, "tool_name": "Edit"},
    "codex-command": {**PERMISSION, "phase": "codex_command_approval"},
    "codex-file": {**PERMISSION, "phase": "codex_file_change_approval"},
    "codex-patch": {**PERMISSION, "phase": "codex_apply_patch_approval"},
    "workflow": {**QUESTION, "phase": "workflow_request_input"},
    "mcp-default": {**MCP_FORM, "phase": None},
    "mcp": MCP_FORM,
    "codex-mcp": {**MCP_FORM, "phase": "codex_mcp_elicitation"},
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

    @property
    def app(self):
        return self.client._transport.app

    @property
    def target(self):
        return self.worker[ORCHESTRATION_SOURCE_HEADER]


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
    return Board(client, project, lead, worker)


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
    }, future


async def _answer(board, args, action="decline", **extra):
    if action == "accept":
        extra.setdefault("content", {"value": "chosen"})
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
        "self",
        "role",
        "side-chat",
        "stale-router",
        "forged-runner",
        "other-project",
        "conflicting-child",
        "capped",
    ],
)
async def test_authorization_grid(client_for, db_uri, actor):  # noqa: F811
    """Only the current router may act on project sessions with verified project ancestry."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    store = board.app.state.factory.conversation_store
    if actor == "self":
        args, future = _park(board, target=board.lead[ORCHESTRATION_SOURCE_HEADER])
    elif actor == "role":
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
        assert response.status_code == 404, response.text
        assert response.json()["error"] == {
            "code": "not_found",
            "message": "Conversation not found",
        }
        assert not future.done()
        return
    elif actor in ("other-project", "conflicting-child"):
        other = await _project(board.client, db_uri)
        target = _agent_in(
            db_uri, other, parent_session_id=board.target if actor == "conflicting-child" else None
        )
        if actor == "conflicting-child":
            target = _agent_in(
                db_uri, board.project, parent_session_id=target[ORCHESTRATION_SOURCE_HEADER]
            )
        args["session_id"] = target[ORCHESTRATION_SOURCE_HEADER]
    elif actor == "capped":
        from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

        store.set_labels(
            board.lead[ORCHESTRATION_SOURCE_HEADER], {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)}
        )
    error, result = await _answer(board, args)
    expected = {
        "self": "The router cannot answer its own session prompts",
        "role": "Only the project's router can answer its session prompts",
        "side-chat": "Only the project's router can answer its session prompts",
        "stale-router": "Only the project's router can answer its session prompts",
        "other-project": "The target session is outside this Factory project",
        "conflicting-child": "The target session is outside this Factory project",
        "capped": "Answering a prompt needs edit access to the project",
    }
    assert error and result == expected[actor], result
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
    [
        "permission",
        "patch",
        "codex-command",
        "codex-file",
        "codex-patch",
        "workflow",
        "mcp-default",
        "mcp",
        "codex-mcp",
        "pi-confirm",
        "plan",
        "codex-profile",
        "unknown",
        "unknown-schema",
        "url",
    ],
)
@pytest.mark.parametrize("denial", ["decline", "cancel"])
async def test_unsupported_accepts(client_for, db_uri, kind, denial):  # noqa: F811
    """Approval producers require a person while negative answers remain deliverable."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, kind)
    error, result = await _answer(board, args, "accept", content={"value": "One"})
    assert error and result == "This prompt cannot be accepted by the router; answer it in person"
    assert not future.done()
    error, result = await _answer(board, args, denial)
    assert not error and result["outcome"] == "accepted", result
    verdict = await future
    assert verdict.action == denial and verdict.content is None


@pytest.mark.parametrize("target", ["role", "router-child"])
async def test_permission_accept_refused_at_edit(client_for, db_uri, target):  # noqa: F811
    """An Edit turn and the router's own worker cannot authorize permission accepts."""
    from omnigent.server.auth import LEVEL_EDIT
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

    board = await _board(client_for, db_uri)
    board.app.state.factory.conversation_store.set_labels(
        board.lead[ORCHESTRATION_SOURCE_HEADER], {TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)}
    )
    sid = board.target
    if target == "router-child":
        sid = _agent_in(
            db_uri,
            None,
            parent_session_id=board.lead[ORCHESTRATION_SOURCE_HEADER],
            sub_agent_name="worker",
        )[ORCHESTRATION_SOURCE_HEADER]
    args, future = _park(board, "permission", target=sid)
    error, result = await _answer(board, args, "accept")
    assert error and result == "This prompt cannot be accepted by the router; answer it in person"
    assert not future.done()
    error, result = await _answer(board, args, "decline")
    assert not error and result["outcome"] == "accepted", result
    assert (await future).action == "decline"


@pytest.mark.parametrize("kind", ["codex-plan", "pi-project-trust", "pi-select"])
async def test_native_approval_questions_require_person(client_for, db_uri, kind):  # noqa: F811
    """Native approval dialogs remain pending for a person after a router accept."""
    board = await _board(client_for, db_uri)
    if kind == "codex-plan":
        from omnigent.harnesses.codex_native.forwarder import _plan_implementation_request_event

        payload = _plan_implementation_request_event("thread", "turn")
        hook_name = "codex-elicitation-request"
        content = {"plan_implementation": "Yes, implement this plan"}
        expected_response = {"answers": {}}
    else:
        trust = kind == "pi-project-trust"
        payload = {
            "elicitation_id": "elicit_pi_" + uuid.uuid4().hex,
            "request": {
                "method": "select",
                "title": "Trust project folder?\n/workspace" if trust else "Choose a color",
                "options": ["Trust", "Trust (this session only)", "Do not trust"]
                if trust
                else ["Blue", "Green"],
                "timeout": 60000,
            },
        }
        hook_name = "pi-extension-ui"
        content = {"0": "Trust" if trust else "Blue"}
        expected_response = {"type": "extension_ui_response", "id": "", "cancelled": True}
    hook = asyncio.create_task(
        board.client.post(
            f"/v1/sessions/{board.target}/hooks/{hook_name}", headers=HEADERS, json=payload
        )
    )
    try:
        await poll_until_async(lambda: pending_elicitations.snapshot_for(board.target))
        event = pending_elicitations.snapshot_for(board.target, include_generation=True)[0]
        if kind == "codex-plan":
            assert event["params"]["_meta"] == {"codex_approval_kind": "plan_implementation"}
        args = {
            "session_id": board.target,
            "elicitation_id": event["elicitation_id"],
            "generation": event["generation"],
        }
        error, result = await _answer(board, args, "accept", content=content)
        assert (
            error and result == "This prompt cannot be accepted by the router; answer it in person"
        )
        assert not hook.done()
        assert pending_elicitations.snapshot_for(board.target, include_generation=True) == [event]
        error, result = await _answer(board, args, "decline")
        assert not error and result["outcome"] == "accepted", result
        response = await asyncio.wait_for(hook, 5)
        assert response.status_code == 200, response.text
        assert response.json() == expected_response
        assert not pending_elicitations.snapshot_for(board.target)
    finally:
        hook.cancel()
        await asyncio.gather(hook, return_exceptions=True)


@pytest.mark.parametrize("kind", ["question", "codex-question"])
async def test_minimal_accept_payloads(client_for, db_uri, kind, caplog):  # noqa: F811
    """Answers deliver once; input controls and private content stay out of logs."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, kind)
    caplog.set_level(logging.INFO, logger="omnigent.factory.session_prompts")
    if kind == "question":
        error, result = await _answer(board, args, "accept", content={"value": 42})
        assert error and result == "Answer does not match the pending question's schema"
        assert not future.done()
        logs = [record for record in caplog.records if record.message == "Router prompt answer"]
        assert [record.outcome for record in logs] == ["refused"]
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
    caplog.clear()
    with recorded_statements(db_uri, own_work_only=True) as statements:
        error, result = await _answer(board, args, "accept", content=content)
    assert not error and result["outcome"] == "accepted", result
    verdict = await future
    assert verdict.content == {"value": "private-answer"}
    assert verdict.meta is None
    assert not any(
        is_write_statement(sql) and "project_ticket" in sql.lower() for sql in statements
    )
    logs = [record for record in caplog.records if record.message == "Router prompt answer"]
    assert len(logs) == 1
    record = logs[0]
    assert (
        record.project_id,
        record.session_id,
        record.elicitation_id,
        record.action,
        record.outcome,
    ) == (board.project, board.target, args["elicitation_id"], "accept", "accepted")
    standard_fields = logging.makeLogRecord({}).__dict__.keys() | {"message", "asctime"}
    assert record.__dict__.keys() - standard_fields == {
        "project_id",
        "session_id",
        "elicitation_id",
        "action",
        "outcome",
    }
    assert "private-answer" not in str(record.__dict__) and "unsafe" not in str(record.__dict__)
    items = board.app.state.factory.conversation_store.list_items(board.target).data
    [attribution] = [item for item in items if item.type == "resource_event"]
    assert attribution.data.resource == {
        "action": "accept",
        "actor": {
            "user_id": HEADERS["X-Forwarded-Email"],
            "session_id": board.lead[ORCHESTRATION_SOURCE_HEADER],
        },
    }


@pytest.mark.parametrize("kind", ["question", "permission", "form"])
async def test_scaffold_owned_sdk_prompt_refuses_router_and_stays_pending(
    client_for,  # noqa: F811
    db_uri,
    kind,
):
    """A scaffold-owned waiter needs a person until strict delivery covers that boundary."""
    from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import ElicitationRequestEvent, ElicitationRequestParams

    board = await _board(client_for, db_uri)
    adapter = ExecutorAdapter(executor_factory=ClaudeSDKExecutor)
    scaffold = adapter.build()
    scaffold.state.conversation_id = board.target
    queue = asyncio.Queue()
    turn = TurnContext("sdk-response", queue, asyncio.Event(), board.target)
    adapter._current_ctx = turn
    adapter._in_flight[turn.response_id] = turn
    waiting = asyncio.create_task(
        adapter._stable_ask_question_handler(
            {"questions": [{"question": "Color?", "options": [{"label": "Blue"}]}]}
        )
        if kind == "question"
        else adapter._stable_form_elicitation_handler(
            "elicit_claude_mcp_" + uuid.uuid4().hex,
            ElicitationRequestParams.model_validate(MCP_FORM),
        )
        if kind == "form"
        else adapter._stable_elicitation_handler("Bash", {"command": "true"})
    )
    content = (
        {"Color?": "Blue"} if kind == "question" else {"value": "Blue"} if kind == "form" else None
    )
    try:
        event = await asyncio.wait_for(queue.get(), 3)
        assert isinstance(event, ElicitationRequestEvent)
        session_stream.publish(board.target, event.model_dump())
        args = {
            "session_id": board.target,
            "elicitation_id": event.elicitation_id,
            "generation": pending_elicitations.snapshot_for(board.target, include_generation=True)[
                0
            ]["generation"],
        }
        async with _tunnel(board.client, board.worker):
            error, result = await _answer(board, args, "accept", content=content)
        assert (
            error
            and result == "This SDK prompt cannot be delivered by the router; hand it to a person"
        ), result
        assert not waiting.done()
        assert pending_elicitations.lookup(event.elicitation_id, conversation_id=board.target)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=scaffold), base_url="http://scaffold"
        ) as human:
            response = await human.post(
                f"/v1/sessions/{board.target}/events",
                json={
                    "type": "approval",
                    "elicitation_id": event.elicitation_id,
                    "action": "accept",
                    "content": content,
                },
            )
        assert response.status_code == 204, response.text
        verdict = await asyncio.wait_for(waiting, 3)
        if kind == "permission":
            assert verdict is True
        elif kind == "form":
            assert verdict.action == "accept" and verdict.content == content
        else:
            assert verdict["answers"] == content
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.parametrize("state", ["unknown-id", "unknown-generation", "answered", "expired"])
async def test_unknown_openings_cannot_create_verdicts(client_for, db_uri, state):  # noqa: F811
    """A stale Factory call cannot seed a tombstone that later approves a different waiter."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "question")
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
        error, result = await _answer(board, args, "accept")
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
async def test_cross_host_child_journey(client_for, db_uri, replicas, request, tmp_path, caplog):  # noqa: F811
    """Route an inherited child answer through the private plane and the real runner tunnel."""
    caplog.set_level(logging.INFO, logger="omnigent.factory.session_prompts")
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
    }
    plane = None
    source_statements = None
    stack = contextlib.AsyncExitStack()
    if not local:
        private = create_session_plane_app(
            target_client._transport.app, auth=SharedTokenAuth(TOKEN)
        )
        if replicas == "old-receiver":
            private.router.routes[:] = []
        source_private = create_session_plane_app(source, auth=SharedTokenAuth(TOKEN))

        async def ingress(scope, receive, send):
            nonlocal source_statements
            if source_statements is None:
                source_statements = list(statements)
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
                error, result = await _answer(board, args, "accept", content={"value": "chosen"})
            logs = [
                record for record in caplog.records if record.message == "Router prompt answer"
            ]
            assert [
                (
                    record.project_id,
                    record.session_id,
                    record.elicitation_id,
                    record.action,
                    record.outcome,
                )
                for record in logs
            ] == [(board.project, child_id, eid, "accept", result["outcome"])]
            # Initial authorization reads exist; publication must add no second traversal.
            assert lineage_reads
            for offset in receipts:
                assert not lineage_reads[offset:], lineage_reads[offset:]
            assert not any(
                is_write_statement(sql) and "project_ticket" in sql.lower() for sql in statements
            )
            selects = sum(sql.lstrip().upper().startswith("SELECT") for sql in statements)
            writes = sum(map(is_write_statement, statements))
            control = len(statements) - selects - writes
            host_reads = sum(
                sql.lstrip().upper().startswith("SELECT") and "FROM hosts" in sql
                for sql in statements
            )
            assert host_reads == (0 if local else 1), statements
            if source_statements is not None:
                source_project_reads = sum(
                    sql.lstrip().upper().startswith("SELECT") and "FROM projects" in sql
                    for sql in source_statements
                )
                request.node.user_properties.append(("source_project_reads", source_project_reads))
                assert source_project_reads == 1, source_statements
            request.node.user_properties.extend(
                [
                    ("sql_select", selects),
                    ("sql_write", writes),
                    ("sql_control", control),
                    ("routing_host_reads", host_reads),
                ]
            )
            budgets = {
                "same": (50, 5, 64),
                "remote": (51, 5, 66),
                "old-receiver": (36, 0, 44),
                "lost-receipt": (50, 0, 60),
                "connect-error": (50, 0, 60),
                "runner-old": (50, 0, 60),
                "unavailable": (36, 0, 44),
                "unavailable-unmarked": (36, 0, 44),
                "uds": (35, 0, 42),
                "uds-host-routed": (51, 5, 66),
                "worst": (230, 35, 274),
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
    finally:
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait
        if plane is not None:
            await plane.aclose()
        await stack.aclose()


@contextlib.contextmanager
def _held_generation_read():
    """Hold a completed generation read while the shared answer claim remains owned."""
    entered, resume = threading.Event(), threading.Event()
    selection = threading.Lock()
    selected = False
    loop = asyncio.get_running_loop()
    previous = loop._default_executor

    class HeldExecutor(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            def run():
                nonlocal selected
                result = fn(*args, **kwargs)
                operation = fn.args[0] if isinstance(fn, partial) else fn
                with selection:
                    if selected or getattr(operation, "__name__", "") != "generation_is_current":
                        return result
                    selected = True
                entered.set()
                assert resume.wait(15), "The test must release the generation read"
                return result

            return super().submit(run)

    executor = HeldExecutor(max_workers=4)
    loop.set_default_executor(executor)
    try:
        yield entered, resume
    finally:
        resume.set()
        loop.set_default_executor(previous)
        executor.shutdown(wait=True)


@pytest.mark.parametrize("entry", ["url", "event"])
async def test_ui_and_router_have_one_winner(client_for, db_uri, entry):  # noqa: F811
    """A router claim outlasting the human wait cap returns 409 without consuming the prompt."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    stack = contextlib.ExitStack()
    entered, release = stack.enter_context(_held_generation_read())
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
        stack.close()


@pytest.mark.parametrize("signal", ["missing", "missing-free", "completed", "completed-free"])
async def test_human_claim_without_a_pending_release_fails_promptly(
    client_for,  # noqa: F811
    db_uri,
    signal,
    record_property,
):
    """Claim handoffs either deliver once or refuse without churning workers."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    sid, eid = board.target, args["elicitation_id"]
    client = client_for("")
    holder = pending_elicitations.claim_answer(sid, eid)
    assert holder.__enter__()
    loop = asyncio.get_running_loop()
    previous_executor = loop._default_executor

    class HandoffExecutor(ThreadPoolExecutor):
        def __init__(self):
            super().__init__(max_workers=4)
            self.hops = 0

        def submit(self, fn, /, *args, **kwargs):
            self.hops += 1
            context = copy_context()
            operation = fn.args[0] if isinstance(fn, partial) else fn

            def run():
                nonlocal holder
                if operation is not pending_elicitations.answer_claim_release:
                    return fn(*args, **kwargs)
                # Move the real holder across the signal read, exposing either handoff gap.
                if signal in ("missing", "missing-free"):
                    holder.__exit__(None, None, None)
                try:
                    return fn(*args, **kwargs)
                finally:
                    if signal not in ("missing", "missing-free"):
                        holder.__exit__(None, None, None)
                    holder = None
                    if signal not in ("missing-free", "completed-free"):
                        holder = pending_elicitations.claim_answer(sid, eid)
                        assert holder.__enter__()

            return super().submit(context.run, run)

    executor = HandoffExecutor()
    loop.set_default_executor(executor)
    started = time.monotonic()
    try:
        response = await client.post(
            f"/v1/sessions/{sid}/elicitations/{eid}/resolve",
            headers=HEADERS,
            json={"action": "accept"},
        )
        elapsed = time.monotonic() - started
        hops = executor.hops
    finally:
        loop.set_default_executor(previous_executor)
        executor.shutdown(wait=True)
        if holder is not None:
            holder.__exit__(None, None, None)
    record_property("thread_hops", hops)
    record_property("response_seconds", elapsed)
    if signal in ("missing-free", "completed-free"):
        assert response.status_code == 202, response.text
        assert (await future).action == "accept"
        assert not pending_elicitations._answer_claims
        return
    assert response.status_code == 409, response.text
    assert response.headers["Retry-After"] == "2"
    assert response.json()["error"]["code"] == "parent_answer_in_flight"
    assert hops <= 16, hops
    assert not future.done()
    retried = await client.post(
        f"/v1/sessions/{sid}/elicitations/{eid}/resolve",
        headers=HEADERS,
        json={"action": "decline"},
    )
    assert retried.status_code == 202, retried.text
    assert (await future).action == "decline"
    assert not pending_elicitations._answer_claims


async def test_cancelled_human_wait_preserves_the_holder_and_other_waiters(client_for, db_uri):  # noqa: F811
    """Cancelling one request cannot cancel the shared release signal or another waiting answer."""
    board = await _board(client_for, db_uri)
    args, future = _park(board)
    path = f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve"
    with _held_generation_read() as (entered, release):
        winner = asyncio.create_task(_answer(board, args))
        waiters = []
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            waiters = [
                asyncio.create_task(
                    board.client.post(path, headers=HEADERS, json={"action": action})
                )
                for action in ("accept", "decline")
            ]
            for task in waiters:
                await _wait_for_human_claim(task)
            waiters[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiters[0]
            release.set()
            error, result = await winner
            assert not error and result["outcome"] == "accepted", result
            response = await waiters[1]
            assert response.status_code == 202 and response.json() == {"queued": False}
            assert (await future).action == "decline"
            assert not pending_elicitations._answer_claims
        finally:
            release.set()
            await asyncio.gather(winner, *waiters, return_exceptions=True)


def _plane_body(board, args):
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
        answer=SessionPromptAnswer(**args, action="accept", content={"value": "chosen"}),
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
        "generation",
        "owner-off",
        "source-labels",
        "source-owner-grants",
        "preflight-owner-grants",
    ],
)
async def test_receiver_rechecks_authority(client_for, db_uri, change):  # noqa: F811
    """Answer preflight and trusted delivery cannot retain authority that has changed."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "question")
    body = _plane_body(board, args)
    store = board.app.state.factory.conversation_store
    if change == "source-labels":
        store.set_labels(body.source_session_id, {f"unrelated.{i}": "ignored" for i in range(256)})
    elif change in ("source-owner-grants", "preflight-owner-grants"):
        owner_session = body.source_session_id
        if change == "preflight-owner-grants":
            owner_session = _agent_in(db_uri, board.project)[ORCHESTRATION_SOURCE_HEADER]
            store.set_labels(body.source_session_id, {CREATED_BY_SESSION_LABEL_KEY: owner_session})
        root_id = store.get_conversation(owner_session).root_conversation_id
        for index in range(101):
            board.app.state.permission_store.grant(
                f"reader-{index:03}@example.test", root_id, LEVEL_READ
            )
    if change == "owner-off":
        from omnigent.errors import OmnigentError
        from omnigent.planes.inprocess import InProcessTurnDelivery
        from omnigent.server.feature_flags import Feature, FeatureFlags
        from omnigent.server.startup_inputs import session_inputs

        flags = board.app.state.feature_flags
        board.app.state.feature_flags = FeatureFlags(flags.enabled_features - {Feature.FACTORY})
        # Exercise the owner gate below HTTP admission, which independently hides disabled routes.
        with recorded_statements(db_uri, own_work_only=True) as statements:
            with pytest.raises(OmnigentError) as refused:
                await InProcessTurnDelivery(board.app, session_inputs(board.app)).answer_prompt(
                    body
                )
        assert refused.value.code == "forbidden"
        assert not any("conversation" in sql.lower() for sql in statements), statements
        assert not any(map(is_write_statement, statements))
        assert not future.done()
        return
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

        store.set_labels(body.source_session_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)})
    elif change == "generation":
        body = body.model_copy(
            update={"answer": body.answer.model_copy(update={"generation": uuid.uuid4().hex})}
        )
    if change == "preflight-owner-grants":
        from omnigent.factory.tools import FactoryTools

        factory = board.app.state.factory
        source = store.get_conversation(body.source_session_id)
        project = factory.project(board.project, refresh_gate=False)
        request = Request(
            {
                "type": "http",
                "app": board.app,
                "headers": [
                    (key.lower(), value)
                    for key, value in httpx.Headers(
                        {**board.lead, "X-Omnigent-Session-Id": body.source_session_id}
                    ).raw
                ],
            }
        )
        # The gateway already authenticated this owner; provenance still needs bounded reads.
        request.state.factory_credential_owner = body.principal_id
        with recorded_statements(db_uri, own_work_only=True) as statements:
            refusal = await FactoryTools(factory).preflight_prompt_answer(
                source, {**args, "action": "accept"}, None, request, project=project
            )
        assert refusal == "The session owner cannot be resolved within the grant limit", (
            refusal,
            statements,
        )
    else:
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
    if change in ("source-owner-grants", "preflight-owner-grants"):
        from omnigent.db.db_models import SqlSessionPermission, SqlUser

        if change == "source-owner-grants":
            assert response.status_code == 403, response.text
            assert response.json() == {
                "code": "forbidden",
                "message": "The session owner cannot be resolved within the grant limit",
            }
        assert not future.done()
        assert pending_elicitations.generation_is_current(
            board.target, args["elicitation_id"], args["generation"]
        )
        assert not any(map(is_write_statement, statements)), statements
        grants = (
            sa.select(SqlSessionPermission.user_id, SqlSessionPermission.level)
            .where(SqlSessionPermission.workspace_id == current_workspace_id())
            .where(SqlSessionPermission.conversation_id == root_id)
            .order_by(SqlSessionPermission.user_id)
            .limit(101)
            .subquery()
        )
        bounded_owner = sa.select(grants.c.user_id, grants.c.level, SqlUser.deleted_at).outerjoin(
            SqlUser,
            sa.and_(
                SqlUser.workspace_id == current_workspace_id(), SqlUser.id == grants.c.user_id
            ),
        )
        owner_reads = [
            sql for sql in statements if sql.startswith("SELECT") and "deleted_at" in sql
        ]
        assert owner_reads == [
            str(bounded_owner.compile(dialect=get_or_create_engine(db_uri).dialect))
        ], owner_reads
        if change == "preflight-owner-grants":
            return
    if change == "source-labels":
        label_reads = [
            sql for sql in statements if sql.startswith("SELECT") and "conversation_labels" in sql
        ]
        normalized = [sql.replace('"', "").replace("`", "") for sql in label_reads]
        assert normalized and all(
            "conversation_labels.key IN (" in sql or "conversation_labels.key =" in sql
            for sql in normalized
        ), label_reads
    if change in ("none", "source-labels"):
        assert response.status_code == 200 and response.json()["outcome"] == "accepted"
        assert (await future).action == "accept"
    elif change == "generation":
        assert response.status_code == 200 and response.json()["outcome"] == "stale"
        assert not future.done()
    elif change == "cap":
        assert response.status_code == 403 and response.json() == {
            "code": "forbidden",
            "message": "Answering a prompt needs edit access to the project",
        }, response.text
        assert not future.done()
    else:
        assert response.status_code == 403, response.text
        assert not future.done()


@pytest.mark.parametrize("native", [False, True], ids=["resolved", "native-sending"])
async def test_mirror_resolves_only_real_child(client_for, db_uri, native):  # noqa: F811
    """A role's mirrored prompt uses its child's generation, waiter and target identity."""
    board = await _board(client_for, db_uri)
    child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
    child_id = child[ORCHESTRATION_SOURCE_HEADER]
    args, future = _park(board, "question", target=child_id)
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


async def test_receiver_deadline_prevents_a_late_authorization(client_for, db_uri):  # noqa: F811
    """A blocked read cannot keep the caller waiting or accept after the receiver deadline."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "question")
    body = _plane_body(board, args).model_copy(update={"deadline_epoch": time.time() + 1.0})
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


async def test_sequential_ui_answers_keep_the_first_verdict(client_for, db_uri):  # noqa: F811
    """Sequential UI approvals retain HTTP 202 and cannot replace the first verdict."""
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


async def _wait_for_human_claim(task):
    from tests._helpers.async_tasks import format_await_chain

    await poll_until_async(
        lambda: any(
            "tasks.py:" in frame and frame.endswith(":wait_for")
            for frame in format_await_chain(task.get_coro())
        )
    )


async def test_contended_human_answer_does_not_resolve_reused_hook(client_for, db_uri):  # noqa: F811
    """A human verdict waiting for a claim must not reach a different parked opening."""
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    board = await _board(client_for, db_uri)
    eid = "elicit_claude_" + uuid.uuid4().hex
    disconnect = asyncio.Queue()
    first = asyncio.create_task(
        _publish_and_wait_for_harness_elicitation(
            Request({"type": "http"}, receive=disconnect.get),
            session_id=board.target,
            params=ElicitationRequestParams.model_validate(PERMISSION),
            timeout_s=30,
            elicitation_id=eid,
        )
    )
    holder = None
    contender = replacement = None
    try:
        await poll_until_async(lambda: eid in _harness_elicitation_registry)
        holder = pending_elicitations.claim_answer(board.target, eid)
        assert holder.__enter__()
        path = f"/v1/sessions/{board.target}/elicitations/{eid}/resolve"
        contender = asyncio.create_task(
            board.client.post(path, headers=HEADERS, json={"action": "accept"})
        )
        await _wait_for_human_claim(contender)
        await disconnect.put({"type": "http.disconnect"})
        assert await first is None
        replacement = asyncio.create_task(
            _publish_and_wait_for_harness_elicitation(
                Request({"type": "http"}, receive=asyncio.Queue().get),
                session_id=board.target,
                params=ElicitationRequestParams.model_validate(
                    {**PERMISSION, "message": "A different command"}
                ),
                timeout_s=30,
                elicitation_id=eid,
            )
        )
        await poll_until_async(lambda: eid in _harness_elicitation_registry)
        replacement_future = _harness_elicitation_registry[eid]
        holder.__exit__(None, None, None)
        holder = None
        response = await contender
        assert not replacement_future.done(), response.text
        assert not replacement.done()
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "conflict"
        assert "changed" in response.json()["error"]["message"]
        pending = pending_elicitations.lookup(eid, conversation_id=board.target)
        assert pending and pending[1]["params"]["message"] == "A different command"
        retried = await board.client.post(path, headers=HEADERS, json={"action": "decline"})
        assert retried.status_code == 202, retried.text
        assert (await replacement).action == "decline"
    finally:
        if holder is not None:
            holder.__exit__(None, None, None)
        tasks = [task for task in (first, contender, replacement) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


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
            loser = asyncio.create_task(client.post(path, json=body))
            await _wait_for_human_claim(loser)
            assert eid in _pending_policy_ask_writes
            assert (store.get_conversation(sid).session_state or {}).get(_ASK_APPROVED_KEY) is None
            assert not wait.done()
            release.set()
            response = await winner
            assert response.status_code == 202, response.text
            losing_response = await loser
            assert losing_response.status_code == 202, losing_response.text
            assert losing_response.json() == {"queued": False}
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
    """A failed fingerprint check releases the waiting valid decline for delivery."""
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
            loser = asyncio.create_task(
                client.post(path, headers=HEADERS, json=body({"action": "decline"}))
            )
            await _wait_for_human_claim(loser)
            assert not future.done()
        finally:
            resume.set()
            rejected = await winner
        assert rejected.status_code == 400, rejected.text
        assert "approval changed" in rejected.json()["error"]["message"]
    delivered = await loser
    assert delivered.status_code == 202, delivered.text
    assert (await future).action == "decline"
    assert pending_elicitations.lookup(eid, conversation_id=sid) is None
    assert not pending_elicitations._answer_claims


@pytest.mark.parametrize("fault", ["auth", "invalid", "database"])
async def test_plane_admission_errors_are_definite(client_for, db_uri, fault):  # noqa: F811
    """Pre-delivery 401, 422 and 503 responses leave the opening available to its owner."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "question")
    body = _plane_body(board, args)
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


@pytest.mark.parametrize("phase", ["release-wait", "post-commit"])
@pytest.mark.parametrize("change", ["replaced", "resolved"])
async def test_contended_human_native_publish_keeps_the_current_opening(
    client_for,  # noqa: F811
    db_uri,
    phase,
    change,
    record_property,
):
    """A waiting human verdict cannot replace or restore a newer native child card."""
    from omnigent.server.routes._sessions.helpers import (
        _publish_elicitation_request_to_ancestors,
        _publish_elicitation_resolved_to_ancestors,
    )

    board = await _board(client_for, db_uri)
    client = client_for("")
    store = board.app.state.factory.conversation_store
    child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
    sid, eid = child[ORCHESTRATION_SOURCE_HEADER], "elicit_" + uuid.uuid4().hex
    committed, receipt_done, stop = (threading.Event() for _ in range(3))
    expected = {}
    copies = 0
    armed = False

    class CountedText(str):
        def __deepcopy__(self, memo):
            nonlocal copies
            if armed:
                copies += 1
            return self

    class Delivery(dict):
        def __iter__(self):
            return super().__iter__()

        def keys(self):
            if phase == "post-commit" and eid in _harness_pre_resolved_elicitations:
                # Data expansion follows the tombstone commit; a real publisher can win here.
                committed.set()
                assert receipt_done.wait(10), "The independent receipt publisher must finish"
            return super().keys()

    event = {
        "type": "response.elicitation_request",
        "elicitation_id": eid,
        "params": {
            **PERMISSION,
            "message": CountedText("Original human request"),
            "native_delivery": Delivery(state="pending", attempt="original"),
        },
    }
    session_stream.publish(sid, event)
    _publish_elicitation_request_to_ancestors(store, sid, event, ancestor_ids=(board.target,))

    def publish_change():
        if change == "replaced":
            later = {
                **event,
                "params": {
                    **event["params"],
                    "message": "Newer human request",
                    "native_delivery": {"state": "pending", "attempt": "replacement"},
                },
            }
            session_stream.publish(sid, later)
            _publish_elicitation_request_to_ancestors(
                store, sid, later, ancestor_ids=(board.target,)
            )
        else:
            session_stream.publish(
                sid, {"type": "response.elicitation_resolved", "elicitation_id": eid}
            )
            _publish_elicitation_resolved_to_ancestors(
                store, sid, eid, ancestor_ids=(board.target,)
            )
        expected.update(
            {target: pending_elicitations.snapshot_for(target) for target in (sid, board.target)}
        )

    def receipt_publisher():
        try:
            assert committed.wait(10), "The human must reach its real native commit"
            if not stop.is_set():
                publish_change()
        finally:
            receipt_done.set()

    holder = pending_elicitations.claim_answer(sid, eid)
    assert holder.__enter__()
    executor = ThreadPoolExecutor(max_workers=1)
    receipt = (
        executor.submit(copy_context().run, receipt_publisher) if phase == "post-commit" else None
    )
    task = None
    try:
        armed = True
        task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{sid}/elicitations/{eid}/resolve",
                headers=HEADERS,
                json={"action": "accept"},
            )
        )
        await _wait_for_human_claim(task)
        if phase == "release-wait":
            await asyncio.to_thread(publish_change)
        holder.__exit__(None, None, None)
        holder = None
        response = await task
        armed = False
        if receipt is not None:
            await asyncio.wrap_future(receipt)
        record_property("human_copies", copies)
        assert copies == 0
        if phase == "release-wait" and change == "replaced":
            assert response.status_code == 409, response.text
            assert response.json()["error"]["code"] == "conflict"
            assert "changed" in response.json()["error"]["message"]
        else:
            assert response.status_code == 202 and response.json() == {"queued": False}, (
                response.text
            )
        for target in (sid, board.target):
            assert pending_elicitations.snapshot_for(target) == expected[target]
        tombstone = _harness_pre_resolved_elicitations.get(eid)
        if phase == "post-commit":
            assert committed.is_set() and tombstone is not None
            assert tombstone.result.action == "accept"
        else:
            assert tombstone is None
        assert not pending_elicitations._answer_claims
    finally:
        armed = False
        stop.set()
        committed.set()
        if holder is not None:
            holder.__exit__(None, None, None)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        executor.shutdown(wait=True)


@pytest.mark.parametrize("delivery", ["runner", "hook"])
@pytest.mark.parametrize("change", ["replaced", "resolved"])
async def test_native_sending_cannot_restore_an_old_opening(
    client_for,  # noqa: F811
    db_uri,
    delivery,
    change,
):
    """A confirmed verdict cannot overwrite a newer or resolved child card while publishing."""
    from omnigent.server.routes._sessions.helpers import (
        _publish_elicitation_request_to_ancestors,
        _publish_elicitation_resolved_to_ancestors,
    )
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    board = await _board(client_for, db_uri)
    store = board.app.state.factory.conversation_store
    child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
    sid, eid = child[ORCHESTRATION_SOURCE_HEADER], "elicit_" + uuid.uuid4().hex
    params = {
        **QUESTION,
        "message": "Original request",
        "native_delivery": {"state": "pending", "attempt": "original"},
    }
    post_started, resume_post = asyncio.Event(), asyncio.Event()
    publish_started, resume_publish = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    previous_executor = loop._default_executor
    executor = None
    answer = waiter = None
    observed = []
    previous_observer = None

    class PublishExecutor(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            operation = fn.args[0] if isinstance(fn, partial) else fn
            values = fn.args if isinstance(fn, partial) else args
            sending = operation is session_stream.publish and any(
                isinstance(value, dict)
                and value.get("elicitation_id") == eid
                and value.get("params", {}).get("native_delivery", {}).get("state") == "sending"
                for value in values
            )

            def run():
                if sending:
                    loop.call_soon_threadsafe(publish_started.set)
                    assert resume_publish.wait(10), "The actual sending publish must be released"
                return fn(*args, **kwargs)

            return super().submit(run)

    async with contextlib.AsyncExitStack() as stack:
        if delivery == "runner":
            waiter = asyncio.create_task(
                pending_approvals.wait_for_user_verdict(
                    elicitation_id=eid,
                    conversation_id=sid,
                    publish_event=lambda *_: None,
                )
            )
            await poll_until_async(lambda: pending_approvals.has_pending(sid))
            session_stream.publish(
                sid,
                {"type": "response.elicitation_request", "elicitation_id": eid, "params": params},
            )
            # The runner replays open prompts when its stream connects, so connect and wait first.
            await stack.enter_async_context(
                _tunnel(board.client, child, request_gate=("/resolve", post_started, resume_post))
            )
            await poll_until_async(lambda: pending_elicitations.snapshot_for(board.target))
        else:
            waiter = asyncio.create_task(
                _publish_and_wait_for_harness_elicitation(
                    Request({"type": "http"}, receive=asyncio.Queue().get),
                    session_id=sid,
                    params=ElicitationRequestParams.model_validate(params),
                    timeout_s=30,
                    elicitation_id=eid,
                )
            )
            await poll_until_async(lambda: eid in _harness_elicitation_registry)
        event = pending_elicitations.lookup(eid, conversation_id=sid)[1]
        await asyncio.to_thread(
            _publish_elicitation_request_to_ancestors,
            store,
            sid,
            event,
            ancestor_ids=(board.target,),
        )
        args = {
            "session_id": sid,
            "elicitation_id": eid,
            "generation": pending_elicitations.snapshot_for(sid, include_generation=True)[0][
                "generation"
            ],
        }

        def observe(session_id, event):
            if previous_observer is not None:
                previous_observer(session_id, event)
            if session_id in (sid, board.target) and event.get("elicitation_id") == eid:
                observed.append((session_id, event))

        previous_observer = pending_elicitations.set_elicitation_observer(observe)
        if delivery == "hook":
            executor = PublishExecutor(max_workers=4)
            loop.set_default_executor(executor)
        private = create_session_plane_app(board.app, auth=SharedTokenAuth(TOKEN))
        plane = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=private), base_url="http://plane")
        )
        try:
            answer = asyncio.create_task(
                plane.post(
                    SESSION_PROMPT_ANSWER_PATH,
                    headers={PLANE_TOKEN_HEADER: TOKEN},
                    json=_plane_body(board, args).model_dump(),
                )
            )
            await asyncio.wait_for(
                (post_started if delivery == "runner" else publish_started).wait(), 5
            )
            if change == "replaced":
                later = {
                    **event,
                    "params": {
                        **event["params"],
                        "message": "Newer request",
                        "native_delivery": {"state": "pending", "attempt": "replacement"},
                    },
                }
                session_stream.publish(sid, later)
                await asyncio.to_thread(
                    _publish_elicitation_request_to_ancestors,
                    store,
                    sid,
                    later,
                    ancestor_ids=(board.target,),
                )
            else:
                session_stream.publish(
                    sid,
                    {
                        "type": "response.elicitation_resolved",
                        "elicitation_id": eid,
                    },
                )
                await asyncio.to_thread(
                    _publish_elicitation_resolved_to_ancestors,
                    store,
                    sid,
                    eid,
                    ancestor_ids=(board.target,),
                )
            expected = {
                target: pending_elicitations.snapshot_for(target, include_generation=True)
                for target in (sid, board.target)
            }
            observed.clear()
            resume_post.set()
            resume_publish.set()
            response = await answer
            assert response.status_code == 200 and response.json() == {"outcome": "accepted"}, (
                response.text
            )
            verdict = await waiter
            assert verdict.approved if delivery == "runner" else verdict.action == "accept"
            for target in (sid, board.target):
                assert (
                    pending_elicitations.snapshot_for(target, include_generation=True)
                    == expected[target]
                )
            assert observed == []
        finally:
            resume_post.set()
            resume_publish.set()
            if answer is not None:
                await asyncio.gather(answer, return_exceptions=True)
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            if executor is not None:
                loop.set_default_executor(previous_executor)
                executor.shutdown(wait=True)
            pending_elicitations.set_elicitation_observer(previous_observer)


@pytest.mark.parametrize("pause", ["lookup", "admission"])
@pytest.mark.parametrize("native", [False, True], ids=["hook", "native-delivery"])
async def test_reused_hook_during_delivery_lookup_cannot_take_an_old_answer(
    client_for,  # noqa: F811
    db_uri,
    native,
    pause,
):
    """The last off-loop lookup cannot redirect an authorized verdict to a replacement hook."""
    board = await _board(client_for, db_uri)
    args, first = _park(board, "question")
    if native:
        session_stream.publish(
            board.target,
            {
                "type": "response.elicitation_request",
                "elicitation_id": args["elicitation_id"],
                "params": {**QUESTION, "native_delivery": {"state": "pending"}},
            },
        )
        args["generation"] = pending_elicitations.snapshot_for(
            board.target, include_generation=True
        )[0]["generation"]
    entered, release = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    previous = loop._default_executor
    generation_checked = threading.Event()

    class LookupExecutor(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            operation = fn.args[0] if isinstance(fn, partial) else fn

            def run():
                result = fn(*args, **kwargs)
                name = getattr(operation, "__name__", "")
                checked = generation_checked.is_set()
                if name == "generation_is_current":
                    generation_checked.set()
                if (
                    name == "lookup"
                    if pause == "lookup"
                    else checked and name == "generation_is_current"
                ) and not entered.is_set():
                    entered.set()
                    assert release.wait(10), "delivery lookup was not released"
                return result

            return super().submit(run)

    executor = LookupExecutor(max_workers=4)
    loop.set_default_executor(executor)
    task = asyncio.create_task(_answer(board, args, "accept"))
    replacement = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        _, replacement = _park(board, "codex-question", elicitation_id=args["elicitation_id"])
        release.set()
        error, result = await task
        assert not replacement.done(), result
        assert not first.done()
        assert error and result == {"outcome": "stale"}, result
        assert not any(
            item.type == "resource_event"
            for item in board.app.state.factory.conversation_store.list_items(board.target).data
        )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        first.cancel()
        if replacement is not None:
            replacement.cancel()
        loop.set_default_executor(previous)
        executor.shutdown(wait=True)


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
            params=ElicitationRequestParams.model_validate(QUESTION),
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
    }
    stack = contextlib.ExitStack()
    entered, release = stack.enter_context(_held_generation_read())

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
            answer = asyncio.create_task(_answer(board, args, "accept"))
            assert await asyncio.to_thread(entered.wait, 5)
            assert await asyncio.wait_for(reaping, 5) == (False, False)
            release.set()
            error, result = await answer
            assert error is not delivered
            assert result == {"outcome": "accepted" if delivered else "not_delivered"}, result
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
        stack.close()
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)


@pytest.mark.parametrize(
    "delivered,repark",
    [(True, False), (False, False), (True, True)],
    ids=["runner-accepts", "connect-error", "repark-during-post"],
)
async def test_hook_disconnect_during_generation_read_uses_runner(
    client_for,  # noqa: F811
    db_uri,
    delivered,
    repark,
):
    """A vanished hook needs a real runner receipt before recording router attribution."""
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
            "body": json.dumps(
                {
                    "tool_name": "AskUserQuestion",
                    "tool_input": QUESTION["ask_user_question"],
                    "_omnigent_elicitation_id": eid,
                }
            ).encode(),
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
    }
    stack = contextlib.ExitStack()
    entered, release = stack.enter_context(_held_generation_read())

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
            task = asyncio.create_task(_answer(board, args, "accept"))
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
                        json={
                            "tool_name": "AskUserQuestion",
                            "tool_input": QUESTION["ask_user_question"],
                            "_omnigent_elicitation_id": eid,
                        },
                    )
                )
                await poll_until_async(lambda: eid in _harness_elicitation_registry)
                post_release.set()
            error, result = await task
            assert error is not delivered
            assert result == {"outcome": "accepted" if delivered else "not_delivered"}, result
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
                    json={
                        "tool_name": "AskUserQuestion",
                        "tool_input": QUESTION["ask_user_question"],
                        "_omnigent_elicitation_id": eid,
                    },
                )
                assert replay.status_code == 200 and replay.content == b""
            if not delivered:
                assert not wait.done()
                assert _harness_pre_resolved_elicitations.get(eid) is None
                # A definite unsent answer leaves the same opening available to retry.
                restored.set()
                error, result = await _answer(board, args, "accept")
                assert not error and result == {"outcome": "accepted"}, result
            assert (await asyncio.wait_for(wait, 5)).approved
    finally:
        release.set()
        post_release.set()
        if task is not None:
            await task
        stack.close()
        await hook.wait(timeout=5)
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait
        if retry is not None:
            retry.cancel()
            await asyncio.gather(retry, return_exceptions=True)


async def test_prior_hook_tombstone_is_not_a_new_router_acceptance(client_for, db_uri):  # noqa: F811
    """A prior UI verdict cannot acknowledge a later undelivered router approval."""
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    board = await _board(client_for, db_uri)
    eid = "elicit_claude_" + uuid.uuid4().hex
    hooks = []

    def park(elicitation_id):
        task = asyncio.create_task(
            _publish_and_wait_for_harness_elicitation(
                Request({"type": "http"}, receive=asyncio.Queue().get),
                session_id=board.target,
                params=ElicitationRequestParams.model_validate(QUESTION),
                timeout_s=30,
                elicitation_id=elicitation_id,
            )
        )
        hooks.append(task)
        return task

    def arguments(elicitation_id):
        snapshot = pending_elicitations.snapshot_for(board.target, include_generation=True)
        event = next(event for event in snapshot if event["elicitation_id"] == elicitation_id)
        return {
            "session_id": board.target,
            "elicitation_id": elicitation_id,
            "generation": event["generation"],
        }

    try:
        first = park(eid)
        await poll_until_async(lambda: eid in _harness_elicitation_registry)
        args = arguments(eid)
        response = await board.client.post(
            f"/v1/sessions/{board.target}/elicitations/{eid}/resolve",
            headers=HEADERS,
            json={"action": "decline"},
        )
        assert response.status_code == 202 and (await first).action == "decline"
        # A real replay adopts the old verdict without opening another approval.
        assert (await asyncio.wait_for(park(eid), 5)).action == "decline"
        async with _tunnel(board.client, board.worker):
            error, result = await _answer(board, args, "accept")
        assert error and result == {"outcome": "stale"}, result
        assert pending_elicitations.lookup(eid, conversation_id=board.target) is None
        assert not [
            item
            for item in board.app.state.factory.conversation_store.list_items(board.target).data
            if item.type == "resource_event"
        ]
        other_id = "elicit_claude_" + uuid.uuid4().hex
        other = park(other_id)
        await poll_until_async(lambda: other_id in _harness_elicitation_registry)
        error, result = await _answer(board, arguments(other_id), "accept")
        assert not error and result == {"outcome": "accepted"}, result
        assert (await other).action == "accept"
    finally:
        for task in hooks:
            task.cancel()
        await asyncio.gather(*hooks, return_exceptions=True)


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
        ("accept", "lost-receipt"),
        ("decline", None),
        ("decline", "late-human"),
        ("cancel", "late-human"),
        ("decline", "attribution"),
        ("decline", "slow-publish"),
        ("decline", "cancel-publish"),
        ("decline", "local-slow-publish"),
        ("decline", "local-cancel-publish"),
        ("decline", "lost-receipt"),
        ("decline", "connect-error"),
    ],
)
async def test_router_relay_policy_checkpoint(client_for, db_uri, action, fault, caplog):  # noqa: F811
    """Refused, negative and unconfirmed router verdicts cannot approve a policy checkpoint."""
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
    if action == "accept" and fault == "lost-receipt":
        # A plain question can be accepted while the policy checkpoint awaits a receipt.
        session_stream.publish(
            board.target,
            {"type": "response.elicitation_request", "elicitation_id": eid, "params": QUESTION},
        )
    args = {
        "session_id": board.target,
        "elicitation_id": eid,
        "generation": pending_elicitations.snapshot_for(board.target, include_generation=True)[0][
            "generation"
        ],
    }
    root_id = store.get_conversation(board.target).root_conversation_id
    engine = get_or_create_engine(db_uri)
    if action == "accept" and fault is None:
        waiting = asyncio.get_running_loop().create_future()
        _harness_elicitation_registry[eid] = waiting
        _harness_elicitation_owners[eid] = board.target
        error, result = await _answer(board, args, action)
        assert (
            error and result == "This prompt cannot be accepted by the router; answer it in person"
        )
        assert not waiting.done() and eid in _pending_policy_ask_writes
        assert (store.get_conversation(root_id).session_state or {}).get(_ASK_APPROVED_KEY) is None
        response = await target_client.post(
            f"/v1/sessions/{board.target}/elicitations/{eid}/resolve",
            headers=HEADERS,
            json={"action": "decline"},
        )
        assert response.status_code == 202, response.text
        assert (await waiting).action == "decline"
        assert eid not in _pending_policy_ask_writes
        return
    if fault == "attribution":
        trigger = f"""CREATE TRIGGER deny_bookkeeping BEFORE INSERT ON conversation_items
            WHEN NEW.conversation_id = X'{board.target}' AND NEW.type = 8
            BEGIN SELECT RAISE(ABORT, 'resource insert denied'); END"""
        with engine.begin() as conn:
            conn.exec_driver_sql(trigger)
    entered, release = threading.Event(), threading.Event()
    replayed = threading.Event()
    answer_context = ContextVar("answer_context", default=False)
    publication_fault = fault is not None and fault.endswith("publish")
    local = fault is not None and fault.startswith("local-")
    cancellation = fault is not None and "cancel-" in fault
    delayed = publication_fault

    def observe_prompt(session_id, event):
        if previous_observer is not None:
            previous_observer(session_id, event)
        if session_id == board.target and event.get("type") == "response.elicitation_request":
            replayed.set()
        if (
            publication_fault
            and not entered.is_set()
            and answer_context.get()
            and session_id == board.target
            and event.get("type") == "response.elicitation_resolved"
        ):
            entered.set()
            assert release.wait(5), "publication was not released"

    # Publication faults stall this notification consumer, independent of ancestry discovery SQL.
    previous_observer = pending_elicitations.set_elicitation_observer(observe_prompt)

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
    loop = asyncio.get_running_loop()
    previous_executor = loop._default_executor
    completion_executor = None
    if fault == "late-human":

        class CompletionExecutor(ThreadPoolExecutor):
            def submit(self, fn, /, *args, **kwargs):
                operation = fn.args[0] if isinstance(fn, partial) else fn

                def run():
                    result = fn(*args, **kwargs)
                    if getattr(operation, "__name__", "") == "__exit__" and not entered.is_set():
                        # Pause after claim release, before router bookkeeping resumes.
                        entered.set()
                        assert release.wait(10), "completion was not released"
                    return result

                return super().submit(run)

        completion_executor = CompletionExecutor(max_workers=4)
        loop.set_default_executor(completion_executor)
    try:
        async with _tunnel(
            target_client, board.worker, lose_receipt=fault == "lost-receipt", network_fault=fault
        ):
            # The runner shares this process's index, so its replay can restore an answered prompt.
            # The connect-error transport buffers whole responses, so it never delivers one.
            if fault != "connect-error":
                await poll_until_async(replayed.is_set)
            if fault == "late-human":
                task = asyncio.create_task(_answer(board, args, action))
                try:
                    await poll_until_async(entered.is_set)
                    assert (await asyncio.wait_for(asyncio.shield(wait), 3)).approved is (
                        action == "accept"
                    )
                    assert eid in _pending_policy_ask_writes
                    opposite = "decline" if action == "accept" else "accept"
                    ui = await target_client.post(
                        f"/v1/sessions/{board.target}/elicitations/{eid}/resolve",
                        headers=HEADERS,
                        json={"action": opposite},
                    )
                    assert ui.status_code == 202 and ui.json() == {"queued": False}, ui.text
                    assert eid in _pending_policy_ask_writes
                    assert (store.get_conversation(root_id).session_state or {}).get(
                        _ASK_APPROVED_KEY
                    ) is None
                finally:
                    release.set()
                    error, result = await task
            elif delayed:
                body = _plane_body(board, args).model_copy(
                    update={
                        "deadline_epoch": time.time() + (10 if cancellation else 1.0),
                        "answer": SessionPromptAnswer(**args, action=action),
                    }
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
                error, result = await _answer(board, args, action)
            delivered_action = action
            if fault in ("lost-receipt", "connect-error"):
                outcome = "delivery_unknown" if fault == "lost-receipt" else "not_delivered"
                assert error and result["outcome"] == outcome, result
                assert eid in _pending_policy_ask_writes
                ui_action = "decline" if fault == "lost-receipt" else "cancel"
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
                assert verdict.approved is (delivered_action == "accept")
            assert pending_elicitations.lookup(eid, conversation_id=board.target) is None
            if fault == "attribution":
                assert board.target in caplog.text and eid in caplog.text
                retry_error, retry = await _answer(board, args, action)
                assert retry_error and retry["outcome"] == "stale", retry
        assert eid not in _pending_policy_ask_writes
        if delayed:
            records = [
                item.data
                for item in store.list_items(board.target).data
                if item.type == "resource_event" and item.data.resource_id == eid
            ]
            assert len(records) == 1 and records[0].resource == {
                "action": action,
                "actor": {
                    "user_id": HEADERS["X-Forwarded-Email"],
                    "session_id": board.lead[ORCHESTRATION_SOURCE_HEADER],
                },
            }
        state = store.get_conversation(root_id).session_state or {}
        assert state.get(_ASK_APPROVED_KEY) is None
        assert (await _evaluate_tool(target_client, board.target))["verdict"] == "pending"
    finally:
        release.set()
        if completion_executor is not None:
            loop.set_default_executor(previous_executor)
            completion_executor.shutdown(wait=True)
        if fault == "attribution":
            with engine.begin() as conn:
                conn.exec_driver_sql("DROP TRIGGER deny_bookkeeping")
        pending_elicitations.set_elicitation_observer(previous_observer)
        wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await wait
        await plane.aclose()


@pytest.mark.parametrize("entry", ["tool", "receiver"])
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_oversized_pending_params_never_copy_or_deliver(
    client_for,  # noqa: F811
    db_uri,
    entry,
    action,
    record_property,
    caplog,
):
    """Router verdicts refuse oversized stored input before copying it under the index lock."""
    board = await _board(client_for, db_uri)
    caplog.set_level(logging.INFO, logger="omnigent.factory.session_prompts")
    args, future = _park(board, "question")
    armed = False
    copied = []

    class UncopyableText(str):
        def __deepcopy__(self, memo):
            if armed:
                copied.append(pending_elicitations._lock.locked())
                raise AssertionError("Oversized router input must never be deep-copied")
            return self

    prompt = {
        "type": "response.elicitation_request",
        "elicitation_id": args["elicitation_id"],
        "params": {
            **QUESTION,
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "value": {"type": "string", "description": UncopyableText("x" * 65537)}
                },
            },
        },
    }
    session_stream.publish(board.target, prompt)
    args["generation"] = pending_elicitations.snapshot_for(board.target, include_generation=True)[
        0
    ]["generation"]
    armed = True
    other_id = "concurrent-publication"
    if entry == "tool":
        answering = _answer(board, args, action, content={"value": "yes"})
    else:
        body = _plane_body(board, args)
        body = body.model_copy(
            update={"answer": body.answer.model_copy(update={"action": action})}
        )
        private = create_session_plane_app(board.app, auth=SharedTokenAuth(TOKEN))
        plane = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=private), base_url="http://plane"
        )
        answering = plane.post(
            SESSION_PROMPT_ANSWER_PATH,
            headers={PLANE_TOKEN_HEADER: TOKEN},
            json=body.model_dump(),
        )
    try:
        reply, _ = await asyncio.gather(
            answering,
            asyncio.to_thread(
                session_stream.publish,
                board.target,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": other_id,
                    "params": PERMISSION,
                },
            ),
            return_exceptions=True,
        )
        record_property("oversized_copies", len(copied))
        assert copied == [], "A copy under the index lock would delay concurrent publication"
        assert pending_elicitations.count_for(board.target) == 2
        if entry == "tool":
            assert not isinstance(reply, BaseException), repr(reply)
            error, result = reply
            assert error and "exceeds the router validation budget; answer it in person" in result
            logs = [
                record for record in caplog.records if record.message == "Router prompt answer"
            ]
            assert len(logs) == 1
            record = logs[0]
            assert record.levelno == logging.INFO
            assert (
                record.project_id,
                record.session_id,
                record.elicitation_id,
                record.action,
                record.outcome,
            ) == (
                board.project,
                board.target,
                args["elicitation_id"],
                action,
                "refused",
            )
            assert not {"content", "params", "prompt"} & record.__dict__.keys()
        else:
            assert isinstance(reply, httpx.Response), repr(reply)
            assert reply.status_code == 403 and "answer it in person" in reply.text, reply.text
        assert not future.done()
        assert pending_elicitations.generation_is_current(
            board.target, args["elicitation_id"], args["generation"]
        )
    finally:
        armed = False
        pending_elicitations.resolve(board.target, other_id)
        if entry == "receiver":
            await plane.aclose()
    human = await board.client.post(
        f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve",
        headers=HEADERS,
        json={"action": "decline"},
    )
    assert human.status_code == 202, human.text
    assert (await future).action == "decline"


@pytest.mark.parametrize(
    "entry,action,expected_copies",
    [
        ("tool", "accept", 2),
        ("tool", "decline", 2),
        ("receiver", "accept", 1),
        ("receiver-native-ancestor", "accept", 1),
        ("human-contended", "decline", 0),
        ("human", "decline", 0),
    ],
)
async def test_answer_reuses_its_pending_snapshot(
    client_for,  # noqa: F811
    db_uri,
    entry,
    action,
    expected_copies,
    record_property,
):
    """Load guard: bound copies under the index lock to one per router hop, none for humans."""
    board = await _board(client_for, db_uri)
    target = board.target
    if entry == "receiver-native-ancestor":
        child = _agent_in(db_uri, None, parent_session_id=board.target, sub_agent_name="worker")
        target = child[ORCHESTRATION_SOURCE_HEADER]
    args, future = _park(board, "question", target=target)
    copies = 0

    class CountedText(str):
        def __deepcopy__(self, memo):
            nonlocal copies
            copies += 1
            return self

    session_stream.publish(
        target,
        {
            "type": "response.elicitation_request",
            "elicitation_id": args["elicitation_id"],
            "params": {
                **QUESTION,
                "message": CountedText("Question"),
                **({"native_delivery": {"state": "pending"}} if target != board.target else {}),
            },
        },
    )
    args["generation"] = pending_elicitations.snapshot_for(target, include_generation=True)[0][
        "generation"
    ]
    copies = 0
    if entry == "tool":
        error, result = await _answer(board, args, action)
        assert not error and result == {"outcome": "accepted"}, result
    elif entry.startswith("receiver"):
        private = create_session_plane_app(board.app, auth=SharedTokenAuth(TOKEN))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=private), base_url="http://plane"
        ) as plane:
            response = await plane.post(
                SESSION_PROMPT_ANSWER_PATH,
                headers={PLANE_TOKEN_HEADER: TOKEN},
                json=_plane_body(board, args).model_dump(),
            )
        assert response.status_code == 200 and response.json() == {"outcome": "accepted"}
    else:
        holder = pending_elicitations.claim_answer(board.target, args["elicitation_id"])
        if entry == "human-contended":
            assert holder.__enter__()
        task = asyncio.create_task(
            board.client.post(
                f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve",
                headers=HEADERS,
                json={"action": action},
            )
        )
        if entry == "human-contended":
            try:
                await _wait_for_human_claim(task)
            finally:
                holder.__exit__(None, None, None)
        response = await task
        assert response.status_code == 202, response.text
    assert (await future).action == action
    record_property("pending_event_copies", copies)
    assert copies == expected_copies


@pytest.mark.parametrize("entry", ["tool", "receiver"])
async def test_router_schema_budget_preserves_human_recovery(client_for, db_uri, entry):  # noqa: F811
    """Schema work is bounded on both router boundaries while human recovery stays usable."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "question")
    prompt = pending_elicitations.lookup(args["elicitation_id"], conversation_id=board.target)[1]
    prompt["params"]["requestedSchema"] = {
        "type": "object",
        "properties": {"value": {"type": "array", "items": {"enum": [str(i) for i in range(32)]}}},
    }
    assert pending_elicitations.require_bounded_answer_event(prompt)
    session_stream.publish(board.target, prompt)
    args["generation"] = pending_elicitations.snapshot_for(board.target, include_generation=True)[
        0
    ]["generation"]
    content = {"value": ["31"] * 1024}
    if entry == "tool":
        error, result = await _answer(board, args, "accept", content=content)
        assert error and "Question schema exceeds the router validation budget" in str(result)
    else:
        body = _plane_body(board, args)
        body = body.model_copy(
            update={"answer": body.answer.model_copy(update={"content": content})}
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
        assert response.status_code == 403 and response.json() == {
            "code": "forbidden",
            "message": "Question schema exceeds the router validation budget; answer it in person",
        }, response.text
    assert not future.done()
    response = await board.client.post(
        f"/v1/sessions/{board.target}/elicitations/{args['elicitation_id']}/resolve",
        headers=HEADERS,
        json={"action": "decline"},
    )
    assert response.status_code == 202, response.text
    assert (await future).action == "decline"


async def test_content_bounds_reject_before_delivery(client_for, db_uri):  # noqa: F811
    """Oversized strings, keys, lists and aggregate answers cannot reach a live prompt."""
    from omnigent.planes.api import PROMPT_ANSWER_CONTENT_LIMIT

    board = await _board(client_for, db_uri)
    args, future = _park(board, "question")
    error, result = await _answer(
        board, args, "accept", content={"value": "x" * (PROMPT_ANSWER_CONTENT_LIMIT + 1)}
    )
    assert error and "Question answer is too large" in str(result)
    assert not future.done()


@pytest.mark.parametrize(
    "phase,cancel",
    [("authorize", False), ("generation_is_current", False), ("generation_is_current", True)],
)
async def test_snapshot_lock_cannot_stall_prompt_answer_loop(client_for, db_uri, phase, cancel):  # noqa: F811
    """Real snapshot copying may delay an answer, but cannot block the loop or strand a claim."""
    board = await _board(client_for, db_uri)
    args, future = _park(board, "question")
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
            "params": {**QUESTION, "message": SnapshotMessage("Question")},
        },
    )
    args["generation"] = pending_elicitations.snapshot_for(board.target, include_generation=True)[
        0
    ]["generation"]
    pending_elicitations._lock = ObservedLock()
    loop.set_default_executor(executor)
    answer = asyncio.create_task(_answer(board, args, "accept"))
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
            error, result = await _answer(board, args, "accept")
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
