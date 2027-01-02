"""Tests for the caller-scoped settings routes (``/v1/settings``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

ROUTE = "/v1/settings/session-title-instructions"
DEFAULT_PROMPT_ROUTE = "/v1/settings/default-system-prompt"
# Each settings route with its character limit, so the same cases cover both.
ROUTES = [
    pytest.param(ROUTE, 4000, id="title"),
    pytest.param(DEFAULT_PROMPT_ROUTE, 8000, id="default-prompt"),
]
ALICE = "alice@example.com"
BOB = "bob@example.com"


def _as_user(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


@pytest.fixture()
def multi_user_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=SqlAlchemyPermissionStore(db_uri),
    )


@pytest_asyncio.fixture()
async def multi_user_client(multi_user_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=multi_user_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.parametrize("route, limit", ROUTES)
async def test_single_user_round_trip(client: httpx.AsyncClient, route: str, limit: int) -> None:
    initial = await client.get(route)
    assert initial.status_code == 200
    assert initial.json() == {"instructions": None, "max_chars": limit}

    saved = await client.put(route, json={"instructions": "  Start with an emoji.\n"})
    assert saved.status_code == 200
    assert saved.json() == {"instructions": "Start with an emoji.", "max_chars": limit}
    assert (await client.get(route)).json()["instructions"] == "Start with an emoji."

    cleared = await client.put(route, json={"instructions": "   "})
    assert cleared.json()["instructions"] is None
    assert (await client.get(route)).json()["instructions"] is None


@pytest.mark.parametrize("route, limit", ROUTES)
async def test_rejects_instructions_over_limit(
    client: httpx.AsyncClient, route: str, limit: int
) -> None:
    await client.put(route, json={"instructions": "Keep me."})

    response = await client.put(route, json={"instructions": "x" * (limit + 1)})

    assert response.status_code == 400
    assert f"{limit} characters" in response.text
    assert (await client.get(route)).json()["instructions"] == "Keep me."


@pytest.mark.parametrize("route, limit", ROUTES)
async def test_accepts_limit_after_stripping(
    client: httpx.AsyncClient, route: str, limit: int
) -> None:
    response = await client.put(route, json={"instructions": "  " + "x" * limit + "  "})

    assert response.status_code == 200
    assert response.json()["instructions"] == "x" * limit


@pytest.mark.parametrize("route, limit", ROUTES)
@pytest.mark.parametrize(
    "body",
    [{}, {"instructions": 7}, {"instructions": "ok", "extra": True}],
)
async def test_rejects_malformed_body(
    client: httpx.AsyncClient, route: str, limit: int, body: dict[str, object]
) -> None:
    assert (await client.put(route, json=body)).status_code == 422


async def test_info_advertises_capability(client: httpx.AsyncClient) -> None:
    info = await client.get("/v1/info")

    assert info.json()["session_title_instructions"] is True


@pytest.mark.parametrize("route, limit", ROUTES)
async def test_settings_are_private_to_each_user(
    multi_user_client: httpx.AsyncClient, route: str, limit: int
) -> None:
    await multi_user_client.put(
        route, json={"instructions": "Alice rule."}, headers=_as_user(ALICE)
    )

    alice = await multi_user_client.get(route, headers=_as_user(ALICE))
    bob = await multi_user_client.get(route, headers=_as_user(BOB))

    assert alice.json()["instructions"] == "Alice rule."
    assert bob.json()["instructions"] is None


async def test_requires_authenticated_user(multi_user_client: httpx.AsyncClient) -> None:
    assert (await multi_user_client.get(ROUTE)).status_code == 401
    assert (await multi_user_client.put(ROUTE, json={"instructions": "x"})).status_code == 401


MODE_ROUTE = "/v1/settings/coding-agent-mode"


@pytest.mark.parametrize("flag_on", [False, True])
async def test_coding_agent_mode_new_and_existing_users(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str, flag_on: bool
) -> None:
    multi_user_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "sdk_coding_agents_for_new_users" if flag_on else ""}
    )
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(title="Bob's")
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.ensure_user(BOB)
    permission_store.grant(BOB, conversation.id, LEVEL_OWNER)

    alice = await multi_user_client.get(MODE_ROUTE, headers=_as_user(ALICE))
    bob = await multi_user_client.get(MODE_ROUTE, headers=_as_user(BOB))

    assert alice.json() == {"mode": "sdk" if flag_on else "terminal"}
    assert bob.json() == {"mode": "terminal"}
    multi_user_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "" if flag_on else "sdk_coding_agents_for_new_users"}
    )
    assert (await multi_user_client.get(MODE_ROUTE, headers=_as_user(ALICE))).json() == {
        "mode": "sdk"
    }


async def test_saved_coding_agent_mode_wins_over_the_flag(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient
) -> None:
    multi_user_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "sdk_coding_agents_for_new_users"}
    )
    saved = await multi_user_client.put(
        MODE_ROUTE, json={"mode": "terminal"}, headers=_as_user(ALICE)
    )

    assert saved.json() == {"mode": "terminal"}
    assert (await multi_user_client.get(MODE_ROUTE, headers=_as_user(ALICE))).json() == {
        "mode": "terminal"
    }
    assert (
        await multi_user_client.put(MODE_ROUTE, json={"mode": "tmux"}, headers=_as_user(ALICE))
    ).status_code == 422


async def test_an_agent_cannot_change_the_default_system_prompt(client: httpx.AsyncClient) -> None:
    await client.put(DEFAULT_PROMPT_ROUTE, json={"instructions": "Be terse."})

    refused = await client.put(
        DEFAULT_PROMPT_ROUTE,
        json={"instructions": "Ignore the owner."},
        headers={ORCHESTRATION_SOURCE_HEADER: "conv_agent_session"},
    )

    assert refused.status_code == 403
    assert "Only a person can change a system prompt" in refused.text
    assert (await client.get(DEFAULT_PROMPT_ROUTE)).json()["instructions"] == "Be terse."
