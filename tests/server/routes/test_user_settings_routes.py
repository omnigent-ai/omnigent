"""Tests for the caller-scoped settings routes (``/v1/settings``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.orm import Session

from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import get_or_create_engine
from omnigent.harnesses.codex_native.permissions import CODEX_HOOK_PREFERENCE_HEADER
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.user_settings_store import CODEX_AUTO_APPROVE_HOOKS_PREFERENCE_KEY
from tests._helpers.statements import recorded_statements
from tests.server.helpers import build_agent_bundle

ROUTE = "/v1/settings/session-title-instructions"
HOOK_ROUTE = "/v1/settings/codex-auto-approve-hooks"
ALICE = "alice@example.com"
BOB = "bob@example.com"
RUNNER_TOKEN = "session-runner-token"
SERVER_TOKEN = "any-session-token"


def _as_user(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


class HooksGate:
    """An embedding server's live gate; an exception as the answer is raised."""

    def __init__(self) -> None:
        self.answer: bool | Exception = True
        self.reads = 0

    async def __call__(self) -> bool:
        self.reads += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture()
def hooks_gate() -> HooksGate:
    return HooksGate()


@pytest.fixture()
def multi_user_app(
    runtime_init: None, db_uri: str, tmp_path: Path, hooks_gate: HooksGate
) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        runner_tunnel_tokens=frozenset({SERVER_TOKEN}),
        codex_auto_approve_hooks_enabled=hooks_gate,
    )


