"""Tests for each user's Main session (``/v1/main-session``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements

ALICE = "alice@example.com"
BOB = "bob@example.com"
ROUTE = "/v1/main-session"


def _as(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


@pytest.fixture(autouse=True)
def _multi_user_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite runs as a local single-user server by default; these routes check owners."""
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)


class _Server:
    def __init__(self, db_uri: str) -> None:
        self.conversations = SqlAlchemyConversationStore(db_uri)
        self.permissions = SqlAlchemyPermissionStore(db_uri)

    def session(self, owner: str, *, parent: str | None = None) -> str:
        conversation = self.conversations.create_conversation(parent_conversation_id=parent)
        self.permissions.grant(owner, conversation.id, LEVEL_OWNER)
        return conversation.id


@asynccontextmanager
async def _client(
    db_uri: str,
    tmp_path: Path,
    *,
    features: str = "main_session",
    **extra: Any,
) -> AsyncIterator[tuple[httpx.AsyncClient, _Server]]:
    server = _Server(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=server.conversations,
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        agent_cache=None,  # type: ignore[arg-type]
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=server.permissions,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        **extra,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, server


async def _state(client: httpx.AsyncClient, user: str) -> dict[str, Any]:
    response = await client.get(ROUTE, headers=_as(user))
    assert response.status_code == 200, response.text
    return response.json()


async def _info_flag(client: httpx.AsyncClient) -> bool:
    response = await client.get("/v1/info", headers=_as(ALICE))
    assert response.status_code == 200, response.text
    return response.json()["features"]["main_session"]


async def test_the_routes_are_hidden_where_the_release_flag_is_off(
    db_uri: str, tmp_path: Path
) -> None:
    async with _client(db_uri, tmp_path, features="") as (client, server):
        session_id = server.session(ALICE)
        with recorded_statements(db_uri) as statements:
            assert (await client.get(ROUTE, headers=_as(ALICE))).status_code == 404
            put = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": session_id})
            assert put.status_code == 404
        # Off, the routes read neither the stored Main session nor the session it names.
        assert not [
            statement
            for statement in statements
            if "preferences" in statement or "conversations" in statement
        ], statements
        assert await _info_flag(client) is False


async def test_a_deployment_gate_is_read_on_each_request(db_uri: str, tmp_path: Path) -> None:
    offered = False
    async with _client(db_uri, tmp_path, features="", main_session=lambda: offered) as (
        client,
        server,
    ):
        session_id = server.session(ALICE)
        assert (await client.get(ROUTE, headers=_as(ALICE))).status_code == 404
        offered = True
        assert await _state(client, ALICE) == {"session_id": None}
        assert await _info_flag(client) is True
        # Turned off again, it refuses at once, with nothing stored.
        offered = False
        put = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": session_id})
        assert put.status_code == 404
        assert await _info_flag(client) is False
        offered = True
        assert await _state(client, ALICE) == {"session_id": None}


async def test_each_user_has_one_main_session_until_they_archive_it(
    db_uri: str, tmp_path: Path
) -> None:
    async with _client(db_uri, tmp_path) as (client, server):
        assert await _state(client, ALICE) == {"session_id": None}
        first, second = server.session(ALICE), server.session(ALICE)

        chosen = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": first})
        assert chosen.status_code == 200, chosen.text
        assert chosen.json() == {"session_id": first}
        # Naming it again is a no-op; naming another is refused while it is open.
        again = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": first})
        assert again.status_code == 200
        refused = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": second})
        assert refused.status_code == 409
        assert (await _state(client, ALICE))["session_id"] == first

        # Archiving frees the slot, and unarchiving before another is chosen restores it.
        server.conversations.update_conversation(first, archived=True)
        assert (await _state(client, ALICE))["session_id"] is None
        server.conversations.update_conversation(first, archived=False)
        assert (await _state(client, ALICE))["session_id"] == first
        server.conversations.update_conversation(first, archived=True)
        replaced = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": second})
        assert replaced.status_code == 200
        assert (await _state(client, ALICE))["session_id"] == second
        # Bob's Main session is his own.
        assert (await _state(client, BOB))["session_id"] is None


async def test_only_the_callers_own_open_top_level_session_can_be_chosen(
    db_uri: str, tmp_path: Path
) -> None:
    async with _client(db_uri, tmp_path) as (client, server):
        bobs = server.session(BOB)
        shared = server.session(BOB)
        server.permissions.grant(ALICE, shared, LEVEL_READ)
        child = server.session(ALICE, parent=server.session(ALICE))
        archived = server.session(ALICE)
        server.conversations.update_conversation(archived, archived=True)

        for session_id in (bobs, shared, child, archived, uuid4().hex):
            response = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": session_id})
            assert response.status_code == 400, (session_id, response.text)
        assert (await _state(client, ALICE))["session_id"] is None


async def test_a_main_session_that_lost_its_owner_grant_is_not_reported(
    db_uri: str, tmp_path: Path
) -> None:
    async with _client(db_uri, tmp_path) as (client, server):
        session_id = server.session(ALICE)
        assert (
            await client.put(ROUTE, headers=_as(ALICE), json={"session_id": session_id})
        ).status_code == 200
        server.permissions.grant(ALICE, session_id, LEVEL_READ)
        assert (await _state(client, ALICE))["session_id"] is None
