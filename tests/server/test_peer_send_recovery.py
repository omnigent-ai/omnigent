"""Peer-send route outcomes distinguish saved inputs from pre-save refusals."""

import json

import httpx
import pytest
from fastapi import APIRouter, FastAPI

from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.session_message import execute_message_tool
from omnigent.runtime import get_runner_client, set_runner_client
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes.sessions.routes_events import register_events_routes
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


async def test_persisted_peer_send_is_accepted_once(auth_app, db_uri):
    # The actual route can save a peer input before returning 503; retrying duplicates it.
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("owner@example.test")
    token = "test-peer-runner-token"
    source = conversations.create_conversation(runner_id=token_bound_runner_id(token))
    target = conversations.create_conversation()
    for conversation in (source, target):
        permissions.grant("owner@example.test", conversation.id, LEVEL_OWNER)

    # Use the real route's embedded-client configuration, without any runner lifespan.
    app = FastAPI(exception_handlers=auth_app.exception_handlers)
    app.state = auth_app.state
    router = APIRouter(prefix="/v1")
    register_events_routes(
        router,
        conversation_store=conversations,
        agent_store=SqlAlchemyAgentStore(db_uri),
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header"),
    )
    app.include_router(router)
    forwards = []
    responses = []

    def unavailable(request):
        forwards.append(json.loads(request.content))
        raise httpx.ConnectError("Runner connection refused", request=request)

    async def record(response):
        await response.aread()
        responses.append((response.status_code, response.json()))

    previous = get_runner_client()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unavailable), base_url="http://runner"
    ) as runner:
        set_runner_client(runner)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://server",
                headers={
                    "X-Forwarded-Email": "owner@example.test",
                    RUNNER_TUNNEL_TOKEN_HEADER: token,
                },
                event_hooks={"response": [record]},
            ) as client:
                result = json.loads(
                    await execute_message_tool(
                        {"session_id": target.id, "message": "Recover this task"},
                        client,
                        source.id,
                    )
                )
        finally:
            set_runner_client(previous)
    assert result.get("queued") is True, result
    assert "reconnects" in result["detail"]
    assert len(responses) == len(forwards) == 1
    status, response = responses[0]
    assert status == 503 and response["error"]["code"] == "runner_unavailable"
    assert "message was persisted but could not be delivered" in response["error"]["message"]
    items = conversations.list_items(target.id).data
    assert len(items) == 1
    assert items[0].type == "message" and items[0].data.role == "user"
    assert "Recover this task" in items[0].data.content[0]["text"]


@pytest.mark.parametrize("code", ["host_offline", "runner_capability_mismatch"])
async def test_pre_save_route_refusals_store_no_input(
    auth_app, db_uri, tmp_path, monkeypatch, code
):
    # Real admission paths document that each pre-save code leaves no saved peer input.
    from uuid import uuid4

    from omnigent._wrapper_labels import CODEX_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.routes import sessions
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import build_agent_bundle, register_test_runner

    owner = "owner@example.test"
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(owner)
    token = "test-peer-runner-token"
    source = conversations.create_conversation(runner_id=token_bound_runner_id(token))
    permissions.grant(owner, source.id, LEVEL_OWNER)
    previous = get_runner_client()
    set_runner_client(None)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=auth_app),
            base_url="http://server",
            headers={"X-Forwarded-Email": owner, RUNNER_TUNNEL_TOKEN_HEADER: token},
        ) as client:
            if code == "host_offline":
                host_id = uuid4().hex
                hosts = HostStore(db_uri)
                hosts.upsert_on_connect(host_id, "offline-peer-host", owner)
                hosts.set_offline(host_id)
                auth_app.state.host_store = hosts
                target = conversations.create_conversation(
                    host_id=host_id, workspace=str(tmp_path)
                )
                conversations.set_labels(
                    target.id, {WRAPPER_LABEL_KEY: CODEX_NATIVE_WRAPPER_VALUE}
                )
                permissions.grant(owner, target.id, LEVEL_OWNER)
                monkeypatch.setattr(sessions, "_HOST_BOUND_RUNNER_CONNECT_GRACE_S", 0.0)
                monkeypatch.setattr(sessions, "_HOST_RECONNECT_GRACE_S", 0.0)
            else:
                bundle = build_agent_bundle(
                    "restricted-agent",
                    os_env={
                        "type": "caller_process",
                        "sandbox": {
                            "type": "linux_bwrap",
                            "tcp_egress": [
                                {"name": "db", "host": "db.example.test", "port": 5432}
                            ],
                        },
                    },
                )
                created = await client.post(
                    "/v1/sessions",
                    data={"metadata": "{}"},
                    files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
                )
                assert created.status_code == 201, created.text
                target = conversations.get_conversation(created.json()["session_id"])
                assert target is not None
                register_test_runner(auth_app, "old-peer-runner", owner=owner)
                conversations.set_runner_id(target.id, "old-peer-runner")
            if code == "runner_capability_mismatch":
                responses = []

                async def record(response):
                    await response.aread()
                    responses.append(response)

                client.event_hooks["response"] = [record]
                result = json.loads(
                    await execute_message_tool(
                        {"session_id": target.id, "message": "Do not save this yet"},
                        client,
                        source.id,
                    )
                )
                assert result["delivery"] == "refused"
                assert "TCP egress support" in result["detail"]
                [response] = responses
            else:
                response = await client.post(
                    f"/v1/sessions/{target.id}/events",
                    headers={
                        ORCHESTRATION_SOURCE_HEADER: source.id,
                        "x-omnigent-hold-when-host-offline": "on",
                    },
                    json={"type": "session_message", "data": {"message": "Do not save this yet"}},
                )
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == code, response.text
            assert conversations.list_items(target.id).data == []
    finally:
        set_runner_client(previous)
        if code == "runner_capability_mismatch":
            auth_app.state.tunnel_registry.deregister("old-peer-runner")