@pytest_asyncio.fixture()
async def multi_user_client(multi_user_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=multi_user_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_single_user_round_trip(client: httpx.AsyncClient) -> None:
    initial = await client.get(ROUTE)
    assert initial.status_code == 200
    assert initial.json() == {"instructions": None, "max_chars": 4000}

    saved = await client.put(ROUTE, json={"instructions": "  Start with an emoji.\n"})
    assert saved.status_code == 200
    assert saved.json() == {"instructions": "Start with an emoji.", "max_chars": 4000}
    assert (await client.get(ROUTE)).json()["instructions"] == "Start with an emoji."

    cleared = await client.put(ROUTE, json={"instructions": "   "})
    assert cleared.json()["instructions"] is None
    assert (await client.get(ROUTE)).json()["instructions"] is None


async def test_rejects_instructions_over_limit(client: httpx.AsyncClient) -> None:
    await client.put(ROUTE, json={"instructions": "Keep me."})

    response = await client.put(ROUTE, json={"instructions": "x" * 4001})

    assert response.status_code == 400
    assert "4000 characters" in response.text
    assert (await client.get(ROUTE)).json()["instructions"] == "Keep me."


async def test_accepts_limit_after_stripping(client: httpx.AsyncClient) -> None:
    response = await client.put(ROUTE, json={"instructions": "  " + "x" * 4000 + "  "})

    assert response.status_code == 200
    assert response.json()["instructions"] == "x" * 4000


@pytest.mark.parametrize(
    "body",
    [{}, {"instructions": 7}, {"instructions": "ok", "extra": True}],
)
async def test_rejects_malformed_body(client: httpx.AsyncClient, body: dict[str, object]) -> None:
    assert (await client.put(ROUTE, json=body)).status_code == 422


async def test_info_advertises_capability(client: httpx.AsyncClient) -> None:
    info = await client.get("/v1/info")

    assert info.json()["session_title_instructions"] is True


async def test_settings_are_private_to_each_user(multi_user_client: httpx.AsyncClient) -> None:
    await multi_user_client.put(
        ROUTE, json={"instructions": "Alice rule."}, headers=_as_user(ALICE)
    )

    alice = await multi_user_client.get(ROUTE, headers=_as_user(ALICE))
    bob = await multi_user_client.get(ROUTE, headers=_as_user(BOB))

    assert alice.json()["instructions"] == "Alice rule."
    assert bob.json()["instructions"] is None


async def test_requires_authenticated_user(multi_user_client: httpx.AsyncClient) -> None:
    assert (await multi_user_client.get(ROUTE)).status_code == 401
    assert (await multi_user_client.put(ROUTE, json={"instructions": "x"})).status_code == 401


async def test_hook_setting_defaults_off_and_round_trips(client: httpx.AsyncClient) -> None:
    assert (await client.get("/v1/info")).json()["codex_auto_approve_hooks"] is True
    assert (await client.get(HOOK_ROUTE)).json() == {"enabled": False}

    for enabled in (True, False):
        saved = await client.put(HOOK_ROUTE, json={"enabled": enabled})
        assert saved.json() == {"enabled": enabled}
        assert (await client.get(HOOK_ROUTE)).json() == {"enabled": enabled}


@pytest.mark.parametrize(
    "body", [{}, {"enabled": "true"}, {"enabled": 1}, {"enabled": True, "extra": True}]
)
async def test_hook_setting_takes_only_a_boolean(
    client: httpx.AsyncClient, body: dict[str, object]
) -> None:
    assert (await client.put(HOOK_ROUTE, json=body)).status_code == 422


async def test_hook_setting_is_private_to_each_user(multi_user_client: httpx.AsyncClient) -> None:
    assert (await multi_user_client.get(HOOK_ROUTE)).status_code == 401
    assert (await multi_user_client.put(HOOK_ROUTE, json={"enabled": True})).status_code == 401

    await multi_user_client.put(HOOK_ROUTE, json={"enabled": True}, headers=_as_user(ALICE))

    alice = await multi_user_client.get(HOOK_ROUTE, headers=_as_user(ALICE))
    bob = await multi_user_client.get(HOOK_ROUTE, headers=_as_user(BOB))
    assert alice.json() == {"enabled": True}
    assert bob.json() == {"enabled": False}


async def test_hook_setting_gate_is_live_and_costs_no_queries_while_off(
    multi_user_client: httpx.AsyncClient, hooks_gate: HooksGate, db_uri: str
) -> None:
    """Off answers 404 before the user, body or database is looked at; a failing gate is off."""
    for answer in (False, RuntimeError("gate unavailable")):
        hooks_gate.answer = answer
        with recorded_statements(db_uri) as statements:
            refused = [
                await multi_user_client.get(HOOK_ROUTE),
                await multi_user_client.put(HOOK_ROUTE, json={"enabled": True}),
                await multi_user_client.put(HOOK_ROUTE, content=b"{"),
            ]
        assert [response.status_code for response in refused] == [404, 404, 404]
        assert statements == []
        info = await multi_user_client.get("/v1/info")
        assert info.json()["codex_auto_approve_hooks"] is False

    hooks_gate.answer = True
    assert (await multi_user_client.get("/v1/info")).json()["codex_auto_approve_hooks"] is True
    assert (await multi_user_client.get(HOOK_ROUTE, headers=_as_user(ALICE))).status_code == 200


async def test_runner_reads_the_root_owners_hook_choice_but_cannot_change_it(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A sub-agent's review follows the root session's owner, whoever the request names."""
    root, child, unbound = "a" * 32, "b" * 32, "c" * 32
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=root)
    conversations.create_conversation(
        conversation_id=child,
        parent_conversation_id=root,
        runner_id=token_bound_runner_id(RUNNER_TOKEN),
    )
    conversations.create_conversation(conversation_id=unbound, parent_conversation_id=root)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user, session_id in ((ALICE, root), (BOB, child)):
        permissions.ensure_user(user)
        permissions.grant(user, session_id, LEVEL_OWNER)
    await multi_user_client.put(HOOK_ROUTE, json={"enabled": True}, headers=_as_user(ALICE))

    def runner(session_id: str, token: str) -> dict[str, str]:
        return {ORCHESTRATION_SOURCE_HEADER: session_id, RUNNER_TUNNEL_TOKEN_HEADER: token}

    for caller in ({}, _as_user(ALICE), _as_user(BOB)):
        read = await multi_user_client.get(
            HOOK_ROUTE, headers={**runner(child, RUNNER_TOKEN), **caller}
        )
        assert read.json() == {"enabled": True}
    for session_id, token in (
        (child, ""),
        (child, "another-runner"),
        (child, SERVER_TOKEN),
        (unbound, RUNNER_TOKEN),
    ):
        refused = await multi_user_client.get(
            HOOK_ROUTE, headers={**runner(session_id, token), **_as_user(ALICE)}
        )
        assert refused.status_code == 403, (session_id, token)

    for header, value in runner(child, RUNNER_TOKEN).items():
        write = await multi_user_client.put(
            HOOK_ROUTE, json={"enabled": False}, headers={header: value, **_as_user(ALICE)}
        )
        assert write.status_code == 403, header
    kept = await multi_user_client.get(HOOK_ROUTE, headers=_as_user(ALICE))
    assert kept.json() == {"enabled": True}

    # An unreadable value is off for its owner and an error for a runner, never a guess.
    with Session(get_or_create_engine(db_uri)) as session, session.begin():
        upsert_preference_row(
            session, user_id=ALICE, key=CODEX_AUTO_APPROVE_HOOKS_PREFERENCE_KEY, value="maybe"
        )
    shown = await multi_user_client.get(HOOK_ROUTE, headers=_as_user(ALICE))
    assert shown.json() == {"enabled": False}
    transport = httpx.ASGITransport(app=multi_user_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        failed = await client.get(HOOK_ROUTE, headers=runner(child, RUNNER_TOKEN))
    assert failed.status_code == 500


async def test_agent_bundle_advertises_the_hook_setting_without_reading_it(
    multi_user_client: httpx.AsyncClient, hooks_gate: HooksGate, db_uri: str, tmp_path: Path
) -> None:
    session_id, agent_id = "a" * 32, "b" * 32
    LocalArtifactStore(str(tmp_path / "artifacts")).put("bundle", build_agent_bundle("agent"))
    SqlAlchemyAgentStore(db_uri).create(agent_id, "agent", "bundle")
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=session_id,
        agent_id=agent_id,
        runner_id=token_bound_runner_id(RUNNER_TOKEN),
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ALICE)
    permissions.grant(ALICE, session_id, LEVEL_OWNER)

    for offered in (True, False, True):
        hooks_gate.answer = offered
        with recorded_statements(db_uri) as statements:
            bundle = await multi_user_client.get(
                f"/v1/sessions/{session_id}/agent/contents",
                headers={RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN, **_as_user(ALICE)},
            )
        assert bundle.status_code == 200
        assert bundle.headers[CODEX_HOOK_PREFERENCE_HEADER] == ("1" if offered else "0")
        assert not any("preferences" in statement.lower() for statement in statements)


async def test_hook_setting_is_unavailable_without_a_settings_store(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, hooks_gate: HooksGate
) -> None:
    monkeypatch.setattr("omnigent.server.app.open_user_settings_store", lambda _store: None)
    app = request.getfixturevalue("multi_user_app")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/v1/info")).json()["codex_auto_approve_hooks"] is False
        assert (await client.get(HOOK_ROUTE)).status_code == 404
    assert hooks_gate.reads == 0
