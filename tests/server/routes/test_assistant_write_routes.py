"""Otto's ask-first write routes: each one answers the owner's Otto session and changes only what
the owner owns.

Agent calls carry Otto's session as the source, bound to a runner token, as the runner sends them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.assistant_support import build_app, fake_session_create

ALICE = "alice@example.com"
BOB = "bob@example.com"
RUNNER_TOKEN = "otto-test-runner-token"
AGENT_PROJECTS_PATH = "/v1/assistant/agent/projects"
PROJECTS_PATH = "/v1/projects"


@dataclass
class Writes:
    app: Any
    client: httpx.AsyncClient
    db_uri: str
    otto: str
    other: str
    created: list[dict[str, Any]]


def _as(user: str | None, source: str | None = None) -> dict[str, str]:
    """Headers for *user*. With *source*, the request comes from that session's runner."""
    headers: dict[str, str] = {}
    if user is not None:
        headers["X-Forwarded-Email"] = user
    if source is not None:
        headers[ORCHESTRATION_SOURCE_HEADER] = source
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = RUNNER_TOKEN
    return headers


def _bind_runner(app: Any, session_id: str) -> None:
    app.state.test_conversations.set_runner_id(session_id, token_bound_runner_id(RUNNER_TOKEN))


async def _writes(db_uri: str, tmp_path: Path, features: str) -> AsyncIterator[Writes]:
    app = build_app(db_uri, tmp_path, with_projects=True, features=features)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        opened = await client.get("/v1/assistant", headers=_as(ALICE))
        assert opened.status_code == 200, opened.text
        otto = opened.json()["session_id"]
        _bind_runner(app, otto)
        # A session Alice owns that isn't her Otto: it carries the same runner, and no label.
        other = app.state.test_conversations.create_conversation(title="Alice's chat").id
        permissions = SqlAlchemyPermissionStore(db_uri)
        for user in (ALICE, BOB):
            permissions.ensure_user(user)
        permissions.grant(ALICE, other, LEVEL_OWNER)
        _bind_runner(app, other)
        yield Writes(
            app=app, client=client, db_uri=db_uri, otto=otto, other=other, created=created
        )
    factory = getattr(app.state, "factory", None)
    if factory is not None:
        factory.close()


@pytest_asyncio.fixture
async def writes(db_uri: str, tmp_path: Path) -> AsyncIterator[Writes]:
    """Otto on the feature board: Factory off, so a new project's Lead starts here."""
    async for ws in _writes(db_uri, tmp_path, features=""):
        yield ws


async def _owned_project_names(client: httpx.AsyncClient, user: str) -> list[str]:
    listed = await client.get(PROJECTS_PATH, headers=_as(user))
    assert listed.status_code == 200, listed.text
    return [project["name"] for project in listed.json()["data"]]


# Project create


async def test_otto_creates_a_project_for_its_owner_with_its_lead(writes: Writes) -> None:
    response = await writes.client.post(
        AGENT_PROJECTS_PATH, json={"name": "Docs refresh"}, headers=_as(ALICE, writes.otto)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "assistant.project"
    assert body["id"] and "main_session_id" in body
    assert await _owned_project_names(writes.client, ALICE) == ["Docs refresh"]
    lead = [payload for payload in writes.created if payload.get("project_main_session")]
    assert len(lead) == 1
    assert lead[0]["project_id"] == body["id"]
    assert lead[0]["title"] == "Lead"


async def test_a_person_calling_the_project_route_is_refused(writes: Writes) -> None:
    response = await writes.client.post(
        AGENT_PROJECTS_PATH, json={"name": "Docs refresh"}, headers=_as(ALICE)
    )

    assert response.status_code == 403
    assert await _owned_project_names(writes.client, ALICE) == []


async def test_another_session_of_the_person_is_refused_as_not_otto(writes: Writes) -> None:
    response = await writes.client.post(
        AGENT_PROJECTS_PATH, json={"name": "Docs refresh"}, headers=_as(ALICE, writes.other)
    )

    assert response.status_code == 403
    assert "Otto" in response.text
    assert await _owned_project_names(writes.client, ALICE) == []


@pytest.mark.parametrize(
    "body",
    [
        {"name": "   "},
        {"name": ""},
        {"name": "x" * 101},
        {"name": "Docs", "config": {"agent_id": "anything"}},
        {"name": "Docs", "mandate": "Do everything"},
        {},
    ],
)
async def test_a_bad_body_is_refused_and_creates_nothing(
    writes: Writes, body: dict[str, Any]
) -> None:
    response = await writes.client.post(
        AGENT_PROJECTS_PATH, json=body, headers=_as(ALICE, writes.otto)
    )

    assert response.status_code == 422, response.text
    assert await _owned_project_names(writes.client, ALICE) == []


async def test_a_name_the_owner_already_uses_is_refused(writes: Writes) -> None:
    first = await writes.client.post(
        AGENT_PROJECTS_PATH, json={"name": "Docs refresh"}, headers=_as(ALICE, writes.otto)
    )
    again = await writes.client.post(
        AGENT_PROJECTS_PATH, json={"name": "Docs refresh"}, headers=_as(ALICE, writes.otto)
    )

    assert first.status_code == 200, first.text
    assert again.status_code == 409, again.text
    assert await _owned_project_names(writes.client, ALICE) == ["Docs refresh"]


async def test_a_project_whose_lead_cannot_start_is_removed_again(writes: Writes) -> None:
    async def fail_to_start(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the runner is unavailable")

    writes.app.state.project_session_create = fail_to_start

    with pytest.raises(RuntimeError):
        await writes.client.post(
            AGENT_PROJECTS_PATH, json={"name": "Docs refresh"}, headers=_as(ALICE, writes.otto)
        )

    assert await _owned_project_names(writes.client, ALICE) == []
