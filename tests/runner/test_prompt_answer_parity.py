"""Strict prompt receipts preserve human interruption, wake attribution and waiter ownership."""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from pathlib import Path

import httpx

from omnigent.entities.workflow_questions import workflow_elicitation_id
from omnigent.runner import create_runner_app, journal_tools, pending_approvals
from omnigent.runtime.harnesses import _HARNESS_MODULES
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from tests._helpers.polling import poll_until_async
from tests.runtime.harnesses.test_scaffold import _stream_iter


async def test_strict_decline_stops_a_running_mcp_turn(monkeypatch):
    """A taken MCP decline cancels the actual harness turn rather than merely denying its tool."""
    monkeypatch.setitem(
        _HARNESS_MODULES,
        "prompt-answer-fixture",
        "tests.runtime.harnesses._test_scaffold_harnesses",
    )
    monkeypatch.setenv("HARNESS_TEST_FIXTURE", "cancellable")
    monkeypatch.setenv("PYTHONPATH", str(Path.cwd()))
    sid, eid = "strict-running-turn", "elicit_claude_mcp_strict_decline"
    with tempfile.TemporaryDirectory(prefix="prompt-answer-") as temporary:
        manager = HarnessProcessManager(tmp_parent=Path(temporary))
        await manager.start()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
            base_url="http://server.test",
        ) as server:
            app = create_runner_app(process_manager=manager, server_client=server)
            waiter = asyncio.create_task(
                pending_approvals.wait_for_user_verdict(
                    elicitation_id=eid, conversation_id=sid, publish_event=lambda *_: None
                )
            )
            try:
                await poll_until_async(lambda: pending_approvals.has_pending(sid))
                harness = await manager.get_client(sid, "prompt-answer-fixture")
                events = []
                async with (
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://runner.test"
                    ) as runner,
                    harness.stream(
                        "POST",
                        f"/v1/sessions/{sid}/events",
                        json={
                            "type": "message",
                            "role": "user",
                            "model": "test-agent",
                            "content": [],
                        },
                    ) as response,
                ):
                    async for event in _stream_iter(response):
                        events.append(event)
                        if event.event == "response.in_progress":
                            receipt = await runner.post(
                                f"/v1/sessions/{sid}/elicitations/{eid}/resolve",
                                json={"result": {"action": "decline"}},
                            )
                            assert receipt.status_code == 200, receipt.text
                            assert receipt.json() == {"outcome": "accepted"}
                assert not (await waiter).approved
                assert events[-1].event == "response.cancelled"
                assert [
                    event.data["delta"]
                    for event in events
                    if event.event == "response.output_text.delta"
                ] == ["cancelled"]
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
                await manager.shutdown()


async def test_strict_detached_answer_honors_the_live_actor_switch(monkeypatch):
    """Disabling attribution keeps a detached workflow wake resumable as an ordinary message."""
    monkeypatch.setenv("OMNIGENT_DEFERRED_WAKE_ACTOR", "1")
    sid, call_id = "strict-workflow-answer", "late-answer"
    eid = workflow_elicitation_id(sid, f"tool:{call_id}")
    asked = asyncio.Event()
    wakes = []
    resumed = []

    def server_response(request):
        if request.url.path.endswith("/events"):
            body = json.loads(request.content)
            wakes.append(body)
            # A departed actor's wake is acknowledged without resuming the session.
            if body.get("created_by") == "departed@example.test":
                return httpx.Response(202, json={"queued": False, "actor_without_edit": True})
            resumed.append(body["data"]["content"])
            return httpx.Response(202, json={"queued": True})
        return httpx.Response(
            200,
            json={"elicitation_id": eid, "entry": {"kind": "status", "step": "deploy"}},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server_response), base_url="http://server.test"
    ) as server:
        app = create_runner_app(server_client=server)
        asking = asyncio.create_task(
            journal_tools.execute_journal_tool(
                "sys_workflow_request_input",
                json.dumps(
                    {
                        "step": "deploy",
                        "questions": [
                            {
                                "question": "Deploy now?",
                                "header": "Deploy",
                                "options": [{"label": "Deploy"}, {"label": "Wait"}],
                            }
                        ],
                    }
                ),
                server_client=server,
                conversation_id=sid,
                call_id=call_id,
                publish_event=lambda *_: asked.set(),
            )
        )
        try:
            await asyncio.wait_for(asked.wait(), 5)
            asking.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asking
            assert journal_tools.answer_arrives_as_message(eid)
            assert not pending_approvals.has_pending(sid)
            monkeypatch.setenv("OMNIGENT_DEFERRED_WAKE_ACTOR", "0")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner.test"
            ) as runner:
                response = await runner.post(
                    f"/v1/sessions/{sid}/elicitations/{eid}/resolve",
                    json={
                        "result": {"action": "accept", "content": {"Deploy now?": "Deploy"}},
                        "resolved_by": "departed@example.test",
                    },
                )
                assert response.status_code == 200 and response.json() == {"outcome": "accepted"}
            await poll_until_async(lambda: bool(wakes))
            assert resumed, wakes
            assert "created_by" not in wakes[0] and "origin" not in wakes[0]["data"]
            assert "the user answered" in resumed[0][0]["text"]
        finally:
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)
            await journal_tools.cancel_session_questions(sid)


async def test_strict_answer_cannot_take_another_sessions_waiter():
    """A wrong-session receipt stays stale and leaves the owning session's real waiter pending."""
    sid, eid = "strict-owned-waiter", "elicit_strict_owned"
    waiter = asyncio.create_task(
        pending_approvals.wait_for_user_verdict(
            elicitation_id=eid, conversation_id=sid, publish_event=lambda *_: None
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
        base_url="http://server.test",
    ) as server:
        app = create_runner_app(server_client=server)
        try:
            await poll_until_async(lambda: pending_approvals.has_pending(sid))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner.test"
            ) as runner:
                wrong = await runner.post(
                    f"/v1/sessions/another-session/elicitations/{eid}/resolve",
                    json={"result": {"action": "decline"}},
                )
                assert wrong.status_code == 200 and wrong.json() == {"outcome": "stale"}
                assert not waiter.done() and pending_approvals.has_pending(sid)
                own = await runner.post(
                    f"/v1/sessions/{sid}/elicitations/{eid}/resolve",
                    json={"result": {"action": "accept"}},
                )
                assert own.status_code == 200 and own.json() == {"outcome": "accepted"}
                assert (await waiter).approved
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
