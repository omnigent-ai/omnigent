"""Status edges must not overtake newer publications while writing labels."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import session_stream
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import common, helpers, orchestration
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@dataclass
class _StatusDriver:
    session_id: str
    store: SqlAlchemyConversationStore
    publish: Callable[[str], Awaitable[None]]
    published: Mock
    module: Any

    def statuses(self) -> list[str]:
        return [
            call.args[1]["status"]
            for call in self.published.call_args_list
            if call.args[1].get("type") == "session.status"
        ]


@pytest.fixture(params=["relay", "external"])
async def status_driver(
    request: pytest.FixtureRequest, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_StatusDriver]:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    published = Mock()
    monkeypatch.setattr(session_stream, "publish", published)
    app = FastAPI()
    app.include_router(
        sessions.create_sessions_router(store, SqlAlchemyAgentStore(db_uri)), prefix="/v1"
    )
    monkeypatch.setattr(routes_events, "_forward_session_change_to_runner", AsyncMock())
    monkeypatch.setattr(routes_events, "_tel_emit", Mock())

    class StatusStream(httpx.AsyncByteStream):
        def __init__(self, status: str) -> None:
            self.status = status

        async def __aiter__(self) -> AsyncIterator[bytes]:
            event = {"type": "session.status", "status": self.status}
            if self.status == "idle":
                event["turn_completed"] = True
            if self.status == "failed":
                event["error"] = {"code": "runner_error", "message": "The turn failed."}
            yield f"data: {json.dumps(event)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def publish(status: str) -> None:
            if request.param == "relay":
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda _: httpx.Response(200, stream=StatusStream(status))
                    ),
                    base_url="http://runner",
                ) as runner:
                    await orchestration._relay_runner_stream_once(session_id, runner, store)
            else:
                data = {"status": status}
                if status == "idle":
                    data["turn_completed"] = True
                if status == "failed":
                    data["output"] = "The turn failed."
                response = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "external_session_status", "data": data},
                )
                assert response.status_code == 202, response.text

        try:
            yield _StatusDriver(
                session_id,
                store,
                publish,
                published,
                orchestration if request.param == "relay" else routes_events,
            )
        finally:
            orchestration._relinquish_session_live_state(session_id)
            assert session_id not in common._session_status_revisions
            session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("older_status", ["running", "failed"])
@pytest.mark.parametrize("newer_status", ["idle", "running"])
async def test_status_waiting_for_labels_cannot_replace_newer_status(
    status_driver: _StatusDriver,
    monkeypatch: pytest.MonkeyPatch,
    older_status: str,
    newer_status: str,
) -> None:
    driver = status_driver
    reached = asyncio.Event()
    release = asyncio.Event()
    original_persist = driver.module._persist_session_status_error_labels

    async def paused_persist(*args: Any, **kwargs: Any) -> None:
        reached.set()
        await release.wait()
        await original_persist(*args, **kwargs)

    monkeypatch.setattr(driver.module, "_persist_session_status_error_labels", paused_persist)
    task = asyncio.create_task(driver.publish(older_status))
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        helpers._publish_status(driver.session_id, newer_status, turn_completed=True)
        release.set()
        await asyncio.wait_for(task, timeout=5)
        assert common._session_status_cache[driver.session_id] == newer_status
        assert driver.statuses() == [newer_status]
        # Failure diagnostics survive even when a newer edge supersedes the badge.
        conversation = driver.store.get_conversation(driver.session_id)
        assert conversation is not None
        labels = conversation.labels
        assert bool(helpers._last_task_error_from_labels(labels)) == (older_status == "failed")
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_new_running_edge_after_idle_is_published(status_driver: _StatusDriver) -> None:
    driver = status_driver
    helpers._publish_status(driver.session_id, "idle", turn_completed=True)
    assert common._session_status_revisions[driver.session_id] == 1
    await driver.publish("running")
    assert common._session_status_revisions[driver.session_id] == 2
    assert common._session_status_cache[driver.session_id] == "running"
    assert driver.statuses() == ["idle", "running"]


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_status,status", [("idle", "running"), ("running", "idle")])
async def test_duplicate_status_does_not_supersede_pending_transition(
    monkeypatch: pytest.MonkeyPatch, previous_status: str, status: str
) -> None:
    session_id = "duplicate_status_transition"
    published = Mock()
    completed = Mock()
    notified = Mock()
    monkeypatch.setattr(session_stream, "publish", published)
    monkeypatch.setattr(helpers.session_live_state, "persist_scheduled_run_completion", completed)
    monkeypatch.setattr(helpers.session_pull_requests, "notify_turn_end", notified)
    try:
        helpers._publish_status(session_id, previous_status)
        revision = common._session_status_revisions[session_id]
        completed.reset_mock()
        notified.reset_mock()
        # Another status path repeats the current edge while this transition waits.
        helpers._publish_status(session_id, previous_status)
        helpers._publish_status(
            session_id, status, expected_revision=revision, turn_completed=True
        )
        assert common._session_status_cache[session_id] == status
        assert [call.args[1]["status"] for call in published.call_args_list] == [
            previous_status,
            previous_status,
            status,
        ]
        if status == "idle":
            completed.assert_called_once_with(session_id, "succeeded", turn_completed=True)
            notified.assert_called_once_with(session_id)
    finally:
        orchestration._relinquish_session_live_state(session_id)
        session_stream.close(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_driver", ["relay"], indirect=True)
async def test_recovered_idle_supersedes_running_waiting_for_labels(
    status_driver: _StatusDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.schemas import ErrorDetail

    driver = status_driver
    error = ErrorDetail(code="runner_disconnected", message="The runner disconnected.")
    helpers._publish_status(driver.session_id, "failed", error)
    await helpers._persist_session_status_error_labels(driver.session_id, error, driver.store)
    driver.published.reset_mock()
    reached = asyncio.Event()
    release = asyncio.Event()
    original_persist = orchestration._persist_session_status_error_labels

    async def paused_persist(*args: Any, **kwargs: Any) -> None:
        if not reached.is_set():
            reached.set()
            await release.wait()
        await original_persist(*args, **kwargs)

    monkeypatch.setattr(orchestration, "_persist_session_status_error_labels", paused_persist)
    task = asyncio.create_task(driver.publish("running"))
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        await orchestration._publish_runner_recovered_status_impl(
            driver.session_id, driver.store, require_disconnect_code=True
        )
        assert common._session_status_cache[driver.session_id] == "idle"
        release.set()
        await asyncio.wait_for(task, timeout=5)
        assert common._session_status_cache[driver.session_id] == "idle"
        assert driver.statuses() == ["idle"]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@asynccontextmanager
async def _status_waiting(
    driver: _StatusDriver, status: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    reached = threading.Event()
    release = threading.Event()
    with monkeypatch.context() as patch:
        if status == "idle" and driver.module is orchestration:
            original_record = orchestration.session_live_state.record_recovery_turn

            def paused_record(*args: Any, **kwargs: Any) -> None:
                reached.set()
                assert release.wait(5)
                original_record(*args, **kwargs)

            patch.setattr(orchestration.session_live_state, "record_recovery_turn", paused_record)
        else:
            name = (
                "_enrich_terminal_status_with_subagent_output"
                if status == "idle"
                else "_persist_session_status_error_labels"
            )
            original = getattr(driver.module, name)

            async def paused(*args: Any, **kwargs: Any) -> Any:
                reached.set()
                assert await asyncio.to_thread(release.wait, 5)
                return await original(*args, **kwargs)

            patch.setattr(driver.module, name, paused)
        task = asyncio.create_task(driver.publish(status))
        try:
            assert await asyncio.to_thread(reached.wait, 5)
            yield
            release.set()
            await asyncio.wait_for(task, 5)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_status", ["running", "idle"])
async def test_duplicate_status_does_not_discard_pending_change(
    status_driver: _StatusDriver, monkeypatch: pytest.MonkeyPatch, pending_status: str
) -> None:
    driver = status_driver
    initial_status = "idle" if pending_status == "running" else "running"
    helpers._publish_status(driver.session_id, initial_status)
    driver.published.reset_mock()
    async with _status_waiting(driver, pending_status, monkeypatch):
        helpers._publish_status(driver.session_id, initial_status)
    assert common._session_status_cache[driver.session_id] == pending_status
    assert driver.statuses() == [initial_status, pending_status]
