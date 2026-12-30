"""Guard live-Lead interrupt authority and parity with a person's Stop on real stores."""

import asyncio
import contextlib
import contextvars
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import Request

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import NewConversationItem
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.role_launch import ROLE_APPROVAL_REQUIRED_LABEL_KEY
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.tools import FactoryTools
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.runner import create_runner_app, pending_approvals
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runtime import pending_elicitations, pending_inputs, session_stream
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server.auth import LEVEL_READ, SharingMode
from omnigent.server.permissions import project_session_access_scope
from omnigent.server.routes._sessions.common import _interrupt_fenced_sessions
from omnigent.server.schemas import SessionEventInput
from omnigent.server.sharing_settings import write_sharing_mode_override
from omnigent.session_host import SessionRoutingTransport, set_session_host
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.runner.test_routing import _FakeWebSocket
from tests.server.helpers import create_test_agent, observe_activity, register_test_runner
from tests.server.integration.test_session_conversation_read_budget import (
    _conversation_point_reads,
)
from tests.server.routes.test_factory_identity_sessions import (
    HEADERS,
    _agent_in,
    _message,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import _project
from tests.server.test_factory_beta_slack_link import _sql_hook
from tests.server.test_factory_tools import _rpc, _session_of, _with_tools
from tests.server.test_project_access_provider import ALICE, BOB, _seed_session

pytestmark = pytest.mark.asyncio


async def _board(
    make_client: Any,
    db_uri: str,
    *,
    configured_router: bool = False,
    ask: bool = False,
    project_viewer: bool = False,
):
    client = make_client("factory")
    _with_tools(client, db_uri)
    if project_viewer:
        project, role = await _project_with_identity(client, db_uri, factory_on=True, owner=BOB)
        owner_project = SqlAlchemyProjectStore(db_uri).get(project, user_id=BOB)
        assert owner_project is not None
        SqlProjectShareProvider(db_uri).grant(owner_project, ALICE, LEVEL_READ, actor=BOB)
    else:
        project, role = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    if ask:
        agent = await create_test_agent(
            client,
            name="interrupt-router",
            user=HEADERS["X-Forwarded-Email"],
            executor={"type": "omnigent", "config": {"harness": "claude-sdk"}},
            guardrails={
                "policies": {
                    "approve_interrupt": {
                        "type": "function",
                        "on": ["tool_call"],
                        "function": {
                            "path": "omnigent.policies.builtins.cel.cel_policy",
                            "arguments": {
                                "expression": (
                                    'event.type == "tool_call" ? '
                                    '{"result": "ASK", "reason": "Approve interrupt"} : null'
                                )
                            },
                        },
                    }
                }
            },
        )
        lead = _agent_in(db_uri, project, agent_id=agent["id"])
    else:
        lead = _agent_in(db_uri, project)
    source, _ = _session_of(lead)
    identity = role if configured_router else LEAD_IDENTITY_UUID
    store = app.state.factory.conversation_store
    store.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: identity})
    assert app.state.factory.identities.set_active_session(
        project, identity, source, expected=None
    )
    if configured_router:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=HEADERS["X-Forwarded-Email"], changes={ROUTER_SETTING: role}
        )
    return client, project, lead


async def _answer_interrupt(
    client,
    proxy,
    spec,
    source: str,
    target: str,
    accept: bool,
    before_answer: Callable[[], None] | None = None,
):
    # This journey guards owner-visible prompts and both decisions through real routes.
    stream = session_stream.subscribe(source, ready_event={"type": "ready"})
    assert (await anext(stream))["type"] == "ready"
    task = asyncio.create_task(
        proxy.call_tool(spec, f"{FACTORY_MCP_SERVICE}__session_interrupt", {"session_id": target})
    )
    try:
        event = await asyncio.wait_for(anext(stream), timeout=15)
        assert event["type"] == "response.elicitation_request"
        await poll_until_async(lambda: pending_approvals.has_pending(source))
        if before_answer is not None:
            before_answer()
        response = await client.post(
            f"/v1/sessions/{source}/elicitations/{event['elicitation_id']}/resolve",
            headers=HEADERS,
            json={"action": "accept" if accept else "decline"},
        )
        assert response.status_code == 202, response.text
        return json.loads(await asyncio.wait_for(task, timeout=15))
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await stream.aclose()


