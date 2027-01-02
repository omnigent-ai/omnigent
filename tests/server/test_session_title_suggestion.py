"""On-demand title suggestions propose a title without saving one."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.entities import Conversation
from omnigent.entities.conversation import (
    FunctionCallData,
    MessageData,
    NewConversationItem,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.background_session_titles import BackgroundTitleRequest
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent, register_test_runner

pytestmark = pytest.mark.asyncio

#: Registered so a test session's runner reads as online and the suggestion runs.
_RUNNER_ID = "runner_suggest"


@pytest.fixture
def suggest_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "suggest-artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store, cache_dir=tmp_path / "suggest-cache"
        ),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )


@pytest_asyncio.fixture
async def suggest_client(suggest_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    # Registering a runner needs a running loop, so it happens here rather than
    # in the synchronous app fixture.
    register_test_runner(suggest_app, _RUNNER_ID)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=suggest_app),
        base_url="http://test",
        headers={"X-Forwarded-Email": "owner@example.test"},
    ) as client:
        yield client
    await suggest_app.state.background_title_coordinator.shutdown()


@pytest_asyncio.fixture
async def suggest_session(db_uri: str, suggest_client: httpx.AsyncClient) -> Conversation:
    agent = await create_test_agent(suggest_client)
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(
        kind="default",
        title="Fix login bug",
        agent_id=agent["id"],
        runner_id=_RUNNER_ID,
    )
    SqlAlchemyPermissionStore(db_uri).grant("owner@example.test", session.id, LEVEL_OWNER)
    return session


def append_message(
    store: SqlAlchemyConversationStore,
    session_id: str,
    role: str,
    text: str,
    *,
    is_meta: bool = False,
) -> None:
    block_type = "input_text" if role == "user" else "output_text"
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_seed",
                data=MessageData(
                    role=role,
                    content=[{"type": block_type, "text": text}],
                    agent=None if role == "user" else "test-agent",
                    is_meta=is_meta,
                ),
            )
        ],
    )


async def test_suggestion_is_returned_without_saving_it(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    append_message(store, suggest_session.id, "user", "help me fix the login bug")
    append_message(store, suggest_session.id, "assistant", "I will trace the auth flow.")
    append_message(store, suggest_session.id, "user", "it is still throttling at 100 req/min")
    generator = AsyncMock(return_value="Auth endpoint rate limiting")
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(f"/v1/sessions/{suggest_session.id}/suggest-title")

    assert response.status_code == 200, response.text
    assert response.json() == {"title": "Auth endpoint rate limiting", "reason": None}
    # The whole point: a suggestion is a proposal, so the session keeps its title.
    snapshot = store.get_conversation(suggest_session.id)
    assert snapshot is not None and snapshot.title == "Fix login bug"

    request = generator.call_args.args[0]
    assert isinstance(request, BackgroundTitleRequest)
    assert request.session_id == suggest_session.id
    assert request.agent_id == suggest_session.agent_id
    assert request.harness_override == suggest_session.harness_override
    assert request.model_override == suggest_session.model_override
    # Origin and current work both reach the model; the stale first message alone would not.
    assert "help me fix the login bug" in request.prompt
    assert "still throttling at 100 req/min" in request.prompt


async def test_prompt_skips_tool_calls_and_meta_items(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    append_message(store, suggest_session.id, "user", "index the workspace")
    store.append(
        suggest_session.id,
        [
            NewConversationItem(
                type="function_call",
                response_id="resp_seed",
                data=FunctionCallData(
                    agent="test-agent",
                    name="workspace_file_search",
                    arguments="{}",
                    call_id="call_seed",
                ),
            )
        ],
    )
    append_message(
        store, suggest_session.id, "assistant", "injected skill instructions", is_meta=True
    )
    append_message(store, suggest_session.id, "assistant", "the index now covers every file")
    generator = AsyncMock(return_value="Workspace indexing")
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(f"/v1/sessions/{suggest_session.id}/suggest-title")

    assert response.status_code == 200, response.text
    prompt = generator.call_args.args[0].prompt
    assert "index the workspace" in prompt
    assert "the index now covers every file" in prompt
    assert "workspace_file_search" not in prompt
    assert "injected skill instructions" not in prompt


async def test_child_session_reports_not_top_level(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = SqlAlchemyConversationStore(db_uri).create_conversation(
        kind="default", title="worker:task", parent_conversation_id=suggest_session.id
    )
    generator = AsyncMock()
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(f"/v1/sessions/{child.id}/suggest-title")

    assert response.status_code == 200, response.text
    assert response.json() == {"title": None, "reason": "not_top_level"}
    generator.assert_not_awaited()


async def test_agent_type_without_a_title_generator_reports_unsupported(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    store.update_conversation(suggest_session.id, harness_override="goose")
    append_message(store, suggest_session.id, "user", "summarize the release notes")
    generator = AsyncMock()
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(f"/v1/sessions/{suggest_session.id}/suggest-title")

    assert response.status_code == 200, response.text
    assert response.json() == {"title": None, "reason": "unsupported"}
    generator.assert_not_awaited()


@pytest.mark.parametrize("runner_id", [None, "runner_never_registered"])
async def test_session_without_a_live_runner_reports_inactive(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    runner_id: str | None,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(
        kind="default", title="Stopped session", runner_id=runner_id
    )
    SqlAlchemyPermissionStore(db_uri).grant("owner@example.test", session.id, LEVEL_OWNER)
    append_message(store, session.id, "user", "check the deploy")
    generator = AsyncMock()
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(f"/v1/sessions/{session.id}/suggest-title")

    assert response.status_code == 200, response.text
    assert response.json() == {"title": None, "reason": "inactive"}
    generator.assert_not_awaited()


async def test_session_with_no_readable_message_reports_generation_failed(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generator = AsyncMock()
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(f"/v1/sessions/{suggest_session.id}/suggest-title")

    assert response.status_code == 200, response.text
    assert response.json() == {"title": None, "reason": "generation_failed"}
    generator.assert_not_awaited()


@pytest.mark.parametrize("failure", [None, "", "?"])
async def test_unusable_generation_reports_failure_and_keeps_the_title(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    append_message(store, suggest_session.id, "user", "rename this session please")
    monkeypatch.setattr(
        suggest_app.state.background_title_coordinator,
        "_generator",
        AsyncMock(return_value=failure),
    )

    response = await suggest_client.post(f"/v1/sessions/{suggest_session.id}/suggest-title")

    assert response.status_code == 200, response.text
    assert response.json() == {"title": None, "reason": "generation_failed"}
    snapshot = store.get_conversation(suggest_session.id)
    assert snapshot is not None and snapshot.title == suggest_session.title


@pytest.mark.parametrize(
    "level,expected_status", [(None, 404), (LEVEL_READ, 403), (LEVEL_EDIT, 200)]
)
async def test_suggestion_requires_edit_access(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    level: int | None,
    expected_status: int,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    append_message(store, suggest_session.id, "user", "look at the flaky test")
    if level is not None:
        SqlAlchemyPermissionStore(db_uri).grant(
            "collaborator@example.test", suggest_session.id, level
        )
    generator = AsyncMock(return_value="Flaky test investigation")
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(
        f"/v1/sessions/{suggest_session.id}/suggest-title",
        headers={"X-Forwarded-Email": "collaborator@example.test"},
    )

    assert response.status_code == expected_status, response.text
    assert generator.await_count == (1 if expected_status == 200 else 0)


async def test_suggestion_honours_the_owners_title_instructions(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = await suggest_client.put(
        "/v1/settings/session-title-instructions",
        json={"instructions": "End every title with the ticket id."},
    )
    assert saved.status_code == 200, saved.text
    append_message(
        SqlAlchemyConversationStore(db_uri), suggest_session.id, "user", "triage OMNI-1"
    )
    generator = AsyncMock(return_value="Triage the crash OMNI-1")
    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)

    response = await suggest_client.post(f"/v1/sessions/{suggest_session.id}/suggest-title")

    assert response.status_code == 200, response.text
    instructions = generator.call_args.args[0].additional_instructions
    assert instructions is not None
    assert instructions.endswith("End every title with the ticket id.")


async def test_concurrent_requests_share_one_generation(
    suggest_app: FastAPI,
    suggest_client: httpx.AsyncClient,
    suggest_session: Conversation,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    append_message(
        SqlAlchemyConversationStore(db_uri), suggest_session.id, "user", "why is it slow"
    )
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def generator(_request: BackgroundTitleRequest) -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "Slow query investigation"

    monkeypatch.setattr(suggest_app.state.background_title_coordinator, "_generator", generator)
    url = f"/v1/sessions/{suggest_session.id}/suggest-title"
    first = asyncio.create_task(suggest_client.post(url))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        second = asyncio.create_task(suggest_client.post(url))
        # Let the second request reach the in-flight check before the first finishes.
        await asyncio.sleep(0.05)
    finally:
        release.set()
        responses = await asyncio.gather(first, second)

    assert calls == 1
    for response in responses:
        assert response.status_code == 200, response.text
        assert response.json() == {"title": "Slow query investigation", "reason": None}
