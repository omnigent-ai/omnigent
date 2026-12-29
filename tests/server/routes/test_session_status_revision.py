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
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import session_stream
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import common, helpers, orchestration
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.budgets import budget


@dataclass
class _StatusDriver:
    session_id: str
    store: SqlAlchemyConversationStore
    publish: Callable[[str], Awaitable[None]]
    published: Mock
    module: Any
    response_id: str | None = None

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
            if driver.response_id is not None:
                event["response_id"] = driver.response_id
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
                if driver.response_id is not None:
                    data["response_id"] = driver.response_id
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
            driver = _StatusDriver(
                session_id,
                store,
                publish,
                published,
                orchestration if request.param == "relay" else routes_events,
            )
            yield driver
        finally:
            orchestration._relinquish_session_live_state(session_id)
            assert session_id not in common._session_last_applied_intake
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
        await asyncio.wait_for(reached.wait(), timeout=budget(5))
        helpers._publish_status(driver.session_id, newer_status, turn_completed=True)
        release.set()
        await asyncio.wait_for(task, timeout=budget(5))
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
    first_intake = common._session_last_applied_intake[driver.session_id]
    await driver.publish("running")
    assert common._session_last_applied_intake[driver.session_id] > first_intake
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
        intake = common._next_status_intake()
        completed.reset_mock()
        notified.reset_mock()
        # Another status path repeats the current edge while this transition waits.
        helpers._publish_status(session_id, previous_status)
        helpers._publish_status(session_id, status, status_intake=intake, turn_completed=True)
        assert common._session_status_cache[session_id] == status
        assert [call.args[1]["status"] for call in published.call_args_list] == [
            previous_status,
            previous_status,
            status,
        ]
        if status == "idle":
            completed.assert_called_once_with(
                session_id, "succeeded", turn_completed=True, outcome_hint=None
            )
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
        await asyncio.wait_for(reached.wait(), timeout=budget(5))
        await orchestration._publish_runner_recovered_status_impl(
            driver.session_id, driver.store, require_disconnect_code=True
        )
        assert common._session_status_cache[driver.session_id] == "idle"
        release.set()
        await asyncio.wait_for(task, timeout=budget(5))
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
                assert release.wait(budget(5))
                original_record(*args, **kwargs)

            patch.setattr(orchestration.session_live_state, "record_recovery_turn", paused_record)
            # The relay awaits recovery bookkeeping only when an integration is configured.
            patch.setattr(
                orchestration.session_live_state, "records_recovery_turns", lambda _store: True
            )
        else:
            name = (
                "_enrich_terminal_status_with_subagent_output"
                if status == "idle"
                else "_persist_session_status_error_labels"
            )
            original = getattr(driver.module, name)

            async def paused(*args: Any, **kwargs: Any) -> Any:
                reached.set()
                assert await asyncio.to_thread(release.wait, budget(5))
                return await original(*args, **kwargs)

            patch.setattr(driver.module, name, paused)
        task = asyncio.create_task(driver.publish(status))
        try:
            assert await asyncio.to_thread(reached.wait, budget(5))
            yield
            release.set()
            await asyncio.wait_for(task, budget(5))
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal_status", "identified", "already_ended", "other_turn"),
    [
        ("idle", False, False, False),
        ("idle", False, True, False),
        ("idle", True, False, False),
        ("idle", True, True, False),
        ("idle", True, True, True),
        ("failed", False, False, False),
        ("failed", False, True, False),
    ],
)
async def test_superseded_terminal_edge_keeps_completion_once(
    status_driver: _StatusDriver,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    terminal_status: str,
    already_ended: bool,
    identified: bool,
    other_turn: bool,
) -> None:
    from omnigent.server import session_live_state
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests.server.routes.test_subagent_status import _flush_live_state

    driver = status_driver
    driver.response_id = "completed-turn" if identified else None
    scheduled = SqlAlchemyScheduledTaskStore(db_uri)
    task_id, run_id = uuid4().hex, uuid4().hex
    scheduled.create(
        scheduled_task_id=task_id,
        name="Test completion",
        prompt="test",
        rrule="FREQ=HOURLY",
        user_id=None,
        agent_id=uuid4().hex,
        timezone="UTC",
    )
    scheduled.create_run(
        run_id=run_id,
        scheduled_task_id=task_id,
        status="running",
        scheduled_at=1000,
        conversation_id=driver.session_id,
        fired_at=1001,
    )
    driver.store.set_labels(driver.session_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run_id})
    updated = Mock(wraps=scheduled.update_run)
    notified, titled = Mock(), Mock()
    monkeypatch.setattr(scheduled, "update_run", updated)
    monkeypatch.setattr(helpers.session_pull_requests, "notify_turn_end", notified)
    monkeypatch.setattr(helpers.background_session_titles, "notify_turn_end", titled)
    session_live_state.configure(driver.store, scheduled)
    try:
        helpers._publish_status(driver.session_id, "waiting", response_id=driver.response_id)
        driver.published.reset_mock()
        async with _status_waiting(driver, terminal_status, monkeypatch):
            if already_ended:
                helpers._publish_status(
                    driver.session_id,
                    terminal_status,
                    response_id="another-completed-turn" if other_turn else driver.response_id,
                    turn_completed=True,
                )
                await _flush_live_state()
            helpers._publish_status(driver.session_id, "running", response_id="next-turn")
        await _flush_live_state()
        run = scheduled.get_run(run_id)
        assert run is not None
        assert run.status == ("succeeded" if terminal_status == "idle" else "failed")
        assert updated.call_count == 1
        assert notified.call_count == (
            (2 if other_turn else 1) if terminal_status == "idle" else 0
        )
        assert titled.call_count == ((2 if other_turn else 1) if terminal_status == "idle" else 0)
        assert common._session_status_cache[driver.session_id] == "running"
        assert driver.statuses() == ([terminal_status] if already_ended else []) + ["running"]
    finally:
        await _flush_live_state()
        session_live_state.configure(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("newer_status", ["idle", "running"])
async def test_recovered_idle_preserves_newer_status(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, newer_status: str
) -> None:
    from omnigent.server.schemas import ErrorDetail

    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    error = ErrorDetail(code="runner_disconnected", message="The runner disconnected.")
    helpers._publish_status(session_id, "failed", error)
    await helpers._persist_session_status_error_labels(session_id, error, store)
    reached, release = threading.Event(), threading.Event()
    original = store.get_conversation

    def paused_read(*args: Any, **kwargs: Any) -> Any:
        conversation = original(*args, **kwargs)
        reached.set()
        assert release.wait(budget(5))
        return conversation

    monkeypatch.setattr(store, "get_conversation", paused_read)
    published = Mock()
    monkeypatch.setattr(session_stream, "publish", published)
    task = asyncio.create_task(
        orchestration._publish_runner_recovered_status_impl(
            session_id, store, require_disconnect_code=True
        )
    )
    try:
        assert await asyncio.to_thread(reached.wait, budget(5))
        helpers._publish_status(session_id, newer_status, turn_completed=True)
        applied_intake = common._session_last_applied_intake[session_id]
        release.set()
        await asyncio.wait_for(task, budget(5))
        assert common._session_last_applied_intake[session_id] == applied_intake
        assert common._session_status_cache[session_id] == newer_status
        assert [call.args[1]["status"] for call in published.call_args_list] == [newer_status]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        orchestration._relinquish_session_live_state(session_id)
        session_stream.close(session_id)


@pytest.mark.parametrize("retained_offset", [0, 1], ids=["latest", "earlier-retained"])
def test_turn_end_history_is_bounded_and_retained_turns_stay_deduplicated(
    monkeypatch: pytest.MonkeyPatch,
    retained_offset: int,
) -> None:
    session_id = "bounded_turn_end_history"
    notified, titled = Mock(), Mock()
    monkeypatch.setattr(helpers.session_pull_requests, "notify_turn_end", notified)
    monkeypatch.setattr(helpers.background_session_titles, "notify_turn_end", titled)
    limit = common._SESSION_TURN_END_HISTORY_LIMIT
    turn_count = 5 * limit + 1
    try:
        for turn in range(turn_count):
            helpers._notify_status_turn_end(session_id, response_id=f"completed-turn-{turn}")
        _, remembered = common._session_turn_end_notifications[session_id]
        assert len(remembered) == limit
        assert "completed-turn-0" not in remembered
        retained_id = f"completed-turn-{turn_count - 1 - retained_offset}"
        assert retained_id in remembered
        helpers._notify_status_turn_end(session_id, response_id=retained_id)
        assert notified.call_count == turn_count
        assert titled.call_count == turn_count
        assert len(common._session_turn_end_notifications[session_id][1]) == limit
    finally:
        orchestration._relinquish_session_live_state(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status_driver", ["external"], indirect=True)
async def test_newer_relay_status_survives_older_external_publication(
    status_driver: _StatusDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = status_driver
    idle_reached, running_reached = asyncio.Event(), asyncio.Event()
    release_idle, release_running = asyncio.Event(), asyncio.Event()
    original_enrich = routes_events._enrich_terminal_status_with_subagent_output
    original_persist = orchestration._persist_session_status_error_labels

    async def paused_enrich(*args: Any, **kwargs: Any) -> Any:
        idle_reached.set()
        await release_idle.wait()
        return await original_enrich(*args, **kwargs)

    async def paused_persist(*args: Any, **kwargs: Any) -> None:
        running_reached.set()
        await release_running.wait()
        await original_persist(*args, **kwargs)

    monkeypatch.setattr(
        routes_events, "_enrich_terminal_status_with_subagent_output", paused_enrich
    )
    monkeypatch.setattr(orchestration, "_persist_session_status_error_labels", paused_persist)
    helpers._publish_status(driver.session_id, "running")
    driver.published.reset_mock()
    tasks = [asyncio.create_task(driver.publish("idle"))]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=b'data: {"type":"session.status","status":"running"}\n\ndata: [DONE]\n\n',
            )
        ),
        base_url="http://runner",
    ) as runner:
        try:
            await asyncio.wait_for(idle_reached.wait(), budget(5))
            tasks.append(
                asyncio.create_task(
                    orchestration._relay_runner_stream_once(
                        driver.session_id, runner, driver.store
                    )
                )
            )
            await asyncio.wait_for(running_reached.wait(), budget(5))
            release_idle.set()
            await asyncio.wait_for(tasks[0], budget(5))
            assert driver.statuses() == ["idle"]
            assert common._session_status_cache[driver.session_id] == "idle"
            release_running.set()
            await asyncio.wait_for(tasks[1], budget(5))
            assert driver.statuses() == ["idle", "running"]
            assert common._session_status_cache[driver.session_id] == "running"
        finally:
            release_idle.set()
            release_running.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def test_relinquished_status_intakes_are_never_reused() -> None:
    session_id = "relinquished_status_intake"
    helpers._publish_status(session_id, "running")
    pending_intake = common._next_status_intake()
    orchestration._relinquish_session_live_state(session_id)
    try:
        helpers._publish_status(session_id, "idle", turn_completed=True)
        assert common._session_last_applied_intake[session_id] > pending_intake
        helpers._publish_status(session_id, "running", status_intake=pending_intake)
        assert common._session_status_cache[session_id] == "idle"
    finally:
        orchestration._relinquish_session_live_state(session_id)
        session_stream.close(session_id)


def test_notice_fallback_orders_the_ended_turns_by_intake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "turn_notice_intake_order"
    notified, titled = Mock(), Mock()
    monkeypatch.setattr(helpers.session_pull_requests, "notify_turn_end", notified)
    monkeypatch.setattr(helpers.background_session_titles, "notify_turn_end", titled)
    older, newer = common._next_status_intake(), common._next_status_intake()
    helpers._publish_status(session_id, "running")
    try:
        helpers._notify_status_turn_end(session_id, status_intake=older)
        helpers._notify_status_turn_end(session_id, status_intake=newer)
        helpers._notify_status_turn_end(session_id, status_intake=older)
        assert notified.call_count == 2
        assert titled.call_count == 2
    finally:
        orchestration._relinquish_session_live_state(session_id)
        session_stream.close(session_id)
