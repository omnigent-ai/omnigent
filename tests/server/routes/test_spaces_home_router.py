"""A Home space's lookup through the real server: routing, fallback and bounded reads."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.factory.identity_store import ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server import session_orchestration
from omnigent.server import spaces as server_spaces
from omnigent.server.auth import LEVEL_READ
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.home_space import (
    ALICE,
    as_user,
    home_project,
    home_space_app,
    one_shot_fault,
)
from tests._helpers.statements import recorded_statements
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _journey(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=as_user(ALICE)
    ) as client:
        yield client


def _reads(statements: list[str]) -> list[str]:
    return [s for s in statements if not s.startswith("PRAGMA")]


async def _lookup(client: httpx.AsyncClient, ids: dict[str, str]) -> dict[str, Any]:
    response = await client.get(f"/v1/spaces/{ids['space']}/session?project_id={ids['project']}")
    assert response.status_code == 200, response.text
    return response.json()


async def _register(client: httpx.AsyncClient, ids: dict[str, str], session_id: str) -> None:
    response = await client.put(
        f"/v1/spaces/{ids['space']}/session", json={"session_id": session_id}
    )
    assert response.status_code == 200, response.text


async def test_a_configured_non_lead_router_is_the_one_routed_to(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        identities = app.state.factory.identities
        reviewer = identities.create_identity(ids["project"], actor_user_id=ALICE, name="Reviewer")
        session = (await create_test_session(client))["id"]
        conversations = SqlAlchemyConversationStore(db_uri)
        conversations.set_conversation_project(session, ids["project"])
        conversations.set_labels(session, {PROJECT_IDENTITY_LABEL_KEY: reviewer.id})
        assert identities.set_active_session(ids["project"], reviewer.id, session)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            ids["project"], actor_user_id=ALICE, changes={ROUTER_SETTING: reviewer.id}
        )
        answer = await _lookup(client, ids)
        assert answer["home_session_id"] == session
        assert answer["home_session_id"] != ids["lead"]


async def test_a_driver_fault_in_the_resolver_falls_back_to_the_registration(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        own = (await create_test_session(client))["id"]
        await _register(client, ids, own)
        # The resolver reads the Lead's identity row; that read fails in the driver.
        with one_shot_fault(db_uri, "project_identities") as fault:
            fault["armed"] = True
            answer = await _lookup(client, ids)
        assert answer["home_session_id"] is None
        assert answer["session_id"] == own


async def test_a_driver_fault_in_the_eligibility_check_falls_back_to_the_registration(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        own = (await create_test_session(client))["id"]
        await _register(client, ids, own)
        # The resolver reads no session grants, so the first one read is the eligibility check's.
        with one_shot_fault(db_uri, "session_permissions") as fault:
            fault["armed"] = True
            answer = await _lookup(client, ids)
        assert answer["home_session_id"] is None
        assert answer["session_id"] == own


async def test_a_router_with_grants_past_the_limit_is_refused_with_one_grant_page(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_spaces, "HOME_SESSION_GRANT_LIMIT", 3)
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        permissions = SqlAlchemyPermissionStore(db_uri)
        for index in range(3):  # With the owner, this exceeds the three-grant limit.
            permissions.grant(f"reader-{index}@example.com", ids["lead"], LEVEL_READ)
        with recorded_statements(db_uri) as statements:
            answer = await _lookup(client, ids)
    assert answer["home_session_id"] is None
    grant_pages = [
        s
        for s in _reads(statements)
        if re.search(r"\bFROM\s+session_permissions\b", s) and "ORDER BY" in s
    ]
    assert len(grant_pages) == 1, grant_pages


async def test_project_check_is_skipped_only_for_the_checked_session(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        source = (await create_test_session(client))["id"]
        side = (await create_test_session(client))["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_labels(side, {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source})
    checked: list[str] = []

    def shared(_user_id: str, session: Conversation) -> bool:
        checked.append(session.id)
        return True

    monkeypatch.setattr(session_orchestration, "project_shares_input", shared)
    with pytest.raises(OmnigentError, match="shared with edit access"):
        session_orchestration.require_owned_session(
            side,
            ALICE,
            conversations,
            SqlAlchemyPermissionStore(db_uri),
            private=True,
            owner_private=True,
            project_checked_session_id=side,
            grant_page_limit=3,
        )
    assert checked == [source]


async def test_a_router_at_the_grant_limit_is_routed(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_spaces, "HOME_SESSION_GRANT_LIMIT", 3)
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        permissions = SqlAlchemyPermissionStore(db_uri)
        for index in range(2):  # The owner and two readers fit exactly.
            permissions.grant(f"reader-{index}@example.com", ids["lead"], LEVEL_READ)
        assert (await _lookup(client, ids))["home_session_id"] == ids["lead"]
