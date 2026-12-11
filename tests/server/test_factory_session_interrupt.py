"""Guard live-Lead interrupt authority and parity with a person's Stop on real stores."""

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.entities import NewConversationItem
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.runner import create_runner_app
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runtime import pending_inputs
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server.routes._sessions.common import _interrupt_fenced_sessions
from omnigent.server.schemas import SessionEventInput
from omnigent.session_host import SessionRoutingTransport, set_session_host
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.host_store import HostStore
from tests._helpers.statements import recorded_statements
from tests.runner.test_routing import _FakeWebSocket
from tests.server.routes.test_factory_identity_sessions import (
    HEADERS,
    _agent_in,
    _message,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import _project
from tests.server.test_factory_lifecycle import FACTORY_TABLES
from tests.server.test_factory_tools import _rpc, _session_of, _with_tools
from tests.server.test_project_access_provider import BOB, _seed_session

pytestmark = pytest.mark.asyncio


async def _board(make_client: Any, db_uri: str, *, configured_router: bool = False):
    client = make_client("factory")
    _with_tools(client, db_uri)
    project, role = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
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


@pytest.mark.parametrize(
    "state", ["lead", "configured-router", "inherited", "remote", "remote-inherited"]
)
async def test_lead_interrupt_matches_a_persons_stop(
    client_for: Any,  # noqa: F811
    db_uri: str,
    state: str,
    tmp_path: Path,
) -> None:
    # The real runner's cancellation floor and both input stores must match the human route.
    client, project, lead = await _board(
        client_for, db_uri, configured_router=state == "configured-router"
    )
    app = client._transport.app
    remote = state.startswith("remote")
    target_client = client_for("factory") if remote else client
    target_app = target_client._transport.app
    if remote:
        _with_tools(target_client, db_uri)
    store = app.state.factory.conversation_store
    host_id = "1234567890abcdef1234567890abcdef"
    if remote:
        HostStore(db_uri).upsert_on_connect(host_id, "target-host", HEADERS["X-Forwarded-Email"])
    runner_id = "interrupt-test"
    manager = HarnessProcessManager(tmp_parent=tmp_path / "harnesses")
    await manager.start()
    receiver = create_runner_app(server_client=target_client, process_manager=manager)
    outcomes = []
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
            if body.get("params", {}).get("name") == "session_interrupt":
                # A routing refusal must leave both queues untouched before the other replica acts.
                assert store.get_item(target, saved.id) is not None, (
                    "saved input cancelled before routing"
                )
                assert pending_inputs.has_pending(target)
                assert not turn.done()
                assert response.status_code == 400
        return response

    transport = (
        SessionRoutingTransport(transport=httpx.MockTransport(ingress))
        if remote
        else client._transport
    )
    sender = httpx.AsyncClient(transport=transport, base_url="http://test", headers=lead)
    proxy = ProxyMcpManager(lead[ORCHESTRATION_SOURCE_HEADER], sender)
    name = f"{FACTORY_MCP_SERVICE}__session_interrupt"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=receiver), base_url="http://runner"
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
            for as_tool in (False, True):
                target, _ = _session_of(_agent_in(db_uri, project))
                if remote:
                    store.set_host_id(target, host_id, workspace="/work/target")
                if state in ("inherited", "remote-inherited"):
                    assert store.replace_runner_id(target, runner_id)
                    target = store.create_conversation(parent_conversation_id=target).id
                set_session_host(target, None)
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
                turn = asyncio.create_task(asyncio.Event().wait())
                receiver.state.active_turns[target] = turn
                try:
                    if as_tool:
                        schemas = await proxy.schemas_for(spec)
                        assert name in schemas.tool_names
                        result = json.loads(
                            await proxy.call_tool(spec, name, {"session_id": target})
                        )
                        assert "requested" in result.pop("note").lower()
                    else:
                        response = await target_client.post(
                            f"/v1/sessions/{target}/events",
                            headers=HEADERS,
                            json={"type": "interrupt", "data": {}},
                        )
                        assert response.status_code == 202, response.text
                        result = response.json()
                    assert turn.cancelled()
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
        await sender.aclose()
        await manager.shutdown()
        pending_inputs.reset_for_tests()
        target_app.state.tunnel_registry.deregister(runner_id)
        target_app.state.runner_router._clients.pop(runner_id, None)
    assert outcomes[0] == outcomes[1]
    assert outcomes[1] == ({"queued": False}, None, False, True)


@pytest.mark.parametrize(
    "refusal",
    [
        "foreign",
        "unfiled",
        "personal",
        "non-lead",
        "token-mismatch",
        "side-chat",
        "stale-lead",
        "offline",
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
    if refusal == "offline":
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
        )
        if response.status_code == 200:
            assert response.json()["result"]["isError"], response.text
            if refusal in ("offline", "split-plane"):
                assert "press Stop" in response.json()["result"]["content"][0]["text"]
        else:
            assert response.status_code == 403, response.text
        assert pending_inputs.has_pending(target)
        if saved is not None:
            assert store.get_item(target, saved.id) == saved
        assert queued in pending_inputs.pending_ids(target)
        assert target not in _interrupt_fenced_sessions
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.parametrize("state", ["factory-off", "unfiled"])
async def test_sessions_outside_factory_get_no_interrupt_tool(
    client_for: Any,  # noqa: F811
    db_uri: str,
    state: str,
) -> None:
    # This security grid proves the existing Factory gate still hides the new control surface.
    client = client_for("" if state == "factory-off" else "factory")
    _with_tools(client, db_uri)
    project, _ = await _project_with_identity(client, db_uri, factory_on=True)
    source = _agent_in(db_uri, project)
    if state == "unfiled":
        client._transport.app.state.factory.conversation_store.set_conversation_project(
            source[ORCHESTRATION_SOURCE_HEADER], None
        )
    with recorded_statements(db_uri) as statements:
        response = await _rpc(client, source, "tools/list")
    assert response.status_code == (404 if state == "factory-off" else 403), response.text
    assert not any(table in sql for sql in statements for table in FACTORY_TABLES)
