"""A session's harness launches carry the server's provenance in OMNIGENT_EXECUTION_SOURCE."""

from __future__ import annotations

import asyncio
import dataclasses
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from omnigent.inner.agent_env import BASE_ALLOW_EXACT, clean_agent_env
from omnigent.inner.os_env import _DEFAULT_ENV_PASSTHROUGH
from omnigent.runner.app import create_runner_app
from omnigent.runner.identity import EXECUTION_SOURCE_ENV_VAR
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    build_runner_session_init_payload,
)
from omnigent.server import session_live_state
from omnigent.server.session_provenance import session_provenance, with_execution_source
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_AGENT_ID = uuid4().hex


async def _initialize(registry: SessionResourceRegistry, body: dict[str, object]) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(404)),
        base_url="http://server.test",
    ) as server:
        # Starts no harness: only what the init keeps for later launches is under test.
        process_manager = Mock(get_client=AsyncMock())
        app = create_runner_app(
            process_manager=process_manager, server_client=server, resource_registry=registry
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner.test"
        ) as runner:
            response = await runner.post("/v1/sessions", json=body)
            assert response.is_success, response.text


async def _launch_env(conversations: SqlAlchemyConversationStore, session_id: str) -> str | None:
    """Run the server's init build and the runner's init, then read the launch env."""
    session = conversations.get_conversation(session_id)
    assert session is not None
    body = await with_execution_source(
        build_runner_session_init_payload(session, server_version="test"),
        session,
        conversations=conversations,
    )
    registry = SessionResourceRegistry()
    await asyncio.wait_for(_initialize(registry, body), timeout=60)
    return registry.client_surface_env(session_id).get(EXECUTION_SOURCE_ENV_VAR)


def _store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


async def test_a_scheduled_run_session_launches_as_automation(db_uri: str) -> None:
    conversations = _store(db_uri)
    session = conversations.create_conversation(
        agent_id=_AGENT_ID, labels={SCHEDULED_TASK_RUN_LABEL_KEY: "run_1"}
    )

    assert await _launch_env(conversations, session.id) == "automation"


async def test_a_worker_an_automation_created_launches_as_automation(db_uri: str) -> None:
    conversations = _store(db_uri)
    automation = conversations.create_conversation(
        agent_id=_AGENT_ID, labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: "st_1"}
    )
    sub_agent = conversations.create_conversation(
        agent_id=_AGENT_ID, parent_conversation_id=automation.id
    )
    worker = conversations.create_conversation(
        agent_id=_AGENT_ID, labels={CREATED_BY_SESSION_LABEL_KEY: sub_agent.id}
    )

    assert await _launch_env(conversations, sub_agent.id) == "automation"
    assert await _launch_env(conversations, worker.id) == "automation"


async def test_an_interactive_session_launches_as_interactive(db_uri: str) -> None:
    conversations = _store(db_uri)
    root = conversations.create_conversation(agent_id=_AGENT_ID)
    child = conversations.create_conversation(agent_id=_AGENT_ID, parent_conversation_id=root.id)

    assert await _launch_env(conversations, root.id) == "interactive"
    assert await _launch_env(conversations, child.id) == "interactive"


def test_a_missing_parent_is_unknown(db_uri: str) -> None:
    conversations = _store(db_uri)
    session = conversations.create_conversation(agent_id=_AGENT_ID)
    # A store deletes children with their parent, so only a broken row has a missing one.
    orphan = dataclasses.replace(session, parent_conversation_id=uuid4().hex)

    assert session_provenance(conversations, orphan).execution_source == "unknown"


@pytest.mark.parametrize(
    ("creator_labels", "expected"),
    [({}, "interactive"), ({SCHEDULED_TASK_RUN_LABEL_KEY: "run_1"}, "automation")],
    ids=["interactive-creator", "automation-creator"],
)
async def test_a_worker_whose_creator_was_deleted_keeps_the_creator_source(
    db_uri: str, creator_labels: dict[str, str], expected: str
) -> None:
    conversations = _store(db_uri)
    creator = conversations.create_conversation(agent_id=_AGENT_ID, labels=creator_labels)
    worker = conversations.create_conversation(
        agent_id=_AGENT_ID, labels={CREATED_BY_SESSION_LABEL_KEY: creator.id}
    )
    await conversations.delete_conversation(creator.id)
    assert conversations.get_conversation(creator.id) is None

    assert await _launch_env(conversations, worker.id) == expected


