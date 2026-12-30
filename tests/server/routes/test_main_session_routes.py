"""Tests for each user's Main session (``/v1/main-session``)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes.main_session import create_main_session_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import ConversationPlacement
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore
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
        # Reading it checks where the session sits, never its session state.
        server.conversations.set_session_state(first, {"notes": ["x" * 1000] * 50})
        with recorded_statements(db_uri) as statements:
            assert (await _state(client, ALICE))["session_id"] == first
        assert not [s for s in statements if "session_state" in s], statements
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
        # Unarchiving the former Main after another was chosen doesn't take the slot back.
        server.conversations.update_conversation(first, archived=False)
        assert (await _state(client, ALICE))["session_id"] == second
        # Deleting it frees the slot too.
        deleted = await client.delete(f"/v1/sessions/{second}", headers=_as(ALICE))
        assert deleted.status_code in (200, 204), deleted.text
        assert (await _state(client, ALICE))["session_id"] is None
        third = server.session(ALICE)
        again = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": third})
        assert again.status_code == 200, again.text
        second = third
        # Bob's Main session is his own.
        assert (await _state(client, BOB))["session_id"] is None
        # A Main session whose owner grant is gone is no longer reported.
        server.permissions.grant(ALICE, second, LEVEL_READ)
        assert (await _state(client, ALICE))["session_id"] is None


async def test_two_replacements_of_an_archived_main_session_leave_one(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _client(db_uri, tmp_path) as (client, server):
        archived, tab_one, tab_two = (server.session(ALICE) for _ in range(3))
        chosen = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": archived})
        assert chosen.status_code == 200, chosen.text
        server.conversations.update_conversation(archived, archived=True)

        # Both requests read the archived Main before either replaces it.
        both_read = threading.Barrier(2, timeout=30)
        read = UserSettingsStore.read_main_session

        def read_together(self: UserSettingsStore, *, user_id: str | None) -> str | None:
            current = read(self, user_id=user_id)
            both_read.wait()
            return current

        monkeypatch.setattr(UserSettingsStore, "read_main_session", read_together)
        responses = await asyncio.gather(
            *(
                client.put(ROUTE, headers=_as(ALICE), json={"session_id": session_id})
                for session_id in (tab_one, tab_two)
            )
        )
        both_read.abort()
        monkeypatch.undo()

        statuses = sorted(response.status_code for response in responses)
        assert statuses == [200, 409], [response.text for response in responses]
        (won,) = (response for response in responses if response.status_code == 200)
        assert (await _state(client, ALICE))["session_id"] == won.json()["session_id"]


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
        side_chat = server.conversations.create_conversation(
            side_chat_parent_id=server.session(ALICE)
        ).id
        server.permissions.grant(ALICE, side_chat, LEVEL_OWNER)

        # A malformed id is refused too, not answered 404 as if Main weren't offered.
        malformed = "not-a-session-id"
        for session_id in (bobs, shared, child, archived, side_chat, uuid4().hex, malformed):
            response = await client.put(ROUTE, headers=_as(ALICE), json={"session_id": session_id})
            assert response.status_code == 400, (session_id, response.text)
        assert (await _state(client, ALICE))["session_id"] is None


async def test_a_session_whose_store_uses_other_ids_can_be_chosen(db_uri: str) -> None:
    class NumberedStore(SqlAlchemyConversationStore):
        """A custom store that numbers its sessions instead of giving them UUIDs."""

        def get_conversation_placement(self, conversation_id: str) -> ConversationPlacement | None:
            if conversation_id not in ("41", "42"):
                return None
            return ConversationPlacement(
                id=conversation_id,
                root_conversation_id=conversation_id,
                parent_conversation_id=None,
                archived=False,
            )

    app = FastAPI()
    app.include_router(
        create_main_session_router(
            UserSettingsStore(db_uri), NumberedStore(db_uri), offered=lambda: True
        ),
        prefix="/v1",
    )
    app.add_exception_handler(
        OmnigentError, lambda _request, error: JSONResponse({}, status_code=error.http_status)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for session_id, status in (("43", 400), ("41", 200), ("41", 200), ("42", 409)):
            response = await client.put(ROUTE, json={"session_id": session_id})
            assert response.status_code == status, (session_id, response.text)
        assert (await client.get(ROUTE)).json() == {"session_id": "41"}


def test_a_sessions_placement_is_read_from_its_row(db_uri: str) -> None:
    server = _Server(db_uri)
    root = server.session(ALICE)
    child = server.session(ALICE, parent=root)
    server.conversations.update_conversation(child, archived=True)

    root_placement = server.conversations.get_conversation_placement(root)
    child_placement = server.conversations.get_conversation_placement(child)

    assert root_placement is not None and child_placement is not None
    assert (root_placement.root_conversation_id, root_placement.parent_conversation_id) == (
        root,
        None,
    )
    assert not root_placement.archived
    assert (child_placement.root_conversation_id, child_placement.parent_conversation_id) == (
        root,
        root,
    )
    assert child_placement.archived
    assert server.conversations.get_conversation_placement(uuid4().hex) is None