def _assert_bounded_label_reads(statements: list[str]) -> None:
    label_reads = [
        " ".join(sql.lower().split()).replace('"', "").replace("`", "")
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and "conversation_labels" in sql.lower()
    ]
    assert label_reads
    for sql in label_reads:
        assert "conversation_labels.key in (" in sql or "conversation_labels.key =" in sql, sql


@pytest.mark.parametrize(
    "state",
    [
        "lead",
        "configured-router",
        "inherited",
        "remote",
        "remote-rebind",
        "remote-inherited",
        "remote-default",
        "remote-unreachable",
        "remote-inherited-unreachable",
        "remote-lost-after-cancel",
        "remote-send-failed",
        "remote-timeout",
        "remote-unsupported",
        "remote-read-denied",
        "remote-read-only",
        "remote-runner-hangs",
        "ask-accept",
        "ask-decline",
        "ask-moved",
    ],
)
async def test_lead_interrupt_matches_a_persons_stop(
    client_for: Any,  # noqa: F811
    db_uri: str,
    state: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The real runner's cancellation floor and both input stores must match the human route.
    client, project, lead = await _board(
        client_for,
        db_uri,
        configured_router=state == "configured-router",
        ask=state.startswith(("remote", "ask-")),
        project_viewer=state == "remote-read-only",
    )
    app = client._transport.app
    remote = state.startswith("remote")
    no_stop = state in (
        "ask-decline",
        "ask-moved",
        "remote-unreachable",
        "remote-inherited-unreachable",
        "remote-lost-after-cancel",
        "remote-send-failed",
        "remote-timeout",
        "remote-unsupported",
        "remote-read-denied",
        "remote-read-only",
        "remote-runner-hangs",
    )
    refusal_message = {
        "remote-default": "running on another server",
        "remote-read-denied": "Conversation not found",
        "remote-read-only": "needs edit permission",
    }.get(state)
    target_client = client_for("factory") if remote else client
    target_app = target_client._transport.app
    if remote:
        _with_tools(target_client, db_uri)
    plane_calls = []
    receiver_statements: list[str] = []
    router_reads = [0]
    receiver_parent_reads = 0

    def observe_target(_conn, _cursor, sql, _params, context, _many):
        nonlocal receiver_parent_reads
        # Drop the tunnel during authorization, after the receiver's initial route check.
        if (
            plane_calls
            and state in ("remote-unreachable", "remote-inherited-unreachable")
            and current_query_name() == "omnigent.permission_store.resolve_access"
            and target in context.compiled_parameters[0].values()
        ):
            target_app.state.tunnel_registry.deregister(runner_id, retire=False)
            return
        if "FOR UPDATE" in sql or not _conversation_point_reads([sql]):
            return
        read_id = context.compiled_parameters[0].get("conversation_id")
        if plane_calls and parent_id is not None and read_id == parent_id:
            receiver_parent_reads += 1
        if read_id != target:
            return
        if not plane_calls:
            router_reads[-1] += 1
        elif state == "remote-lost-after-cancel" and target in _interrupt_fenced_sessions:
            target_app.state.tunnel_registry.deregister(runner_id, retire=False)

    runner_hanging = asyncio.Event()
    if state in ("remote-timeout", "remote-runner-hangs"):
        monkeypatch.setattr(
            "omnigent.factory.session_control._CROSS_REPLICA_INTERRUPT_TIMEOUT_S", 1.0
        )

    async def remote_interrupt(request):
        plane_calls.append(request)
        if state == "remote-timeout":
            await asyncio.Event().wait()
        if state == "remote-unsupported":
            return SimpleNamespace(result="unsupported")
        with recorded_statements(db_uri, own_work_only=True) as statements:
            reply = await target_app.state.turn_delivery.interrupt(request)
        receiver_statements.extend(statements)
        return reply

    if remote and state != "remote-default":
        app.state.turn_delivery = SimpleNamespace(
            interrupt=remote_interrupt, interrupt_reaches_other_replicas=True
        )
    store = app.state.factory.conversation_store
    host_id = "1234567890abcdef1234567890abcdef"
    if remote or state == "ask-moved":
        HostStore(db_uri).upsert_on_connect(host_id, "target-host", HEADERS["X-Forwarded-Email"])
    runner_id = "interrupt-test"
    old_runner_id = "previous-runner"
    manager = HarnessProcessManager(tmp_parent=tmp_path / "harnesses")
    await manager.start()
    receiver = create_runner_app(server_client=target_client, process_manager=manager)
    outcomes = []
    published = []
    publish = session_stream.publish

    def record_publish(session_id, event, **kwargs):
        published.append((session_id, event.get("type")))
        return publish(session_id, event, **kwargs)

    monkeypatch.setattr(session_stream, "publish", record_publish)
    source = lead[ORCHESTRATION_SOURCE_HEADER]
    spec = AgentSpec(
        spec_version=1,
        mcp_servers=[MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry")],
    )

    async def ingress(request: httpx.Request) -> httpx.Response:
        destination = (
            target_client if request.headers.get(OMNIGENT_SLICE_KEY_HEADER) == host_id else client
        )
        response = await destination._transport.handle_async_request(request)
        if destination is client and request.method == "POST":
            body = json.loads(request.content)
            if (
                body.get("params", {}).get("name") == "session_interrupt"
                and state == "remote-default"
            ):
                # A cross-server refusal must leave the turn and both queues untouched.
                assert store.get_item(target, saved.id) is not None, (
                    "saved input cancelled before routing"
                )
                assert pending_inputs.has_pending(target)
                assert not turn.done()
        return response

    transport = (
        SessionRoutingTransport(transport=httpx.MockTransport(ingress))
        if remote
        else client._transport
    )
    sender = httpx.AsyncClient(transport=transport, base_url="http://test", headers=lead)
    proxy = ProxyMcpManager(lead[ORCHESTRATION_SOURCE_HEADER], sender)
    name = f"{FACTORY_MCP_SERVICE}__session_interrupt"

    async def runner_ingress(request: httpx.Request) -> httpx.Response:
        if state == "remote-send-failed" and request.url.path == f"/v1/sessions/{target}/events":
            raise httpx.ConnectError("runner unreachable", request=request)
        if state == "remote-runner-hangs" and request.url.path == f"/v1/sessions/{target}/events":
            assert target in _interrupt_fenced_sessions
            runner_hanging.set()
            await asyncio.Event().wait()
        return await httpx.ASGITransport(app=receiver).handle_async_request(request)

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner_ingress), base_url="http://runner"
        ) as runner:
            target_app.state.runner_router._clients[runner_id] = runner
            target_app.state.tunnel_registry.register(
                runner_id,
                _FakeWebSocket(),
                HelloFrame(
                    runner_version="test",
                    frame_protocol_version=1,
                    harnesses=["claude-sdk"],
                    envs=["os_sandbox"],
                    capabilities=[],
                ),
            )
            source_runner = store.get_conversation(source).runner_id
            if remote or state.startswith("ask-"):
                app.state.runner_router._clients[source_runner] = runner
                app.state.tunnel_registry.register(
                    source_runner,
                    _FakeWebSocket(),
                    HelloFrame(
                        runner_version="test",
                        frame_protocol_version=1,
                        harnesses=["claude-sdk"],
                        envs=["os_sandbox"],
                        capabilities=[],
                    ),
                )
            if state == "remote-rebind":
                register_test_runner(target_app, old_runner_id, harnesses=["claude-sdk"])
                old_post = AsyncMock(return_value=httpx.Response(204))
                clients = target_app.state.runner_router._clients
                clients[old_runner_id] = SimpleNamespace(post=old_post)
                conversations = target_app.state.session_inputs.conversations
                settle = conversations.settle_pending_inputs
                # Keep the owner's independent write out of the receiver's SQL capture.
                owner_context = contextvars.copy_context()

                def settle_and_rebind(session_id, *, cancel=False):
                    interrupted = settle(session_id, cancel=cancel)
                    if cancel:
                        owner_context.run(
                            store.replace_runner_id,
                            session_id,
                            runner_id,
                            expected_runner_id=old_runner_id,
                        )
                    return interrupted

            observer = observe_activity()
            for as_tool in (True,) if no_stop else (False, True):
                target, _ = _session_of(_agent_in(db_uri, project))
                if state == "remote-read-only":
                    assert app.state.permission_store.revoke(ALICE, target)
                if remote:
                    store.set_host_id(target, host_id, workspace="/work/target")
                parent_id = None
                if state in (
                    "inherited",
                    "remote-inherited",
                    "remote-inherited-unreachable",
                    "remote-default",
                ):
                    assert store.replace_runner_id(target, runner_id)
                    parent_id = target
                    target = store.create_conversation(parent_conversation_id=parent_id).id
                set_session_host(target, None)
                if state == "remote-rebind" and as_tool:
                    assert store.replace_runner_id(target, old_runner_id)
                    monkeypatch.setattr(conversations, "settle_pending_inputs", settle_and_rebind)
                else:
                    assert store.replace_runner_id(target, runner_id)
                original = store.append(
                    target,
                    [
                        NewConversationItem.model_validate(
                            {**_message("Keep context"), "response_id": "prior"}
                        )
                    ],
                )
                pending_inputs.reset_for_tests()
                queued = pending_inputs.record(target, [{"type": "input_text", "text": "queued"}])
                saved = await app.state.session_inputs.enqueue(
                    target,
                    SessionEventInput.model_validate(_message("saved")),
                    user_id=HEADERS["X-Forwarded-Email"],
                    headers=client.headers,
                    first=False,
                )
                if state in ("remote-read-denied", "remote-read-only"):
                    monkeypatch.setenv(
                        "OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials")
                    )
                    if state == "remote-read-only":
                        write_sharing_mode_override(SharingMode.ON)
                        active_project = app.state.factory.project(project)
                        assert active_project is not None
                        assert app.state.factory.project_level(active_project, ALICE) == LEVEL_READ
                    else:
                        write_sharing_mode_override(SharingMode.OFF)
                        assert app.state.permission_store.revoke(
                            HEADERS["X-Forwarded-Email"], target
                        )
                turn = asyncio.create_task(asyncio.Event().wait())
                receiver.state.active_turns[target] = turn
                try:
                    if as_tool:
                        schemas = await proxy.schemas_for(spec)
                        assert name in schemas.tool_names
                        if refusal_message:
                            if state in ("remote-read-denied", "remote-read-only"):
                                local = await target_client.post(
                                    f"/v1/sessions/{target}/events",
                                    headers=lead,
                                    json={"type": "interrupt", "data": {}},
                                )
                                assert local.status_code == (
                                    403 if state == "remote-read-only" else 404
                                )
                                assert refusal_message in local.text
                            # The added preflight must not introduce unbounded label reads.
                            request = Request(
                                {
                                    "type": "http",
                                    "app": app,
                                    "headers": [
                                        (k.lower().encode(), v.encode())
                                        for k, v in {
                                            **lead,
                                            "X-Omnigent-Session-Id": source,
                                        }.items()
                                    ],
                                }
                            )
                            creator, _ = _session_of(_agent_in(db_uri, project))
                            store.set_labels(source, {CREATED_BY_SESSION_LABEL_KEY: creator})
                            conversation = store.get_conversation(source, label_keys=())
                            # The previous Stop's background writes may still be reading.
                            # A direct preflight call needs the HTTP route's Factory ACL scope.
                            with project_session_access_scope(app.state.factory):
                                with recorded_statements(db_uri, own_work_only=True) as statements:
                                    error = await FactoryTools(
                                        app.state.factory
                                    ).preflight_interrupt(
                                        conversation,
                                        {"session_id": target},
                                        {"run_as": HEADERS["X-Forwarded-Email"]},
                                        request,
                                    )
                            assert refusal_message in error
                            if state in ("remote-read-denied", "remote-read-only"):
                                assert error in local.text
                            _assert_bounded_label_reads(statements)
                            response = await sender.post(
                                "/v1/factory/mcp",
                                headers={"X-Omnigent-Session-Id": source},
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "session_interrupt",
                                        "arguments": {"session_id": target},
                                    },
                                },
                            )
                            assert response.status_code == 200, response.text
                            result = response.json()["result"]
                            assert result.get("isError"), result
                            assert refusal_message in result["content"][0]["text"]
                            assert not pending_elicitations.snapshot_for(source)
                            assert plane_calls == []
                            assert not turn.done()
                            assert store.get_item(target, saved.id) == saved
                            assert pending_inputs.has_pending(target)
                            continue
                        if remote or state.startswith("ask-"):

                            def before_answer(target=target, turn=turn):
                                assert plane_calls == [] and not turn.done()
                                router_reads.append(0)
                                if state == "ask-moved":
                                    store.set_host_id(target, host_id, workspace="/work/target")
                                    app.state.tunnel_registry.deregister(runner_id)

                            accept = state != "ask-decline"
                            with _sql_hook(get_or_create_engine(db_uri), observe_target):
                                result = await _answer_interrupt(
                                    client, proxy, spec, source, target, accept, before_answer
                                )
                            if no_stop:
                                if state in (
                                    "remote-unreachable",
                                    "remote-inherited-unreachable",
                                    "remote-lost-after-cancel",
                                    "remote-send-failed",
                                    "remote-timeout",
                                    "remote-runner-hangs",
                                ):
                                    assert "Couldn't confirm the stop" in result.get("error", "")
                                    assert (
                                        "queued messages may already be cancelled"
                                        in result["error"]
                                    )
                                    assert (target, "session.interrupted") not in published
                                    if state == "remote-runner-hangs":
                                        assert runner_hanging.is_set()
                                    assert target not in _interrupt_fenced_sessions
                                    error_type = {
                                        "remote-timeout": "TimeoutError",
                                        "remote-runner-hangs": "TimeoutError",
                                        "remote-send-failed": "OmnigentError",
                                    }.get(state, "WrongReplicaError")
                                    assert any(
                                        record.levelname == "WARNING"
                                        and f"{target} ({error_type})" in record.getMessage()
                                        for record in caplog.records
                                    )
                                elif state in ("ask-moved", "remote-unsupported"):
                                    assert "running on another server" in result.get("error", "")
                                else:
                                    assert result.get("error") in (
                                        "Tool call denied by user",
                                        "Elicitation not found or already resolved",
                                    )
                                assert not turn.done()
                                assert store.get_item(target, saved.id) == (
                                    None
                                    if state
                                    in (
                                        "remote-send-failed",
                                        "remote-runner-hangs",
                                        "remote-lost-after-cancel",
                                    )
                                    else saved
                                )
                                assert pending_inputs.has_pending(target)
                                assert queued in pending_inputs.pending_ids(target)
                                assert len(plane_calls) == int(remote)
                                if state == "remote-inherited-unreachable":
                                    assert receiver_parent_reads == 1
                                continue
                        else:
                            result = json.loads(
                                await proxy.call_tool(spec, name, {"session_id": target})
                            )
                        assert "requested" in result.pop("note").lower()
                        assert len(plane_calls) == (1 if remote else 0)
                        if state == "remote-rebind":
                            old_post.assert_not_called()
                        if remote:
                            _assert_bounded_label_reads(receiver_statements)
                            # The receiver reads the target again only after cancellation.
                            reads = [
                                sql
                                for sql in _conversation_point_reads(receiver_statements)
                                if "FOR UPDATE" not in sql
                            ]
                            # One router read before approval, one on retry and one on execution.
                            parent_reads = int(parent_id is not None)
                            assert (router_reads, len(reads), receiver_parent_reads) == (
                                [1, 2],
                                2 + parent_reads,
                                parent_reads,
                            )
                    else:
                        if remote:
                            fences = set(_interrupt_fenced_sessions)
                            pending = pending_inputs.snapshot_for(target)
                            with (
                                recorded_statements(db_uri, own_work_only=True) as statements,
                                patch.object(
                                    session_stream, "publish", wraps=session_stream.publish
                                ) as publish_spy,
                                patch.object(
                                    app.state.session_inputs,
                                    "cancel",
                                    wraps=app.state.session_inputs.cancel,
                                ) as cancel,
                            ):
                                refused = await client.post(
                                    f"/v1/sessions/{target}/events",
                                    headers=HEADERS,
                                    json={"type": "interrupt"},
                                )
                            assert refused.status_code == 400, refused.text
                            error = refused.json()["error"]
                            assert error["code"] == "wrong_replica"
                            assert error["slice_key"] == host_id
                            assert error["slice_key_header"] == OMNIGENT_SLICE_KEY_HEADER
                            host_reads = [
                                sql
                                for sql in statements
                                if sql.lstrip().upper().startswith("SELECT")
                                and "from hosts" in sql.lower()
                            ]
                            assert len(host_reads) == 1, host_reads
                            assert not any(
                                call.args[0] == target
                                and call.args[1]["type"] == "session.interrupted"
                                for call in publish_spy.call_args_list
                            )
                            cancel.assert_not_awaited()
                            assert set(_interrupt_fenced_sessions) == fences
                            assert pending_inputs.snapshot_for(target) == pending
                            assert store.get_item(target, saved.id) == saved
                            assert receiver.state.active_turns[target] is turn
                            assert not turn.done()
                        response = await target_client.post(
                            f"/v1/sessions/{target}/events",
                            headers=HEADERS,
                            json={"type": "interrupt", "data": {}},
                        )
                        assert response.status_code == 202, response.text
                        result = response.json()
                    assert turn.cancelled()
                    if state in ("lead", "remote"):
                        # Tool stops have no HTTP response, including across replicas.
                        # Ignore logs from replicas that refused routing, and the
                        # interruption marker the runner saves once the turn is cancelled.
                        (stop,) = [
                            r
                            for r in observer.named("session.input")
                            if r.session_id == target
                            and r.error is None
                            and r.body.type == "interrupt"
                        ]
                        assert stop.http_status == (None if as_tool else 202)
                    assert target not in receiver.state.active_turns
                    assert store.get_item(target, original[0].id).data == original[0].data
                    outcomes.append(
                        (
                            result,
                            store.get_item(target, saved.id),
                            pending_inputs.has_pending(target),
                            queued in pending_inputs.pending_ids(target),
                        )
                    )
                finally:
                    turn.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await turn
                    receiver.state.active_turns.pop(target, None)
                    _interrupt_fenced_sessions.discard(target)
                    set_session_host(target, None)
    finally:
        if state == "remote-rebind":
            target_app.state.tunnel_registry.deregister(old_runner_id)
            target_app.state.runner_router._clients.pop(old_runner_id, None)
        if remote or state.startswith("ask-"):
            app.state.tunnel_registry.deregister(source_runner)
            app.state.runner_router._clients.pop(source_runner, None)
        await sender.aclose()
        await manager.shutdown()
        pending_inputs.reset_for_tests()
        target_app.state.tunnel_registry.deregister(runner_id)
        target_app.state.runner_router._clients.pop(runner_id, None)
    if no_stop:
        assert outcomes == []
    elif state == "remote-default":
        assert outcomes == [({"queued": False}, None, False, True)]
    else:
        assert outcomes[0] == outcomes[1] == ({"queued": False}, None, False, True)