async def test_a_failed_provenance_lookup_launches_as_unknown(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = _store(db_uri)
    root = conversations.create_conversation(agent_id=_AGENT_ID)
    child = conversations.create_conversation(agent_id=_AGENT_ID, parent_conversation_id=root.id)
    session = conversations.get_conversation(child.id)
    assert session is not None

    def unavailable(session_id: str) -> None:
        raise RuntimeError("Metadata database unavailable")

    monkeypatch.setattr(conversations, "get_conversation", unavailable)
    body = await with_execution_source(
        build_runner_session_init_payload(session, server_version="test"),
        session,
        conversations=conversations,
    )

    assert body[SESSION_INIT_PAYLOAD_KEY]["execution_source"] == "unknown"  # type: ignore[index]


async def test_no_store_stamps_unknown(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    conversations = _store(db_uri)
    session = conversations.create_conversation(agent_id=_AGENT_ID)
    monkeypatch.setattr(session_live_state, "_store", None)
    body = await with_execution_source(
        build_runner_session_init_payload(session, server_version="test"), session
    )

    assert body[SESSION_INIT_PAYLOAD_KEY]["execution_source"] == "unknown"  # type: ignore[index]


async def test_a_body_without_an_envelope_is_unchanged() -> None:
    body: dict[str, object] = {"session_id": "s", "agent_id": "a", "sub_agent_name": None}

    assert await with_execution_source(body, Mock()) is body


@pytest.mark.parametrize(
    "value", [None, "", "Interactive", "interactive ", "yes", True, ["interactive"]]
)
async def test_an_absent_or_invalid_envelope_value_launches_as_unknown(
    db_uri: str, value: object
) -> None:
    conversations = _store(db_uri)
    session = conversations.create_conversation(agent_id=_AGENT_ID)
    body = build_runner_session_init_payload(session, server_version="test")
    if value is not None:
        body[SESSION_INIT_PAYLOAD_KEY]["execution_source"] = value  # type: ignore[index]
    registry = SessionResourceRegistry()

    await _initialize(registry, body)

    assert registry.client_surface_env(session.id)[EXECUTION_SOURCE_ENV_VAR] == "unknown"


async def test_a_legacy_init_without_an_envelope_launches_as_unknown() -> None:
    registry = SessionResourceRegistry()

    await _initialize(registry, {"session_id": "legacy", "agent_id": "a", "sub_agent_name": None})

    assert registry.client_surface_env("legacy")[EXECUTION_SOURCE_ENV_VAR] == "unknown"


async def test_a_session_label_cannot_claim_interactive(db_uri: str) -> None:
    conversations = _store(db_uri)
    session = conversations.create_conversation(
        agent_id=_AGENT_ID,
        labels={
            SCHEDULED_TASK_RUN_LABEL_KEY: "run_1",
            "execution_source": "interactive",
            EXECUTION_SOURCE_ENV_VAR: "interactive",
        },
    )

    assert await _launch_env(conversations, session.id) == "automation"


def test_every_session_gets_a_value_that_overrides_an_inherited_one() -> None:
    registry = SessionResourceRegistry()
    registry.set_execution_source("automated", "automation")
    inherited = {EXECUTION_SOURCE_ENV_VAR: "interactive"}

    assert {**inherited, **registry.client_surface_env("automated")}[
        EXECUTION_SOURCE_ENV_VAR
    ] == "automation"
    assert {**inherited, **registry.client_surface_env("never-initialized")}[
        EXECUTION_SOURCE_ENV_VAR
    ] == "unknown"


def test_the_value_survives_the_sandbox_env_scrubbers() -> None:
    assert EXECUTION_SOURCE_ENV_VAR in BASE_ALLOW_EXACT
    assert EXECUTION_SOURCE_ENV_VAR in _DEFAULT_ENV_PASSTHROUGH
    assert clean_agent_env(source={EXECUTION_SOURCE_ENV_VAR: "automation"}) == {
        EXECUTION_SOURCE_ENV_VAR: "automation"
    }
