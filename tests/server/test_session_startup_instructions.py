"""A launching native session gets its instructions from the server, through its runner only.

The route checks the caller before anything else, answers the providers' text with the
session's update note, and records the text as delivered, so the next message doesn't send
it again. The Factory provider has text only for sessions in active Factory projects.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.utils import get_or_create_engine
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.instructions import FactoryInstructionsProvider
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.instructions_notice import (
    INSTRUCTIONS_FIELD,
    STARTUP_INSTRUCTIONS_CONFIRM_PATH,
    STARTUP_INSTRUCTIONS_PATH,
    UPDATED_NOTICE,
    update_channel_note,
)
from omnigent.server import session_instructions
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_session_instructions import _forward, _fresh, _Provider

_TOKEN = "runner-binding-token"
_CONFIRM = STARTUP_INSTRUCTIONS_CONFIRM_PATH
_FACTORY_TABLES = ("project_identities", "project_tickets", "project_shares", "beta_factory")


def _app(db_uri: str, tmp_path: Path, features: str = "") -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
    )


@asynccontextmanager
async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _session(
    db_uri: str, *, project_id: str | None = None, labels: dict[str, str] | None = None
) -> str:
    return (
        SqlAlchemyConversationStore(db_uri)
        .create_conversation(
            agent_id=uuid.uuid4().hex,
            runner_id=token_bound_runner_id(_TOKEN),
            project_id=project_id,
            labels={"omnigent.wrapper": "codex-native-ui", **(labels or {})},
        )
        .id
    )


def _from_runner(session_id: str, token: str = _TOKEN) -> dict[str, str]:
    return {ORCHESTRATION_SOURCE_HEADER: session_id, RUNNER_TUNNEL_TOKEN_HEADER: token}


@contextmanager
def _statements(db_uri: str) -> Iterator[list[str]]:
    """Every SQL statement the database runs inside the block."""
    seen: list[str] = []
    engine = get_or_create_engine(db_uri)

    def record(*args: Any) -> None:
        seen.append(args[2])

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


@pytest.fixture
def provider() -> Iterator[_Provider]:
    registered = _Provider("Follow the new rules.")
    unregister = session_instructions.register_session_instructions_provider(registered)
    try:
        yield registered
    finally:
        unregister()


async def test_only_the_sessions_runner_is_answered_even_with_no_provider(
    db_uri: str, tmp_path: Path
) -> None:
    session_id = _session(db_uri)
    async with _client(_app(db_uri, tmp_path)) as client:
        for path, body in ((STARTUP_INSTRUCTIONS_PATH, None), (_CONFIRM, {"digest": "0" * 64})):
            for headers in (
                {},
                {ORCHESTRATION_SOURCE_HEADER: session_id},
                _from_runner(session_id, "another-runner-token"),
            ):
                response = await client.post(path, headers=headers, json=body)
                assert response.status_code == 403, (path, headers)
        with _statements(db_uri) as statements:
            response = await client.post(
                STARTUP_INSTRUCTIONS_PATH, headers=_from_runner(session_id)
            )
    assert response.status_code == 200
    assert response.json() == {"instructions": None, "digest": None}
    # With no provider, the launch fetch only checks the caller: it writes nothing.
    writes = ("INSERT", "UPDATE", "DELETE")
    assert not [s for s in statements if s.lstrip().upper().startswith(writes)]
    labels = SqlAlchemyConversationStore(db_uri).get_conversation(session_id).labels
    assert not any(key.startswith(session_instructions.LABEL_PREFIX) for key in labels)


async def _launch(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, session_id: str
) -> tuple[str, str]:
    """Fetch a session's launch text as its runner; returns the nonce and the digest."""
    launch = (
        await client.post(STARTUP_INSTRUCTIONS_PATH, headers=_from_runner(session_id))
    ).json()
    nonce = store.get_conversation(session_id).labels[session_instructions.NONCE_LABEL]
    assert launch["instructions"] == f"Follow the new rules.\n\n{update_channel_note(nonce)}"
    return nonce, launch["digest"]


async def _confirm(client: httpx.AsyncClient, session_id: str, digest: str) -> bool:
    response = await client.post(
        _CONFIRM, headers=_from_runner(session_id), json={"digest": digest}
    )
    return response.json()["recorded"]


