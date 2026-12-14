"""A posted message resolves its runner from the session row the handler already loaded."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.host.frames import CAP_MCP_REGISTRY, CAP_TCP_EGRESS
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes._sessions.helpers import _get_runner_client_impl
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_agent
from tests.server.integration.test_session_host_launch import _NoopRunnerWS

pytestmark = pytest.mark.asyncio

_RUNNER_ID = "runner_0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize("initially_missing", [False, True])
async def test_message_post_resolves_runner_without_rereading_session(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    initially_missing: bool,
) -> None:
    """The runner resolution gets the handler's row, so it runs no session read of its own.

    Before the fix each message re-read the conversation (three statements) inside
    the resolver, even though the handler had just loaded and authorized it.
    """
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client)
    conversation = store.create_conversation(agent_id=agent["id"], runner_id=_RUNNER_ID)
    app.state.tunnel_registry.register(
        _RUNNER_ID,
        _NoopRunnerWS(),
        HelloFrame(
            runner_version="0.1.0-test",
            frame_protocol_version=1,
            capabilities=[CAP_MCP_REGISTRY, CAP_TCP_EGRESS],
            harnesses=["claude-native", "codex"],
            envs=[],
        ),
    )
    statements_per_resolution: list[int] = []
    resolver_kwargs: list[dict[str, Any]] = []
    statements: list[str] = []
    timeline: list[str] = []
    original_read = SqlAlchemyConversationStore.get_conversation

    def record_read(self: SqlAlchemyConversationStore, conversation_id: str, **kwargs: Any) -> Any:
        if conversation_id == conversation.id:
            timeline.append("read")
        return original_read(self, conversation_id, **kwargs)

    def forward(_request: httpx.Request) -> httpx.Response:
        timeline.append("forward")
        return httpx.Response(202, json={})

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(forward),
        base_url="http://runner",
    )

    async def _resolve(session_id: str, runner_router: Any, **kwargs: Any) -> Any:
        before = len(statements)
        routed = await _get_runner_client_impl(session_id, runner_router, **kwargs)
        statements_per_resolution.append(len(statements) - before)
        resolver_kwargs.append(kwargs)
        timeline.append("route")
        if initially_missing and len(resolver_kwargs) == 1:
            return None
        return fake_runner if routed is not None else None

    def _count_statement(*event_args: Any) -> None:
        statements.append(event_args[2])

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", record_read)
    monkeypatch.setattr(sessions_module, "_ensure_runner_relay_ready", AsyncMock())
    monkeypatch.setattr(sessions_module, "_get_runner_client", _resolve)
    event.listen(store._engine, "before_cursor_execute", _count_statement)
    try:
        response = await client.post(
            f"/v1/sessions/{conversation.id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            },
        )
    finally:
        event.remove(store._engine, "before_cursor_execute", _count_statement)
        await fake_runner.aclose()

    assert response.status_code == 202, response.text
    assert resolver_kwargs and all(
        kwargs.get("conversation") is not None for kwargs in resolver_kwargs
    )
    assert statements_per_resolution == [0] * len(statements_per_resolution)

    first_route = timeline.index("route")
    first_forward = timeline.index("forward")
    if initially_missing:
        # Recovery can rebind the session and must refresh the dispatch row.
        last_route = max(index for index, item in enumerate(timeline) if item == "route")
        assert "read" in timeline[last_route:first_forward]
    else:
        # Dispatch reuses the row that successfully resolved the runner.
        assert "read" not in timeline[first_route:first_forward]
