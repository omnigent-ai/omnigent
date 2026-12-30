"""HTTP contract tests for session stream cursors and bounded replay."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from omnigent.runtime import inflight_text, session_stream
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.routes.test_projects_crud import (
    ALICE,
    _as_user,
)
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _reset_stream_state():
    session_stream._subscribers.clear()
    session_stream._replay_buffers.clear()
    session_stream._next_buffer_generation = 0
    inflight_text.reset_for_tests()
    yield
    session_stream._subscribers.clear()
    session_stream._replay_buffers.clear()
    session_stream._next_buffer_generation = 0
    inflight_text.reset_for_tests()


async def _session_id(db_uri: str) -> str:
    session = SqlAlchemyConversationStore(db_uri).create_conversation()
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, session.id, LEVEL_OWNER)
    return session.id


async def _get_stream(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> httpx.Response:
    task = asyncio.create_task(
        client.get(
            f"/v1/sessions/{session_id}/stream",
            headers=headers or _as_user(ALICE),
            params=params,
        )
    )
    try:
        for _ in range(200):
            if session_stream.has_subscribers(session_id):
                break
            if task.done():
                return await task
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("session stream did not register its subscriber")
        session_stream.close(session_id)
        return await asyncio.wait_for(task, timeout=5)
    finally:
        session_stream.close(session_id)
        if not task.done():
            await asyncio.wait_for(task, timeout=5)


async def test_last_event_id_replays_missed_events_with_ids(
    multi_user_app,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    session_id = await _session_id(db_uri)
    session_stream.publish(session_id, {"type": "session.heartbeat"})
    session_stream.publish(session_id, {"type": "session.heartbeat"})
    epoch = session_stream.stream_epoch()
    generation = session_stream._replay_buffers[session_id].generation

    response = await _get_stream(
        multi_user_client,
        session_id,
        headers={**_as_user(ALICE), "Last-Event-ID": f"{epoch}:{generation}:0"},
    )

    assert response.status_code == 200
    assert response.headers["X-Omnigent-Stream-Epoch"] == epoch
    assert epoch == inflight_text.stream_epoch()
    assert response.headers["X-Omnigent-Stream-Resume"] == "hit"
    assert f"id: {epoch}:{generation}:1\nevent: session.heartbeat" in response.text
    assert f"id: {epoch}:{generation}:2\nevent: session.heartbeat" in response.text


@pytest.mark.parametrize("cursor_kind", ["mismatched_epoch", "malformed", "future", "stale"])
async def test_invalid_or_stale_cursor_falls_back_to_snapshot(
    multi_user_app,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    cursor_kind: str,
) -> None:
    if cursor_kind == "stale":
        monkeypatch.setattr(session_stream, "_REPLAY_BUFFER_MAX_EVENTS", 1)
    session_id = await _session_id(db_uri)
    session_stream.publish(session_id, {"type": "session.heartbeat"})
    if cursor_kind == "stale":
        session_stream.publish(
            session_id,
            {"type": "response.output_text.delta", "delta": "fallback snapshot"},
        )
    epoch = session_stream.stream_epoch()
    generation = session_stream._replay_buffers[session_id].generation
    cursor = {
        "mismatched_epoch": "other-epoch:1:0",
        "malformed": "invalid",
        "future": f"{epoch}:{generation}:99",
        "stale": f"{epoch}:{generation}:0",
    }[cursor_kind]

    response = await _get_stream(
        multi_user_client,
        session_id,
        headers={**_as_user(ALICE), "Last-Event-ID": cursor},
    )

    assert response.status_code == 200
    assert response.headers["X-Omnigent-Stream-Resume"] == "miss"
    assert "event: session.changed_files.invalidated" in response.text
    if cursor_kind == "stale":
        assert '"delta": "fallback snapshot"' in response.text


async def test_query_cursor_fallback_and_no_cursor_status(
    multi_user_app, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _session_id(db_uri)
    session_stream.publish(session_id, {"type": "session.heartbeat"})
    epoch = session_stream.stream_epoch()
    generation = session_stream._replay_buffers[session_id].generation

    resumed = await _get_stream(
        multi_user_client,
        session_id,
        params={"last_event_id": f"{epoch}:{generation}:0"},
    )
    fresh_session_id = await _session_id(db_uri)
    fresh = await _get_stream(multi_user_client, fresh_session_id)

    assert resumed.headers["X-Omnigent-Stream-Resume"] == "hit"
    assert fresh.headers["X-Omnigent-Stream-Resume"] == "none"
