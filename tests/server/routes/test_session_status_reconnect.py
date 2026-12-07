"""A queued runner status must not strand a completed turn after reconnect."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from omnigent import runtime
from omnigent.runner import app as runner_module
from omnigent.runner.app import create_runner_app
from omnigent.runtime import session_stream
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import common, orchestration
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.budgets import budget


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confirmed", "next_turn"),
    [(True, False), (False, False), (True, True)],
    ids=["completed-stop", "completed-quiescence", "new-turn-stop"],
)
async def test_completed_turn_stays_idle_after_draining_runner_reconnect_backlog(
    db_uri: str,
    next_turn: bool,
    confirmed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        runner_module,
        "_server_accepts_inferred_status",
        runner_module._server_accepts_inferred_status,
    )
    monkeypatch.setattr(
        runner_module,
        "_server_accepts_input_only_failures",
        runner_module._server_accepts_input_only_failures,
    )
    # Two transports can deliver one turn's status in a different order after an outage.
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    server = FastAPI()
    server.include_router(
        sessions.create_sessions_router(store, SqlAlchemyAgentStore(db_uri)), prefix="/v1"
    )
    previous_runner = runtime.get_runner_client()
    observed = session_stream.subscribe(session_id, ready_event={"type": "test.ready"})
    await anext(observed)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="http://server"
        ) as server_client:
            runner = create_runner_app(
                process_manager=HarnessProcessManager(), server_client=server_client
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=runner), base_url="http://runner"
            ) as runner_client:
                runtime.set_runner_client(runner_client)
                # The old working edge is held while its runner stream is disconnected.
                backlog: asyncio.Queue = asyncio.Queue()
                runner_module._session_event_queues_ref[session_id] = backlog
                backlog.put_nowait({"type": "session.terminal_pending", "pending": False})
                backlog.put_nowait({"type": "session.status", "status": "running"})
                response = await server_client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "external_session_status",
                        "data": {"status": "idle", "turn_completed": confirmed},
                    },
                )
                assert response.status_code == 202, response.text
                assert common._session_status_cache[session_id] == "idle"
                # No more agent work occurs; the reconnect drains only retained events.
                if next_turn:
                    backlog.put_nowait({"type": "session.status", "status": "running"})
                backlog.put_nowait(None)
                stream_route = next(
                    route
                    for route in runner.routes
                    if isinstance(route, APIRoute)
                    and route.path == "/v1/sessions/{session_id}/stream"
                )
                stream_response = await stream_route.endpoint(
                    session_id, accepts_inferred_status=True, accepts_input_only_failures=True
                )

                class RunnerStream(httpx.AsyncByteStream):
                    async def __aiter__(self) -> AsyncIterator[bytes]:
                        async for chunk in stream_response.body_iterator:
                            yield chunk

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(200, stream=RunnerStream())
                    ),
                    base_url="http://runner",
                ) as relay_client:
                    await asyncio.wait_for(
                        orchestration._relay_runner_stream_once(session_id, relay_client, store),
                        timeout=budget(5.0),
                    )
                session_stream.close(session_id)
                events = [event async for event in observed]
                statuses = [
                    event["status"] for event in events if event["type"] == "session.status"
                ]
                assert any(event["type"] == "session.terminal_pending" for event in events)
                assert statuses[0] == "idle"
                expected = "running" if next_turn or not confirmed else "idle"
                assert statuses[-1] == expected, statuses
                assert common._session_status_cache[session_id] == expected
    finally:
        runtime.set_runner_client(previous_runner)
        runner_module._session_event_queues_ref.pop(session_id, None)
        orchestration._relinquish_session_live_state(session_id)
        session_stream.close(session_id)
        await observed.aclose()
