"""Provisioning Otto's session on first open: one per person, race-safe, labelled by the server."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_provisioning import OFFLINE_START_FAILED
from omnigent.server.assistant_sessions import ASSISTANT_AGENT_ID
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
from tests.server.assistant_support import build_app, fake_session_create, person

_ALICE = "alice@example.com"
_BOB = "bob@example.com"


async def _open(app: Any, email: str) -> dict[str, Any]:
    async with person(app, email) as client:
        response = await client.get("/v1/assistant")
    assert response.status_code == 200, response.text
    return response.json()


async def test_concurrent_first_opens_create_one_session(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created, delay_s=0.05)

    async with person(app, _ALICE) as first, person(app, _ALICE) as second:
        responses = await asyncio.gather(first.get("/v1/assistant"), second.get("/v1/assistant"))

    statuses = [response.json() for response in responses]
    assert len(created) == 1
    # The claimant gets its session; the other open sees a create in progress.
    bound = {status["session_id"] for status in statuses} - {None}
    assert len(bound) == 1
    assert (await _open(app, _ALICE))["session_id"] in bound
    assert len(created) == 1


async def test_each_person_gets_their_own_session(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)

    alice = await _open(app, _ALICE)
    bob = await _open(app, _BOB)

    assert alice["session_id"] != bob["session_id"]
    assert len(created) == 2


async def test_a_failed_create_lets_the_next_open_try_again(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    create_session = app.state.project_session_create
    attempts: list[int] = []

    async def flaky(request: Any, user_id: str | None, payload: Any, before_launch: Any) -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise OmnigentError("The sandbox is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
        return await create_session(request, user_id, payload, before_launch)

    app.state.project_session_create = flaky

    failed = await _open(app, _ALICE)
    recovered = await _open(app, _ALICE)

    assert failed["session_id"] is None
    assert failed["state"] == "offline"
    assert failed["offline_reason"] == OFFLINE_START_FAILED
    assert recovered["session_id"] is not None
    assert len(attempts) == 2


async def test_the_real_create_path_labels_otto_and_files_it_in_no_project(
    db_uri: str, tmp_path: Path
) -> None:
    # No fake create: the session comes from the same create route a person's request uses.
    app = build_app(db_uri, tmp_path)

    status = await _open(app, _ALICE)

    session_id = status["session_id"]
    assert session_id is not None
    conversation = app.state.test_conversations.get_conversation(session_id)
    assert conversation is not None
    assert conversation.labels[ASSISTANT_LABEL_KEY] == _ALICE
    assert conversation.project_id is None
    assert conversation.agent_id == ASSISTANT_AGENT_ID
    assert app.state.assistant_sessions.owner_of(session_id) == _ALICE


async def test_a_client_cannot_seed_the_assistant_label_on_create(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)

    async with person(app, _ALICE) as client:
        response = await client.post(
            "/v1/sessions",
            json={"agent_id": ASSISTANT_AGENT_ID, "labels": {ASSISTANT_LABEL_KEY: _ALICE}},
        )

    assert response.status_code == 400, response.text
    assert app.state.assistant_sessions.session_for(_ALICE) is None


async def test_a_server_without_a_session_create_reports_otto_offline_and_retries(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    create_session = app.state.project_session_create
    app.state.project_session_create = None

    unavailable = await _open(app, _ALICE)
    app.state.project_session_create = create_session
    recovered = await _open(app, _ALICE)

    assert unavailable["session_id"] is None
    assert unavailable["state"] == "offline"
    assert unavailable["offline_reason"] == OFFLINE_START_FAILED
    assert recovered["session_id"] is not None
