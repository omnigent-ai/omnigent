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

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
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
AGENT_TICKETS_PATH = "/v1/assistant/agent/tickets"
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


@pytest_asyncio.fixture
async def writes_factory(db_uri: str, tmp_path: Path) -> AsyncIterator[Writes]:
    """Otto with Factory on, so a project that turns Factory on files through Factory."""
    async for ws in _writes(db_uri, tmp_path, features="factory"):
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


# Ticket create


async def _feature_project(client: httpx.AsyncClient, user: str, name: str) -> str:
    created = await client.post(PROJECTS_PATH, json={"name": name}, headers=_as(user))
    assert created.status_code == 200, created.text
    return created.json()["id"]


async def _factory_project(client: httpx.AsyncClient, db_uri: str, name: str) -> str:
    project_id = await _feature_project(client, ALICE, name)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    return project_id


def _ticket_body(project: str, **changes: Any) -> dict[str, Any]:
    return {"project": project, "title": "Export drops rows", **changes}


async def test_otto_files_a_ticket_on_a_feature_board_project(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")

    response = await writes.client.post(
        AGENT_TICKETS_PATH,
        json=_ticket_body(
            project, description="Page two", labels=[{"key": "kind", "value": "bug"}]
        ),
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 200, response.text
    assert response.json()["board"] == "tickets"
    assert response.json()["project_id"] == project
    listed = await writes.client.get(f"/v1/projects/{project}/tickets", headers=_as(ALICE))
    assert "Export drops rows" in listed.text


async def test_otto_files_a_ticket_on_a_factory_project_through_factory(
    writes_factory: Writes,
) -> None:
    project = await _factory_project(writes_factory.client, writes_factory.db_uri, "Factory board")

    response = await writes_factory.client.post(
        AGENT_TICKETS_PATH, json=_ticket_body(project), headers=_as(ALICE, writes_factory.otto)
    )

    assert response.status_code == 200, response.text
    assert response.json()["board"] == "factory"
    listed = await writes_factory.client.get(
        f"/v1/projects/{project}/factory/tickets", headers=_as(ALICE)
    )
    assert "Export drops rows" in listed.text


async def test_a_shared_project_is_refused_at_manager_level_and_nothing_is_filed(
    writes: Writes,
) -> None:
    shared = await _feature_project(writes.client, BOB, "Bob's board")
    shared_to_alice = await writes.client.post(
        f"/v1/projects/{shared}/shares",
        json={"user_id": ALICE, "role": "manager"},
        headers=_as(BOB),
    )
    assert shared_to_alice.status_code == 200, shared_to_alice.text

    response = await writes.client.post(
        AGENT_TICKETS_PATH, json=_ticket_body(shared), headers=_as(ALICE, writes.otto)
    )

    assert response.status_code == 403
    assert "An agent can only change a project its owner owns" in response.text
    listed = await writes.client.get(f"/v1/projects/{shared}/tickets", headers=_as(BOB))
    assert "Export drops rows" not in listed.text


async def test_a_project_the_person_cannot_see_is_not_found(writes: Writes) -> None:
    hidden = await _feature_project(writes.client, BOB, "Bob's private board")

    response = await writes.client.post(
        AGENT_TICKETS_PATH, json=_ticket_body(hidden), headers=_as(ALICE, writes.otto)
    )

    assert response.status_code == 404


@pytest.mark.parametrize("source", [None, "other"])
async def test_a_person_or_another_session_cannot_file_through_otto(
    writes: Writes, source: str | None
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    source_id = writes.other if source == "other" else None

    response = await writes.client.post(
        AGENT_TICKETS_PATH, json=_ticket_body(project), headers=_as(ALICE, source_id)
    )

    assert response.status_code == 403
    listed = await writes.client.get(f"/v1/projects/{project}/tickets", headers=_as(ALICE))
    assert "Export drops rows" not in listed.text


@pytest.mark.parametrize(
    "label_key", ["product-ok", "risk-ok", "owner-ok", "push-ok", "needs-human"]
)
async def test_otto_cannot_file_a_sign_off_or_a_needs_human_label(
    writes: Writes, label_key: str
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")

    response = await writes.client.post(
        AGENT_TICKETS_PATH,
        json=_ticket_body(project, labels=[{"key": label_key, "value": "yes"}]),
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 403
    assert "Otto can't set" in response.text
    listed = await writes.client.get(f"/v1/projects/{project}/tickets", headers=_as(ALICE))
    assert "Export drops rows" not in listed.text


@pytest.mark.parametrize(
    "body",
    [
        {"title": "   "},
        {"title": "x" * 161},
        {"title": "Docs", "labels": [{"key": f"k{index}"} for index in range(21)]},
        {"title": "Docs", "labels": [{"key": "kind"}, {"key": "kind"}]},
        {"title": "Docs", "owner_id": BOB},
        {"title": "Docs", "stage_id": "done"},
    ],
)
async def test_a_bad_ticket_body_is_refused_and_files_nothing(
    writes: Writes, body: dict[str, Any]
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")

    response = await writes.client.post(
        AGENT_TICKETS_PATH, json={"project": project, **body}, headers=_as(ALICE, writes.otto)
    )

    assert response.status_code == 422, response.text
    listed = await writes.client.get(f"/v1/projects/{project}/tickets", headers=_as(ALICE))
    assert "Docs" not in listed.text
