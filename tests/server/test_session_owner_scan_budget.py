"""A usage report fails whole when its session's owner can't be settled.

The owner lookup skips deleted and public grantees, but reads a fixed budget of
grants and fails past it rather than answer from a lower level. A usage report
reads the owner to attribute the turn's cost to the owner's daily spend, before
it writes anything, so a spent budget leaves both the usage and the cost unwritten.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import SqlSessionPermission, SqlUser, current_workspace_id
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store import sqlalchemy_store
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


@pytest.mark.asyncio
async def test_usage_report_fails_whole_when_the_owner_scan_is_spent(
    app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A budget of two grants: the two deleted owners use it up before the live one.
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_PAGE_SIZE", 2)
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_SCAN_BUDGET", 2)
    store = SqlAlchemyConversationStore(db_uri)
    conv_id = store.create_conversation().id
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
    today = datetime.fromtimestamp(now_epoch(), tz=UTC).date().isoformat()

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

    # One more grant of budget reaches the live owner, who is charged the report.
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_OWNER_SCAN_BUDGET", 3)
    response = await report(0.5)
    assert response.status_code == 202, response.text
    assert store.get_daily_cost(owner, today) == pytest.approx(0.5)
