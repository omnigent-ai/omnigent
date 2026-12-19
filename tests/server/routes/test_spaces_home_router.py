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

from omnigent.factory.identity_store import ROUTER_SETTING
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server import spaces as server_spaces
from omnigent.server.auth import LEVEL_READ
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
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


async def test_a_router_with_grants_past_the_budget_is_refused_with_bounded_reads(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_spaces, "HOME_SESSION_GRANT_PAGES", 2)
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        permissions = SqlAlchemyPermissionStore(db_uri)
        for index in range(250):  # three pages of 100: one more than the budget
            permissions.grant(f"reader-{index}@example.com", ids["lead"], LEVEL_READ)
        with recorded_statements(db_uri) as statements:
            answer = await _lookup(client, ids)
    assert answer["home_session_id"] is None
    grant_reads = [
        s for s in _reads(statements) if re.search(r"\bFROM\s+session_permissions\b", s)
    ]
    # The viewer's read, then at most the budget's pages, and nothing past them.
    assert len(grant_reads) <= 1 + 2 + 1, len(grant_reads)


async def test_a_router_within_the_budget_is_routed(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        permissions = SqlAlchemyPermissionStore(db_uri)
        for index in range(50):
            permissions.grant(f"reader-{index}@example.com", ids["lead"], LEVEL_READ)
        assert (await _lookup(client, ids))["home_session_id"] == ids["lead"]


async def test_the_router_labels_are_read_only_through_the_key_projection(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with _journey(app) as client:
        ids = await home_project(client, app, db_uri)
        with recorded_statements(db_uri) as statements:
            answer = await _lookup(client, ids)
    assert answer["home_session_id"] == ids["lead"]
    label_reads = [s for s in _reads(statements) if "conversation_labels" in s]
    assert label_reads and all('"key" IN (' in s for s in label_reads), label_reads