@pytest.mark.parametrize(
    "refusal",
    [
        "foreign",
        "unfiled",
        "personal",
        "non-lead",
        "token-mismatch",
        "legacy-token",
        "side-chat",
        "creator-side-chat",
        "stale-lead",
        "offline",
        "unbound",
        "split-plane",
    ],
)
async def test_interrupt_refuses_unverified_or_out_of_scope_control(
    client_for: Any,  # noqa: F811
    db_uri: str,
    refusal: str,
) -> None:
    # This security grid guards identity spoofing and scope leaks without weakening any guard.
    client, project, lead = await _board(client_for, db_uri)
    if refusal == "split-plane":
        client = client_for("factory", plane="session")
        _with_tools(client, db_uri)
    app = client._transport.app
    store = app.state.factory.conversation_store
    target, _ = _session_of(_agent_in(db_uri, project))
    source, _ = _session_of(lead)
    if refusal == "foreign":
        foreign = await _project(client, db_uri)
        target, _ = _session_of(_agent_in(db_uri, foreign))
    elif refusal == "unfiled":
        store.set_conversation_project(target, None)
    elif refusal == "personal":
        target = _seed_session(db_uri, BOB)
    elif refusal == "non-lead":
        lead = _agent_in(db_uri, project)
    elif refusal == "token-mismatch":
        lead[RUNNER_TUNNEL_TOKEN_HEADER] = _agent_in(db_uri, project)[RUNNER_TUNNEL_TOKEN_HEADER]
    elif refusal == "legacy-token":
        # The legacy gateway accepts a server token, but it must grant no interrupt authority.
        token = _agent_in(db_uri, project)[RUNNER_TUNNEL_TOKEN_HEADER]
        lead[RUNNER_TUNNEL_TOKEN_HEADER] = token
        app.state.runner_tunnel_tokens = {token}
        client.headers[ORCHESTRATION_SOURCE_HEADER] = source
        listed = await _rpc(client, lead, "tools/list", endpoint=f"/v1/mcp/{FACTORY_MCP_SERVICE}")
        assert listed.status_code == 200, listed.text
        assert any(t["name"] == "session_interrupt" for t in listed.json()["result"]["tools"])
    elif refusal == "unbound":
        target = _seed_session(db_uri, HEADERS["X-Forwarded-Email"])
        store.set_conversation_project(target, project)
    elif refusal == "creator-side-chat":
        creator, _ = _session_of(_agent_in(db_uri, project))
        store.set_labels(source, {CREATED_BY_SESSION_LABEL_KEY: creator})
        store.set_labels(creator, {SIDE_CHAT_SOURCE_LABEL_KEY: target})
        store.set_labels(target, {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"})
    elif refusal == "side-chat":
        store.set_labels(source, {SIDE_CHAT_SOURCE_LABEL_KEY: target})
        store.set_labels(target, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    elif refusal == "stale-lead":
        successor = _agent_in(db_uri, project)[ORCHESTRATION_SOURCE_HEADER]
        store.set_labels(successor, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
        assert app.state.factory.identities.set_active_session(
            project, LEAD_IDENTITY_UUID, successor, expected=source
        )
    queued = pending_inputs.record(target, [{"type": "input_text", "text": "keep queued"}])
    saved = None
    if refusal in ("offline", "unbound", "legacy-token"):
        saved = await app.state.session_inputs.enqueue(
            target,
            SessionEventInput.model_validate(_message("saved")),
            user_id=HEADERS["X-Forwarded-Email"],
            headers=client.headers,
            first=False,
        )
    try:
        response = await _rpc(
            client,
            lead,
            "tools/call",
            {
                "name": "session_interrupt",
                "arguments": {"session_id": target},
            },
            endpoint=f"/v1/mcp/{FACTORY_MCP_SERVICE}"
            if refusal == "legacy-token"
            else "/v1/factory/mcp",
        )
        if response.status_code == 200:
            assert response.json()["result"]["isError"], response.text
            error = response.json()["result"]["content"][0]["text"]
            if refusal in ("offline", "unbound", "split-plane"):
                assert "press Stop" in error
                expected = {
                    "offline": "offline",
                    "unbound": "isn't bound",
                    "split-plane": "isn't available",
                }
                assert expected[refusal] in error
                assert "resume" not in error
            elif refusal in ("side-chat", "creator-side-chat"):
                assert "side chat" in error and "role's own session" in error
            else:
                assert "Only the project's router can interrupt its sessions" in error
        else:
            assert refusal == "token-mismatch" and response.status_code == 403, response.text
            assert any(
                message in response.text
                for message in (
                    "This agent cannot change that session",
                    "Factory tools require the session's runner",
                )
            ), response.text
        assert pending_inputs.has_pending(target)
        if saved is not None:
            assert store.get_item(target, saved.id) == saved
        assert queued in pending_inputs.pending_ids(target)
        assert target not in _interrupt_fenced_sessions
    finally:
        pending_inputs.reset_for_tests()
