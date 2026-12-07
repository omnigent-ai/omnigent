"""Automatic messages survive a lost acknowledgement without another saved input."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.runner import journal_tools, pending_approvals, subagent_work
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.scheduled_context import scheduled_run_scope
from omnigent.server.scheduled import fire
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.runner.test_routing import _FakeWebSocket
from tests.server.helpers import create_test_agent


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["wake", "workflow_answer", "reminder"])
@pytest.mark.parametrize("window", ["before_send", "reply_lost"])
async def test_automatic_input_retry_after_save_is_one_message(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, kind: str, db_uri: str, window: str
) -> None:
    """The save-to-ack crash window crosses real HTTP routes and stores for each producer."""
    seen: list[str] = []
    runner_attempts = 0

    class RunnerStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"session.heartbeat"}\n\n'
            await asyncio.Future()

    def runner(request: httpx.Request) -> httpx.Response:
        nonlocal runner_attempts
        if request.method == "GET":
            return httpx.Response(
                200, stream=RunnerStream(), headers={"content-type": "text/event-stream"}
            )
        if (
            request.url.path.endswith("/events")
            and json.loads(request.content).get("type") == "message"
        ):
            runner_attempts += 1
            if runner_attempts == 1 and window == "before_send":
                raise httpx.ConnectError("The runner was never reached", request=request)
        return httpx.Response(202, json={"queued": True})

    class LoseAcknowledgement(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            response = await super().handle_async_request(request)
            if request.url.path.endswith("/events"):
                expected = 503 if not seen and window == "before_send" else 202
                assert response.status_code == expected, await response.aread()
                seen.append(request.url.path)
                if len(seen) == 1:
                    await response.aclose()
                    raise httpx.ReadTimeout(
                        "The server saved the input; its reply was lost", request=request
                    )
            return response

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner"
    ) as runner_client:
        # The fake runner is an outside HTTP boundary; routing and stores stay real.
        app.state.runner_router._clients["test-runner"] = runner_client
        app.state.tunnel_registry.register(
            "test-runner",
            _FakeWebSocket(),
            HelloFrame(
                runner_version="test",
                frame_protocol_version=1,
                harnesses=["claude-sdk"],
                envs=["os_sandbox"],
                capabilities=[],
            ),
        )
        try:
            async with httpx.AsyncClient(
                transport=LoseAcknowledgement(app=app), base_url="http://test"
            ) as client:
                agent = await create_test_agent(client)
                created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
                assert created.status_code == 201, created.text
                session_id = created.json()["id"]
                assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, "test-runner")
                if kind == "wake":
                    assert await subagent_work._deliver_subagent_wake_post(
                        client, session_id, "A result is waiting"
                    )
                elif kind == "workflow_answer":

                    async def answer() -> pending_approvals.Verdict:
                        return pending_approvals.Verdict(approved=False)

                    journal_tools._deliver_answer_as_message(
                        asyncio.create_task(answer()),
                        server_client=client,
                        conversation_id=session_id,
                        step="Review",
                        questions=[],
                        elicitation_id="question-1",
                    )
                    delivery = next(
                        task
                        for task in asyncio.all_tasks()
                        if task.get_name() == "workflow-answer:question-1"
                    )
                    await asyncio.wait_for(delivery, timeout=10)
                else:
                    run = ScheduledRunLogContext(
                        task_id="a" * 32,
                        run_id="b" * 32,
                        task_workspace_id=0,
                        scheduled_at=1000,
                        trigger_key="occurrence-1",
                        target="connected_host",
                        session_mode="continue",
                    )
                    clock = [1000.0]
                    monkeypatch.setattr(fire.time, "time", lambda: clock[0])
                    with scheduled_run_scope(run):
                        first = fire._prompt_event("Check the release")
                        with pytest.raises(httpx.ReadTimeout):
                            await client.post(
                                f"/v1/sessions/{session_id}/events", json=first.model_dump()
                            )
                    clock[0] += 30
                    # Recovery rebuilds the event in a fresh context after the first save.
                    with scheduled_run_scope(run):
                        retry = fire._prompt_event("Check the release")
                        response = await client.post(
                            f"/v1/sessions/{session_id}/events", json=retry.model_dump()
                        )
                        assert response.status_code == 202, response.text
                messages = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
                assert len(seen) == 2
                assert len([item for item in messages if item["type"] == "message"]) == 1
        finally:
            from omnigent.server.routes import sessions

            for handle in list(sessions._runner_relay_tasks.values()):
                handle.task.cancel()
            await asyncio.gather(
                *(handle.task for handle in list(sessions._runner_relay_tasks.values())),
                return_exceptions=True,
            )
            await app.state.runner_router.aclose()