async def test_a_confirmed_launch_is_followed_by_no_update_until_the_text_changes(
    db_uri: str, tmp_path: Path, provider: _Provider
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = _session(db_uri)
    async with _client(_app(db_uri, tmp_path)) as client:
        nonce, digest = await _launch(client, store, session_id)
        # Fetching records nothing; only the runner's confirmation does.
        assert (
            session_instructions.DELIVERED_LABEL not in store.get_conversation(session_id).labels
        )
        assert await _confirm(client, session_id, digest)
        # The session's views never show the nonce or the text.
        for path in (f"/v1/sessions/{session_id}", "/v1/sessions"):
            shown = (await client.get(path)).text
            assert nonce not in shown and "Follow the new rules." not in shown

    first = await _forward(_fresh(store, session_id), store)
    assert first[INSTRUCTIONS_FIELD] == {"nonce": nonce, "update": None}
    provider.text = "Follow the newer rules."
    edited = await _forward(_fresh(store, session_id), store)
    assert edited[INSTRUCTIONS_FIELD]["update"] == UPDATED_NOTICE + "Follow the newer rules."
    after = await _forward(_fresh(store, session_id), store)
    assert after[INSTRUCTIONS_FIELD] == {"nonce": nonce, "update": None}


@pytest.mark.parametrize("confirmation", ["lost", "stale"])
async def test_an_unconfirmed_launch_gets_the_text_with_its_first_message(
    db_uri: str, tmp_path: Path, provider: _Provider, confirmation: str
) -> None:
    """A fetch whose answer or confirmation was lost costs a repeat, never the text."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = _session(db_uri)
    async with _client(_app(db_uri, tmp_path)) as client:
        nonce, digest = await _launch(client, store, session_id)
        if confirmation == "stale":
            # The text changed between the launch's fetch and its confirmation.
            provider.text = "Follow the newer rules."
            assert not await _confirm(client, session_id, digest)

    first = await _forward(_fresh(store, session_id), store)
    assert first[INSTRUCTIONS_FIELD] == {"nonce": nonce, "update": UPDATED_NOTICE + provider.text}
    after = await _forward(_fresh(store, session_id), store)
    assert after[INSTRUCTIONS_FIELD] == {"nonce": nonce, "update": None}


def test_racing_writers_share_the_first_nonce(db_uri: str) -> None:
    """A writer holding a view from before another created the nonce gets that nonce."""
    store = SqlAlchemyConversationStore(db_uri)
    stale = store.get_conversation(_session(db_uri))
    first = session_instructions.session_instructions_nonce(store, stale)
    assert session_instructions.session_instructions_nonce(store, stale) == first
    assert store.get_conversation(stale.id).labels[session_instructions.NONCE_LABEL] == first


def _factory_project(db_uri: str, *, opted_in: bool) -> tuple[str, str]:
    """A single-user project with a mandate and a Reviewer; returns the project and role ids."""
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id[:6]}", None)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project_id, actor_user_id=None, changes={"mandate": "Ship weekly."})
    if opted_in:
        settings.update(project_id, actor_user_id=None, changes={"enabled": True})
    reviewer = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=None, name="Reviewer", instructions="Review every PR."
    )
    return project_id, reviewer.id


@pytest.mark.parametrize(
    ("features", "opted_in"),
    [("factory", True), ("", True), ("factory", False)],
    ids=["active", "flag-off", "not-opted-in"],
)
async def test_the_factory_provider_answers_only_active_projects(
    db_uri: str, tmp_path: Path, features: str, opted_in: bool
) -> None:
    project_id, reviewer = _factory_project(db_uri, opted_in=opted_in)
    session_id = _session(
        db_uri, project_id=project_id, labels={PROJECT_IDENTITY_LABEL_KEY: reviewer}
    )
    app = _app(db_uri, tmp_path, features)
    # Registered as the lifespan does (see the last test), without starting the server.
    unregister = session_instructions.register_session_instructions_provider(
        FactoryInstructionsProvider(app.state.factory)
    )
    try:
        async with _client(app) as client:
            with _statements(db_uri) as statements:
                response = await client.post(
                    STARTUP_INSTRUCTIONS_PATH, headers=_from_runner(session_id)
                )
    finally:
        unregister()
    opened = set(app.state.factory._stores)
    text = response.json()["instructions"]
    touched = {table for table in _FACTORY_TABLES if any(table in s for s in statements)}
    if features and opted_in:
        mandate, identity, guidance = text.split("\n\n## ", 2)
        assert mandate.startswith("## Project mandate") and "Ship weekly." in mandate
        assert identity.startswith("Project identity: Reviewer")
        assert "for this project only" in identity and "never widen it" in identity
        assert "Review every PR." in identity
        assert guidance.startswith("Working on tickets") and "Omnigent may later send" in guidance
        assert touched == {"project_identities"} and opened == {"projects", "identities"}
        return
    assert text is None and touched == set()
    # Off: not even the project row is read. Not turned on: the row, and no Factory store.
    assert opened == (set() if not features else {"projects"})
    assert any("FROM projects" in s for s in statements) is bool(features)


# Last in the file: locally, a server lifespan in a test can stall later thread hand-offs.
@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["", "factory"])
async def test_the_server_registers_the_factory_provider_for_its_lifetime(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str
) -> None:
    app = _app(db_uri, tmp_path, features)
    assert not session_instructions.has_session_instructions_providers()
    async with app.router.lifespan_context(app):
        [registered] = session_instructions._providers
        assert isinstance(registered, FactoryInstructionsProvider)
        assert registered._runtime is app.state.factory
    assert not session_instructions.has_session_instructions_providers()
