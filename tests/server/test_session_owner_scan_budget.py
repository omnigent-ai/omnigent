"""What a usage write does when its session's owner can't be settled.

With comment sharing on, the owner lookup skips deleted and public grantees, but
reads a fixed budget of grants and fails past it rather than answer from a lower
level. With it off, the lookup is one statement with no budget. A usage report
reads the owner to attribute the turn's cost to the owner's daily spend, before
it writes anything, so a spent budget leaves both the usage and the cost unwritten.
The runner relay writes a turn's usage first and charges the daily cost after, so
there a spent budget skips only the charge, and the relay keeps streaming the turn.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import SqlSessionPermission, SqlUser, current_workspace_id
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store import sqlalchemy_store
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import start_session_stream_collector
from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

_TURN_USAGE = {
    "input_tokens": 300,
    "output_tokens": 40,
    "total_tokens": 340,
    "model": "claude-sonnet-5",
    "cost_usd": 0.25,
}


def _grant_owner_behind_two_deleted_owners(db_uri: str, conv_id: str) -> str:
    """Grant the session to two deleted owners and, sorting after them, a live one.

    :returns: The live owner's user id.
    """
    prefix = uuid.uuid4().hex[:8]
    deleted = [f"{prefix}a{i}@example.test" for i in (1, 2)]
    owner = f"{prefix}b1@example.test"
    SqlAlchemyPermissionStore(db_uri).ensure_user(owner)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.insert(SqlUser),
            [
                {"workspace_id": current_workspace_id(), "id": user_id, "deleted_at": 1}
                for user_id in deleted
            ],
        )
        connection.execute(
            sa.insert(SqlSessionPermission),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "conversation_id": conv_id,
                    "user_id": user_id,
                    "level": LEVEL_OWNER,
                }
                for user_id in [*deleted, owner]
            ],
        )
    return owner


def _today() -> str:
    return datetime.fromtimestamp(now_epoch(), tz=UTC).date().isoformat()


@pytest.mark.asyncio
async def test_usage_report_fails_whole_when_the_owner_scan_is_spent(
    app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A budget of two grants: the two deleted owners use it up before the live one.
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_PAGE_SIZE", 2)
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_SCAN_BUDGET", 2)
    monkeypatch.setattr(app.state, "comment_sharing", lambda: True)
    store = SqlAlchemyConversationStore(db_uri)
    conv_id = store.create_conversation().id
    owner = _grant_owner_behind_two_deleted_owners(db_uri, conv_id)
    today = _today()

    async def report(cost: float) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            return await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "external_session_usage", "data": {"cumulative_cost_usd": cost}},
            )

    response = await report(0.5)
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "internal_error"
    conversation = store.get_conversation(conv_id)
    assert conversation is not None
    assert conversation.session_usage == {}
    assert store.get_daily_cost(owner, today) == 0.0

    # With comment sharing off, the app's owner read has no budget: the live owner is charged.
    monkeypatch.setattr(app.state, "comment_sharing", lambda: False)
    response = await report(0.5)
    assert response.status_code == 202, response.text
    assert store.get_daily_cost(owner, today) == pytest.approx(0.5)

    # On again, one more grant of budget reaches the live owner, who is charged the next report.
    monkeypatch.setattr(app.state, "comment_sharing", lambda: True)
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_SCAN_BUDGET", 3)
    response = await report(1.0)
    assert response.status_code == 202, response.text
    assert store.get_daily_cost(owner, today) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_relay_keeps_streaming_the_turn_when_the_owner_scan_is_spent(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.runtime import session_stream

    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_PAGE_SIZE", 2)
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_SCAN_BUDGET", 2)
    turn_ends: list[tuple[str, str]] = []

    async def record_turn_end(session_id: str, status: str, *args: Any, **kwargs: Any) -> None:
        turn_ends.append((session_id, status))

    monkeypatch.setattr(orchestration, "notify_stored_turn_end", record_turn_end)
    store = SqlAlchemyConversationStore(db_uri)
    store.comment_sharing_enabled = lambda: True
    session_id = store.create_conversation().id
    owner = _grant_owner_behind_two_deleted_owners(db_uri, session_id)
    today = _today()

    async def relay_one_turn(turn_id: str) -> None:
        """Relay one priced turn, then wait for the idle status it ends with."""
        release = asyncio.Event()
        release.set()
        events = [
            {"type": "response.in_progress", "response": {"id": turn_id, "model": "test"}},
            {
                "type": "response.completed",
                "response": {"id": turn_id, "status": "completed", "usage": _TURN_USAGE},
            },
            {"type": "session.status", "status": "idle"},
        ]
        collector = await start_session_stream_collector(session_id)
        try:
            await orchestration._relay_runner_stream_once(
                session_id, cast(httpx.AsyncClient, _ScriptedRunnerClient(release, events)), store
            )
            event = await collector.next_event()
            while (event.get("type"), event.get("status")) != ("session.status", "idle"):
                event = await collector.next_event()
        finally:
            await collector.stop()

    try:
        with caplog.at_level(logging.WARNING, logger=orchestration._logger.name):
            await relay_one_turn("turn1")
        assert turn_ends == [(session_id, "completed")]
        conversation = store.get_conversation(session_id)
        assert conversation is not None
        assert conversation.session_usage["total_cost_usd"] == pytest.approx(0.25)
        assert store.get_daily_cost(owner, today) == 0.0
        skipped = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING
            and "skipped the daily cost" in record.getMessage()
        ]
        assert len(skipped) == 1
        assert session_id in skipped[0].getMessage()

        # One more grant of budget reaches the live owner, who is charged the next turn.
        monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_SCAN_BUDGET", 3)
        caplog.clear()
        await relay_one_turn("turn2")
    finally:
        session_stream.close(session_id)
    assert turn_ends == [(session_id, "completed"), (session_id, "completed")]
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    assert conversation.session_usage["total_cost_usd"] == pytest.approx(0.5)
    assert store.get_daily_cost(owner, today) == pytest.approx(0.25)
    assert not [r for r in caplog.records if "skipped the daily cost" in r.getMessage()]


def test_relay_usage_still_raises_other_owner_lookup_errors(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id

    def fail(*args: Any, **kwargs: Any) -> None:
        raise ValueError("not the grant budget")

    monkeypatch.setattr(store, "get_session_owner_authority", fail)
    with pytest.raises(ValueError, match="not the grant budget"):
        orchestration._accumulate_session_usage({"usage": _TURN_USAGE}, session_id, store)
