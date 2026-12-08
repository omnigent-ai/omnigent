"""Otto's ask-first write routes: each one answers the owner's Otto session and changes only what
the owner owns.

Agent calls carry Otto's session as the source, bound to a runner token, as the runner sends them.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
from omnigent.runtime import pending_elicitations
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.assistant_support import bind_runner, build_app, fake_session_create

ALICE = "alice@example.com"
BOB = "bob@example.com"
RUNNER_TOKEN = "otto-test-runner-token"
# The credential a capable runner holds for each session it was bound to. A source it
# never held a credential for sends none, as such a runner would.
_ISSUED_CREDENTIALS: dict[str, str] = {}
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
        if source in _ISSUED_CREDENTIALS:
            headers[SESSION_CREDENTIAL_HEADER] = _ISSUED_CREDENTIALS[source]
    return headers


def _bind_runner(app: Any, session_id: str) -> None:
    _ISSUED_CREDENTIALS[session_id] = bind_runner(
        app.state.test_conversations, session_id, RUNNER_TOKEN
    )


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
            project, description="Page two", labels=[{"key": "area", "value": "export"}]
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


async def _share_with_alice(writes: Writes, project_id: str, *, read_only: bool) -> None:
    """Bob shares *project_id* with Alice, as a member or read-only."""
    if read_only:
        project = SqlAlchemyProjectStore(writes.db_uri).get(project_id, user_id=BOB)
        assert project is not None
        SqlProjectShareProvider(writes.db_uri).grant(project, ALICE, LEVEL_READ, actor=BOB)
        return
    shared = await writes.client.post(
        f"/v1/projects/{project_id}/shares", json={"user_id": ALICE}, headers=_as(BOB)
    )
    assert shared.status_code == 200, shared.text


@pytest.mark.parametrize("read_only", [False, True])
async def test_a_ticket_is_filed_in_a_shared_project_unless_the_share_is_read_only(
    writes: Writes, read_only: bool
) -> None:
    shared = await _feature_project(writes.client, BOB, "Bob's board")
    await _share_with_alice(writes, shared, read_only=read_only)

    response = await writes.client.post(
        AGENT_TICKETS_PATH, json=_ticket_body(shared), headers=_as(ALICE, writes.otto)
    )

    listed = await writes.client.get(f"/v1/projects/{shared}/tickets", headers=_as(BOB))
    if read_only:
        assert response.status_code == 403, response.text
        assert "Export drops rows" not in listed.text
    else:
        assert response.status_code == 200, response.text
        assert "Export drops rows" in listed.text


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
    "label_key",
    [
        "product-ok",
        "risk",
        "risk-ok",
        "owner-ok",
        "push-ok",
        "needs-human",
        "kind",
        "approved",
        "approved-docs",
    ],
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


# Ticket update

AGENT_TICKET_UPDATE_PATH = "/v1/assistant/agent/tickets/update"


async def _file_ticket(writes: Writes, project: str, title: str) -> str:
    filed = await writes.client.post(
        AGENT_TICKETS_PATH,
        json={"project": project, "title": title},
        headers=_as(ALICE, writes.otto),
    )
    assert filed.status_code == 200, filed.text
    return filed.json()["id"]


async def test_otto_edits_a_feature_board_ticket(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _file_ticket(writes, project, "Export drops rows")

    response = await writes.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={
            "project": project,
            "ticket_id": ticket,
            "title": "Export drops rows (fixed)",
            "add_labels": [{"key": "area", "value": "export"}],
        },
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 200, response.text
    assert response.json()["board"] == "tickets"
    read = await writes.client.get(f"/v1/projects/{project}/tickets/{ticket}", headers=_as(ALICE))
    assert "Export drops rows (fixed)" in read.text
    assert '"area"' in read.text


async def test_otto_edits_a_factory_ticket_through_factory(writes_factory: Writes) -> None:
    project = await _factory_project(writes_factory.client, writes_factory.db_uri, "Factory board")
    ticket = await _file_ticket(writes_factory, project, "Export drops rows")

    response = await writes_factory.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={"project": project, "ticket_id": ticket, "title": "Export drops rows (fixed)"},
        headers=_as(ALICE, writes_factory.otto),
    )

    assert response.status_code == 200, response.text
    assert response.json()["board"] == "factory"
    read = await writes_factory.client.get(
        f"/v1/projects/{project}/factory/tickets/{ticket}", headers=_as(ALICE)
    )
    assert "Export drops rows (fixed)" in read.text


@pytest.mark.parametrize(("level", "filed"), [(LEVEL_EDIT, True), (LEVEL_READ, False)])
async def test_on_a_shared_factory_project_factorys_level_decides(
    writes_factory: Writes, level: int, filed: bool
) -> None:
    writes = writes_factory
    shared = await _feature_project(writes.client, BOB, "Bob's factory")
    SqlAlchemyFactorySettingsStore(writes.db_uri).update(
        shared, actor_user_id=BOB, changes={"enabled": True}
    )
    project = SqlAlchemyProjectStore(writes.db_uri).get(shared, user_id=BOB)
    assert project is not None
    SqlProjectShareProvider(writes.db_uri).grant(project, ALICE, level, actor=BOB)

    response = await writes.client.post(
        AGENT_TICKETS_PATH, json=_ticket_body(shared), headers=_as(ALICE, writes.otto)
    )

    if filed:
        assert response.status_code == 200, response.text
        assert response.json()["board"] == "factory"
    else:
        assert response.status_code == 403, response.text


@pytest.mark.parametrize("read_only", [False, True])
async def test_a_ticket_in_a_shared_project_is_edited_unless_the_share_is_read_only(
    writes: Writes, read_only: bool
) -> None:
    shared = await _feature_project(writes.client, BOB, "Bob's board")
    filed = await writes.client.post(
        f"/v1/projects/{shared}/tickets", json={"title": "Bob's ticket"}, headers=_as(BOB)
    )
    assert filed.status_code in (200, 201), filed.text
    ticket = filed.json()["id"]
    await _share_with_alice(writes, shared, read_only=read_only)

    response = await writes.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={"project": shared, "ticket_id": ticket, "title": "Changed by Otto"},
        headers=_as(ALICE, writes.otto),
    )

    read = await writes.client.get(f"/v1/projects/{shared}/tickets/{ticket}", headers=_as(BOB))
    if read_only:
        assert response.status_code == 403, response.text
        assert "Changed by Otto" not in read.text
    else:
        assert response.status_code == 200, response.text
        assert "Changed by Otto" in read.text


@pytest.mark.parametrize(
    "label_key", ["product-ok", "risk", "risk-ok", "owner-ok", "push-ok", "needs-human"]
)
async def test_otto_cannot_add_or_remove_a_sign_off_or_needs_human(
    writes: Writes, label_key: str
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _file_ticket(writes, project, "Export drops rows")

    added = await writes.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={"project": project, "ticket_id": ticket, "add_labels": [{"key": label_key}]},
        headers=_as(ALICE, writes.otto),
    )
    removed = await writes.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={"project": project, "ticket_id": ticket, "remove_labels": [label_key]},
        headers=_as(ALICE, writes.otto),
    )

    assert added.status_code == 403, added.text
    assert removed.status_code == 403, removed.text
    assert "Otto can't set" in added.text


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"add_labels": [{"key": "kind"}, {"key": "kind"}]},
        {"add_labels": [{"key": "kind"}], "remove_labels": ["kind"]},
        {"title": "   "},
        {"owner_id": BOB},
        {"comment": "Nudging the ticket"},
    ],
)
async def test_a_contradictory_or_empty_update_is_refused(
    writes: Writes, body: dict[str, Any]
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _file_ticket(writes, project, "Export drops rows")

    response = await writes.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={"project": project, "ticket_id": ticket, **body},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 422, response.text
    read = await writes.client.get(f"/v1/projects/{project}/tickets/{ticket}", headers=_as(ALICE))
    assert "Export drops rows" in read.text


@pytest.mark.parametrize("source", [None, "other"])
async def test_a_person_or_another_session_cannot_edit_through_otto(
    writes: Writes, source: str | None
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _file_ticket(writes, project, "Export drops rows")
    source_id = writes.other if source == "other" else None

    response = await writes.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={"project": project, "ticket_id": ticket, "title": "Changed"},
        headers=_as(ALICE, source_id),
    )

    assert response.status_code == 403


async def test_an_unknown_ticket_is_not_found(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")

    response = await writes.client.post(
        AGENT_TICKET_UPDATE_PATH,
        json={"project": project, "ticket_id": "0" * 32, "title": "Changed"},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 404


# Role session open

AGENT_ROLE_SESSIONS_PATH = "/v1/assistant/agent/role-sessions"


async def _role(client: httpx.AsyncClient, user: str, project: str, name: str) -> str:
    added = await client.post(
        f"/v1/projects/{project}/identities", json={"name": name}, headers=_as(user)
    )
    assert added.status_code == 200, added.text
    return added.json()["id"]


async def test_otto_opens_a_role_session_and_resumes_the_same_one(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    role = await _role(writes.client, ALICE, project, "Product Designer")

    first = await writes.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": project, "identity_id": role},
        headers=_as(ALICE, writes.otto),
    )
    again = await writes.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": project, "identity_id": role},
        headers=_as(ALICE, writes.otto),
    )

    # Creating a role starts its session, so Otto's call resumes that one.
    assert first.status_code == 200, first.text
    assert first.json()["board"] == "tickets"
    assert first.json()["created"] is False
    assert again.status_code == 200, again.text
    assert again.json()["created"] is False
    assert again.json()["session_id"] == first.json()["session_id"]
    assert first.json()["session_id"]


async def test_the_feature_boards_lead_is_not_opened_as_a_role(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")

    response = await writes.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": project, "identity_id": "orchestrator"},
        headers=_as(ALICE, writes.otto),
    )

    # Its Lead starts with the project, so Otto messages that session instead.
    assert response.status_code == 400, response.text
    assert "starts with the project" in response.text
    assert [payload for payload in writes.created if payload.get("identity_id")] == []


async def test_otto_gets_past_the_in_person_rule_for_its_factory_projects_lead(
    writes_factory: Writes,
) -> None:
    project = await _factory_project(writes_factory.client, writes_factory.db_uri, "Factory board")

    response = await writes_factory.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": project, "identity_id": "orchestrator"},
        headers=_as(ALICE, writes_factory.otto),
    )

    # Starting it then needs the Lead's agent, which this fixture's project doesn't set.
    assert response.status_code != 403, response.text
    assert "in person" not in response.text


async def test_a_role_in_a_shared_project_is_not_opened(writes: Writes) -> None:
    shared = await _feature_project(writes.client, BOB, "Bob's board")
    role = await _role(writes.client, BOB, shared, "Product Designer")
    shared_to_alice = await writes.client.post(
        f"/v1/projects/{shared}/shares",
        json={"user_id": ALICE, "role": "manager"},
        headers=_as(BOB),
    )
    assert shared_to_alice.status_code == 200, shared_to_alice.text

    response = await writes.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": shared, "identity_id": role},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 403
    assert "An agent can only change a project its owner owns" in response.text


async def test_an_unknown_role_is_not_found(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")

    response = await writes.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": project, "identity_id": "0" * 32},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 404


@pytest.mark.parametrize("source", [None, "other"])
async def test_a_person_or_another_session_cannot_open_a_role_through_otto(
    writes: Writes, source: str | None
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    role = await _role(writes.client, ALICE, project, "Product Designer")
    source_id = writes.other if source == "other" else None

    response = await writes.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": project, "identity_id": role},
        headers=_as(ALICE, source_id),
    )

    assert response.status_code == 403


async def test_otto_opens_a_role_of_a_factory_project_through_factory(
    writes_factory: Writes,
) -> None:
    project = await _factory_project(writes_factory.client, writes_factory.db_uri, "Factory board")
    # Factory's own Team adds a Factory project's roles; the board's routes refuse it.
    added = await writes_factory.client.post(
        f"/v1/projects/{project}/factory/identities",
        json={"name": "Product Designer"},
        headers=_as(ALICE),
    )
    assert added.status_code == 200, added.text
    role = added.json()["id"]
    # The role already has its one session, so opening it needs no host.
    live = _owned_session(writes_factory, ALICE, "Product Designer")
    writes_factory.app.state.test_conversations.set_conversation_project(live, project)
    writes_factory.app.state.test_conversations.set_labels(
        live, {PROJECT_IDENTITY_LABEL_KEY: role}
    )
    SqlAlchemyProjectIdentityStore(writes_factory.db_uri).set_active_session(project, role, live)

    response = await writes_factory.client.post(
        AGENT_ROLE_SESSIONS_PATH,
        json={"project": project, "identity_id": role},
        headers=_as(ALICE, writes_factory.otto),
    )

    assert response.status_code == 200, response.text
    assert response.json()["board"] == "factory"
    assert response.json()["identity_id"] == role
    assert response.json()["session_id"]


# Session archive

AGENT_ARCHIVE_PATH = "/v1/assistant/agent/sessions/archive"


def _owned_session(writes: Writes, owner: str, title: str) -> str:
    session = writes.app.state.test_conversations.create_conversation(title=title)
    SqlAlchemyPermissionStore(writes.db_uri).grant(owner, session.id, LEVEL_OWNER)
    return session.id


def _archived(writes: Writes, session_id: str) -> bool:
    return bool(writes.app.state.test_conversations.get_conversation(session_id).archived)


async def test_otto_archives_every_listed_session_the_owner_owns(writes: Writes) -> None:
    first = _owned_session(writes, ALICE, "Refund spike")
    second = _owned_session(writes, ALICE, "Export work")

    response = await writes.client.post(
        AGENT_ARCHIVE_PATH,
        json={"session_ids": [first, second]},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 200, response.text
    assert response.json()["archived"] == [first, second]
    assert _archived(writes, first) and _archived(writes, second)


async def test_archive_refuses_otto_s_own_session_and_archives_nothing(writes: Writes) -> None:
    owned = _owned_session(writes, ALICE, "Refund spike")

    response = await writes.client.post(
        AGENT_ARCHIVE_PATH,
        json={"session_ids": [owned, writes.otto]},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 403, response.text
    assert "own session" in response.text
    assert not _archived(writes, owned)
    assert not _archived(writes, writes.otto)


async def test_archive_refuses_a_session_the_owner_does_not_own_and_archives_nothing(
    writes: Writes,
) -> None:
    owned = _owned_session(writes, ALICE, "Refund spike")
    bobs = _owned_session(writes, BOB, "Bob's task")

    response = await writes.client.post(
        AGENT_ARCHIVE_PATH,
        json={"session_ids": [owned, bobs]},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 404, response.text
    assert not _archived(writes, owned)
    assert not _archived(writes, bobs)


async def test_archive_refuses_an_unknown_session(writes: Writes) -> None:
    response = await writes.client.post(
        AGENT_ARCHIVE_PATH,
        json={"session_ids": ["0" * 32]},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "session_ids",
    [[], ["a" * 32] * 2, [f"{index:032x}" for index in range(21)]],
)
async def test_a_bad_archive_list_is_refused(writes: Writes, session_ids: list[str]) -> None:
    response = await writes.client.post(
        AGENT_ARCHIVE_PATH, json={"session_ids": session_ids}, headers=_as(ALICE, writes.otto)
    )

    assert response.status_code == 422, response.text


@pytest.mark.parametrize("source", [None, "other"])
async def test_a_person_or_another_session_cannot_archive_through_otto(
    writes: Writes, source: str | None
) -> None:
    owned = _owned_session(writes, ALICE, "Refund spike")
    source_id = writes.other if source == "other" else None

    response = await writes.client.post(
        AGENT_ARCHIVE_PATH, json={"session_ids": [owned]}, headers=_as(ALICE, source_id)
    )

    assert response.status_code == 403
    assert not _archived(writes, owned)


# Sign-offs, approval prompts and mandate proposals: the person's own decisions, made by Otto

AGENT_SIGN_OFF_PATH = "/v1/assistant/agent/sign-offs"
AGENT_PROMPT_ANSWER_PATH = "/v1/assistant/agent/prompts/answer"
AGENT_MANDATE_PATH = "/v1/assistant/agent/mandate-proposals"
SHA = "0123456789abcdef0123456789abcdef01234567"


def _project_session(writes: Writes, project: str | None, **fields: Any) -> str:
    """A session Alice owns, bound to the runner: a project's worker, or a plain chat."""
    session = writes.app.state.test_conversations.create_conversation(
        title="Worker", project_id=project, **fields
    ).id
    SqlAlchemyPermissionStore(writes.db_uri).grant(ALICE, session, LEVEL_OWNER)
    _bind_runner(writes.app, session)
    return session


async def _person_ticket(
    writes: Writes, user: str, project: str, labels: list[dict[str, Any]]
) -> str:
    filed = await writes.client.post(
        f"/v1/projects/{project}/tickets",
        json={"title": "Ship the export fix", "labels": labels},
        headers=_as(user),
    )
    assert filed.status_code == 201, filed.text
    return filed.json()["id"]


async def _label_keys(writes: Writes, project: str, ticket: str) -> set[str]:
    read = await writes.client.get(f"/v1/projects/{project}/tickets/{ticket}", headers=_as(ALICE))
    assert read.status_code == 200, read.text
    return {label["key"] for label in read.json()["labels"]}


async def test_otto_gives_and_withdraws_its_owners_sign_off_and_answers_their_ask(
    writes: Writes,
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _person_ticket(writes, ALICE, project, [{"key": "risk", "value": "auth"}])
    worker = _project_session(writes, project)
    asked = await writes.client.patch(
        f"/v1/projects/{project}/tickets/{ticket}",
        json={"add_labels": [{"key": "needs-human", "value": "risk-ok?"}], "comment": "risk-ok?"},
        headers=_as(ALICE, worker),
    )
    assert asked.status_code == 200, asked.text

    given = await writes.client.post(
        AGENT_SIGN_OFF_PATH,
        json={"project": project, "ticket_id": ticket, "label": "risk-ok"},
        headers=_as(ALICE, writes.otto),
    )

    assert given.status_code == 200, given.text
    assert given.json()["board"] == "tickets"
    assert await _label_keys(writes, project, ticket) == {"risk", "risk-ok"}
    events = (
        await writes.client.get(
            f"/v1/projects/{project}/tickets/{ticket}/events", headers=_as(ALICE)
        )
    ).json()["data"]
    signed = next(event for event in events if "sign_off" in event["payload"])
    assert signed["session_id"] == writes.otto
    assert signed["payload"]["sign_off"] == {
        "labels": ["risk-ok"],
        "client": "assistant",
        "surface": "otto",
    }
    assert signed["payload"]["gate_labels_added"] == ["risk-ok"]
    audit = await writes.client.get(
        f"/v1/projects/{project}/tickets/sign-offs", headers=_as(ALICE)
    )
    assert audit.json()["counts"]["assistant"] == 1, audit.text

    withdrawn = await writes.client.post(
        AGENT_SIGN_OFF_PATH,
        json={"project": project, "ticket_id": ticket, "label": "risk-ok", "withdraw": True},
        headers=_as(ALICE, writes.otto),
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert await _label_keys(writes, project, ticket) == {"risk"}


@pytest.mark.parametrize(
    ("share", "allowed"),
    [
        # A member gives only what any editor can.
        ("member", {"push-ok"}),
        # A product approver also gives product-ok and risk-ok; owner-ok stays the owner's.
        ("approver", {"push-ok", "product-ok", "risk-ok"}),
        ("read_only", set()),
    ],
)
async def test_on_a_shared_project_otto_gives_only_the_sign_offs_its_owner_could(
    writes: Writes, share: str, allowed: set[str]
) -> None:
    shared = await _feature_project(writes.client, BOB, "Bob's board")
    await _share_with_alice(writes, shared, read_only=share == "read_only")
    if share == "approver":
        configured = await writes.client.patch(
            f"{PROJECTS_PATH}/{shared}",
            json={"config": {"product_approvers": [ALICE]}},
            headers=_as(BOB),
        )
        assert configured.status_code == 200, configured.text
    ticket = await _person_ticket(writes, BOB, shared, [])

    for label in ("push-ok", "product-ok", "risk-ok", "owner-ok"):
        response = await writes.client.post(
            AGENT_SIGN_OFF_PATH,
            json={
                "project": shared,
                "ticket_id": ticket,
                "label": label,
                **({"value": SHA} if label == "owner-ok" else {}),
            },
            headers=_as(ALICE, writes.otto),
        )
        assert response.status_code == (200 if label in allowed else 403), (label, response.text)

    read = await writes.client.get(f"/v1/projects/{shared}/tickets/{ticket}", headers=_as(BOB))
    assert {label["key"] for label in read.json()["labels"]} == allowed


async def test_a_sign_off_on_a_project_its_owner_cannot_see_is_not_found(writes: Writes) -> None:
    hidden = await _feature_project(writes.client, BOB, "Bob's private board")
    ticket = await _person_ticket(writes, BOB, hidden, [])

    response = await writes.client.post(
        AGENT_SIGN_OFF_PATH,
        json={"project": hidden, "ticket_id": ticket, "label": "push-ok"},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"label": "approved", "value": SHA},
        {"label": "kind", "value": "fix"},
        {"label": "needs-human", "value": "x"},
        {"label": "owner-ok"},
        {"label": "risk-ok", "withdraw": True, "value": "x"},
    ],
)
async def test_approved_and_other_labels_are_never_otto_s_sign_offs(
    writes: Writes, body: dict[str, Any]
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _person_ticket(writes, ALICE, project, [])

    response = await writes.client.post(
        AGENT_SIGN_OFF_PATH,
        json={"project": project, "ticket_id": ticket, **body},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 422, response.text
    assert await _label_keys(writes, project, ticket) == set()


@pytest.mark.parametrize("caller", ["person", "chat", "worker"])
async def test_no_other_agent_gives_a_sign_off(writes: Writes, caller: str) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _person_ticket(writes, ALICE, project, [{"key": "risk", "value": "auth"}])
    source = {"person": None, "chat": writes.other, "worker": _project_session(writes, project)}

    through_otto = await writes.client.post(
        AGENT_SIGN_OFF_PATH,
        json={"project": project, "ticket_id": ticket, "label": "risk-ok"},
        headers=_as(ALICE, source[caller]),
    )

    assert through_otto.status_code == 403, through_otto.text
    if caller == "worker":
        # On the board's own route, the project's agents stay refused as before.
        direct = await writes.client.patch(
            f"/v1/projects/{project}/tickets/{ticket}",
            json={"add_labels": [{"key": "risk-ok"}]},
            headers=_as(ALICE, source[caller]),
        )
        assert direct.status_code == 403, direct.text
        assert "Only a person can set" in direct.text
    assert await _label_keys(writes, project, ticket) == {"risk"}


async def test_otto_signs_off_only_through_its_own_route(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    ticket = await _person_ticket(writes, ALICE, project, [{"key": "risk", "value": "auth"}])

    direct = await writes.client.patch(
        f"/v1/projects/{project}/tickets/{ticket}",
        json={"add_labels": [{"key": "risk-ok"}]},
        headers=_as(ALICE, writes.otto),
    )

    assert direct.status_code == 403, direct.text
    assert await _label_keys(writes, project, ticket) == {"risk"}


@pytest.mark.parametrize(("level", "status"), [(LEVEL_MANAGE, 200), (LEVEL_EDIT, 403)])
async def test_on_a_factory_board_otto_signs_off_at_its_owners_level(
    writes_factory: Writes, level: int, status: int
) -> None:
    writes = writes_factory
    owned = await _factory_project(writes.client, writes.db_uri, "Alice's factory")
    shared = await _feature_project(writes.client, BOB, "Bob's factory")
    SqlAlchemyFactorySettingsStore(writes.db_uri).update(
        shared, actor_user_id=BOB, changes={"enabled": True}
    )
    project = SqlAlchemyProjectStore(writes.db_uri).get(shared, user_id=BOB)
    assert project is not None
    SqlProjectShareProvider(writes.db_uri).grant(project, ALICE, level, actor=BOB)

    for project_id, expected in ((owned, 200), (shared, status)):
        filed = await writes.client.post(
            f"/v1/projects/{project_id}/factory/tickets",
            json={"title": "Ship it", "labels": [{"key": "risk", "value": "auth"}]},
            headers=_as(ALICE),
        )
        assert filed.status_code in (200, 201), filed.text
        ticket = filed.json()["id"]
        response = await writes.client.post(
            AGENT_SIGN_OFF_PATH,
            json={"project": project_id, "ticket_id": ticket, "label": "risk-ok"},
            headers=_as(ALICE, writes.otto),
        )
        assert response.status_code == expected, response.text
        read = await writes.client.get(
            f"/v1/projects/{project_id}/factory/tickets/{ticket}", headers=_as(ALICE)
        )
        keys = {label["key"] for label in read.json()["labels"]}
        assert ("risk-ok" in keys) is (expected == 200)


def _pending_prompt(session_id: str, elicitation_id: str, **params: Any) -> None:
    pending_elicitations.record_publish(
        session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": {"message": "Run git push?", **params},
        },
    )


@pytest.fixture
def forwarded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The verdicts sent on to a session's runner, which these tests don't run."""
    sent: list[dict[str, Any]] = []

    async def forward(session_id: str, data: dict[str, Any], *_: Any, **__: Any) -> None:
        sent.append({"session_id": session_id, **data})

    monkeypatch.setattr(orchestration, "_forward_approval_to_runner", forward)
    return sent


class _RecordedStream:
    """The session stream, keeping a copy of each event published on it."""

    def __init__(self, stream: Any) -> None:
        self.stream = stream
        self.published: list[tuple[str, dict[str, Any]]] = []

    def publish(self, session_id: str, event: dict[str, Any]) -> Any:
        self.published.append((session_id, event))
        return self.stream.publish(session_id, event)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


@pytest.mark.parametrize("answer", ["accept", "decline"])
async def test_otto_answers_an_approval_prompt_in_a_session_its_owner_owns(
    writes: Writes,
    forwarded: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    elicitation = f"elicit_{answer}"
    _pending_prompt(writes.other, elicitation)
    stream = _RecordedStream(session_helpers.session_stream)
    monkeypatch.setattr(session_helpers, "session_stream", stream)

    response = await writes.client.post(
        AGENT_PROMPT_ANSWER_PATH,
        json={"session_id": writes.other, "elicitation_id": elicitation, "answer": answer},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == 200, response.text
    assert response.json()["answered_by"] == "assistant"
    resolved = [
        event
        for session_id, event in stream.published
        if session_id == writes.other and event["type"] == "response.elicitation_resolved"
    ]
    assert resolved == [
        {
            "type": "response.elicitation_resolved",
            "elicitation_id": elicitation,
            "action": answer,
            "answered_by": "assistant",
        }
    ]
    assert pending_elicitations.lookup(elicitation, conversation_id=writes.other) is None
    assert forwarded == [
        {"session_id": writes.other, "elicitation_id": elicitation, "action": answer}
    ]


@pytest.mark.parametrize("target", ["otto", "sub_agent", "shared", "unknown"])
async def test_otto_never_answers_its_own_its_sub_agents_or_a_shared_sessions_prompt(
    writes: Writes, forwarded: list[dict[str, Any]], target: str
) -> None:
    sessions = {
        "otto": writes.otto,
        "sub_agent": _project_session(writes, None, parent_conversation_id=writes.otto),
        "unknown": "0" * 32,
    }
    if target == "shared":
        bobs = writes.app.state.test_conversations.create_conversation(title="Bob's chat").id
        permissions = SqlAlchemyPermissionStore(writes.db_uri)
        permissions.grant(BOB, bobs, LEVEL_OWNER)
        permissions.grant(ALICE, bobs, LEVEL_EDIT)
        sessions["shared"] = bobs
    session_id = sessions[target]
    _pending_prompt(session_id, f"elicit_{target}")

    response = await writes.client.post(
        AGENT_PROMPT_ANSWER_PATH,
        json={"session_id": session_id, "elicitation_id": f"elicit_{target}", "answer": "accept"},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == (403 if target in ("otto", "sub_agent") else 404), response.text
    assert pending_elicitations.lookup(f"elicit_{target}", conversation_id=session_id) is not None
    assert forwarded == []


async def test_a_question_or_a_prompt_that_is_not_pending_is_left_to_the_person(
    writes: Writes, forwarded: list[dict[str, Any]]
) -> None:
    _pending_prompt(
        writes.other, "elicit_question", ask_user_question={"questions": [{"question": "Why?"}]}
    )

    asked = await writes.client.post(
        AGENT_PROMPT_ANSWER_PATH,
        json={"session_id": writes.other, "elicitation_id": "elicit_question", "answer": "accept"},
        headers=_as(ALICE, writes.otto),
    )
    gone = await writes.client.post(
        AGENT_PROMPT_ANSWER_PATH,
        json={"session_id": writes.other, "elicitation_id": "elicit_gone", "answer": "accept"},
        headers=_as(ALICE, writes.otto),
    )
    remembered = await writes.client.post(
        AGENT_PROMPT_ANSWER_PATH,
        json={
            "session_id": writes.other,
            "elicitation_id": "elicit_question",
            "answer": "accept",
            "content": {"remember": True},
        },
        headers=_as(ALICE, writes.otto),
    )

    assert asked.status_code == 403, asked.text
    assert gone.status_code == 404, gone.text
    assert remembered.status_code == 422, remembered.text
    assert forwarded == []


@pytest.mark.parametrize("caller", ["person", "chat"])
async def test_no_other_agent_answers_an_approval_prompt(
    writes: Writes, forwarded: list[dict[str, Any]], caller: str
) -> None:
    target = _project_session(writes, None)
    _pending_prompt(target, "elicit_x")
    source = writes.other if caller == "chat" else None

    through_otto = await writes.client.post(
        AGENT_PROMPT_ANSWER_PATH,
        json={"session_id": target, "elicitation_id": "elicit_x", "answer": "accept"},
        headers=_as(ALICE, source),
    )

    assert through_otto.status_code == 403, through_otto.text
    # The person's own route still refuses every agent, Otto included.
    for agent in (writes.other, writes.otto):
        direct = await writes.client.post(
            f"/v1/sessions/{target}/elicitations/elicit_x/resolve",
            json={"action": "accept"},
            headers=_as(ALICE, agent),
        )
        assert direct.status_code == 403, direct.text
    assert pending_elicitations.lookup("elicit_x", conversation_id=target) is not None
    assert forwarded == []


async def _proposal(writes: Writes, user: str, project: str, text: str) -> str:
    proposed = await writes.client.post(
        f"{PROJECTS_PATH}/{project}/mandate/proposals", json={"text": text}, headers=_as(user)
    )
    assert proposed.status_code == 200, proposed.text
    return proposed.json()["proposal"]["id"]


async def test_otto_reads_accepts_and_dismisses_mandate_proposals_in_an_owned_project(
    writes: Writes,
) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    keep = await _proposal(writes, ALICE, project, "Run the UI tests before review.")
    drop = await _proposal(writes, ALICE, project, "Skip the UI tests.")

    view = await writes.client.get(
        "/v1/assistant/agent/project",
        params={"project": project, "view": "mandate"},
        headers=_as(ALICE, writes.otto),
    )
    assert view.status_code == 200, view.text
    assert keep in view.json()["content"] and drop in view.json()["content"]

    accepted = await writes.client.post(
        AGENT_MANDATE_PATH,
        json={"project": project, "proposal_id": keep, "accept": True},
        headers=_as(ALICE, writes.otto),
    )
    dismissed = await writes.client.post(
        AGENT_MANDATE_PATH,
        json={"project": project, "proposal_id": drop, "accept": False},
        headers=_as(ALICE, writes.otto),
    )

    assert accepted.status_code == 200, accepted.text
    assert dismissed.status_code == 200, dismissed.text
    stored = SqlAlchemyProjectStore(writes.db_uri).get(project, user_id=ALICE)
    assert stored is not None
    assert "Run the UI tests before review." in (stored.mandate or "")
    assert "Skip the UI tests." not in (stored.mandate or "")
    assert stored.mandate_proposals == []


async def test_otto_leaves_a_factory_projects_mandate_to_factory(writes: Writes) -> None:
    project = await _feature_project(writes.client, ALICE, "Factory board")
    earlier = await _proposal(writes, ALICE, project, "Run the UI tests before review.")
    SqlAlchemyFactorySettingsStore(writes.db_uri).update(
        project, actor_user_id=ALICE, changes={"enabled": True, "mandate": "Ship small."}
    )

    view = await writes.client.get(
        "/v1/assistant/agent/project",
        params={"project": project, "view": "mandate"},
        headers=_as(ALICE, writes.otto),
    )
    accepted = await writes.client.post(
        AGENT_MANDATE_PATH,
        json={"project": project, "proposal_id": earlier, "accept": True},
        headers=_as(ALICE, writes.otto),
    )

    assert view.status_code == 200, view.text
    assert "Ship small." in view.json()["content"] and earlier not in view.json()["content"]
    assert accepted.status_code == 409, accepted.text
    stored = SqlAlchemyProjectStore(writes.db_uri).get(project, user_id=ALICE)
    assert stored is not None and stored.mandate is None


@pytest.mark.parametrize("share", ["member", "approver", "hidden"])
async def test_otto_leaves_a_shared_projects_mandate_to_its_owner(
    writes: Writes, share: str
) -> None:
    shared = await _feature_project(writes.client, BOB, "Bob's board")
    if share != "hidden":
        await _share_with_alice(writes, shared, read_only=False)
    if share == "approver":
        configured = await writes.client.patch(
            f"{PROJECTS_PATH}/{shared}",
            json={"config": {"product_approvers": [ALICE]}},
            headers=_as(BOB),
        )
        assert configured.status_code == 200, configured.text
    proposal = await _proposal(writes, BOB, shared, "Run the UI tests before review.")

    response = await writes.client.post(
        AGENT_MANDATE_PATH,
        json={"project": shared, "proposal_id": proposal, "accept": True},
        headers=_as(ALICE, writes.otto),
    )

    assert response.status_code == (404 if share == "hidden" else 403), response.text
    stored = SqlAlchemyProjectStore(writes.db_uri).get(shared, user_id=BOB)
    assert stored is not None and [entry.id for entry in stored.mandate_proposals] == [proposal]


@pytest.mark.parametrize("caller", ["person", "chat", "worker", "otto"])
async def test_no_other_agent_accepts_a_mandate_proposal(writes: Writes, caller: str) -> None:
    project = await _feature_project(writes.client, ALICE, "Feature board")
    proposal = await _proposal(writes, ALICE, project, "Run the UI tests before review.")
    source = {
        "person": None,
        "chat": writes.other,
        "worker": _project_session(writes, project),
        "otto": writes.otto,
    }[caller]

    if caller != "otto":
        through_otto = await writes.client.post(
            AGENT_MANDATE_PATH,
            json={"project": project, "proposal_id": proposal, "accept": True},
            headers=_as(ALICE, source),
        )
        assert through_otto.status_code == 403, through_otto.text
    if caller != "person":
        # The person's own route still refuses every agent, Otto included.
        direct = await writes.client.post(
            f"{PROJECTS_PATH}/{project}/mandate/proposals/{proposal}/accept",
            headers=_as(ALICE, source),
        )
        assert direct.status_code == 403, direct.text
    stored = SqlAlchemyProjectStore(writes.db_uri).get(project, user_id=ALICE)
    assert stored is not None and [entry.id for entry in stored.mandate_proposals] == [proposal]


# Session permission modes: the person's own switch, made by Otto

AGENT_SESSION_MODE_PATH = "/v1/assistant/agent/sessions/permission-mode"
CLAUDE_WRAPPER = {"omnigent.wrapper": "claude-code-native-ui"}


def _native_session(writes: Writes, *, owner: str = ALICE, **fields: Any) -> str:
    """A Claude Code session *owner* owns, with no runner unless a test stands one in."""
    labels = {**CLAUDE_WRAPPER, **fields.pop("labels", {})}
    session = writes.app.state.test_conversations.create_conversation(
        title="Role", labels=labels, **fields
    ).id
    SqlAlchemyPermissionStore(writes.db_uri).grant(owner, session, LEVEL_OWNER)
    return session


def _launch_args(writes: Writes, session_id: str) -> list[str] | None:
    session = writes.app.state.test_conversations.get_conversation(session_id)
    assert session is not None
    return session.terminal_launch_args


async def _set_mode(writes: Writes, session_id: str, mode: str, source: str | None = None) -> Any:
    return await writes.client.post(
        AGENT_SESSION_MODE_PATH,
        json={"session_id": session_id, "mode": mode},
        headers=_as(ALICE, writes.otto if source is None else source),
    )


async def test_otto_switches_a_running_session_through_the_owners_own_switch(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import assistant_person_actions
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult
    from omnigent.server.routes.sessions import routes_core

    # A bound agent, as every running session has; the wrapper label names the harness.
    otto = writes.app.state.test_conversations.get_conversation(writes.otto)
    assert otto is not None
    session = _native_session(writes, agent_id=otto.agent_id)
    forwarded: list[dict[str, Any]] = []

    async def running(*_: Any, **__: Any) -> object:
        return object()

    async def forward(session_id: str, _router: Any, event: dict[str, Any], **_: Any) -> Any:
        forwarded.append({"session_id": session_id, **event})
        return _RunnerForwardResult(200, json.dumps({"permission_mode": event["permission_mode"]}))

    monkeypatch.setattr(assistant_person_actions, "_get_runner_client", running)
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)

    response = await _set_mode(writes, session, "auto")

    assert response.status_code == 200, response.text
    assert response.json()["applied"] == "now"
    assert forwarded == [
        {"session_id": session, "type": "permission_mode_change", "permission_mode": "auto"}
    ]
    assert _launch_args(writes, session) == ["--permission-mode", "auto"]


@pytest.mark.parametrize("role", [False, True])
async def test_a_stopped_session_starts_in_the_mode_otto_set(writes: Writes, role: bool) -> None:
    labels = {"omnigent.project_identity_id": "a" * 32} if role else {}
    session = _native_session(
        writes, labels=labels, terminal_launch_args=None if role else ["--model", "opus"]
    )

    response = await _set_mode(writes, session, "auto")

    assert response.status_code == 200, response.text
    assert response.json()["applied"] == "next_launch"
    expected = (
        ["--permission-mode", "auto"] if role else ["--model", "opus", "--permission-mode", "auto"]
    )
    assert _launch_args(writes, session) == expected


async def test_otto_puts_a_role_without_factory_in_auto_and_keeps_its_model(
    writes: Writes,
) -> None:
    # Without Factory a role keeps the board's rule: its model stays, Auto keeps approval.
    project = await _feature_project(writes.client, ALICE, "Feature board")
    session = _native_session(
        writes,
        labels={"omnigent.project_identity_id": "a" * 32},
        terminal_launch_args=["--model", "opus"],
    )
    writes.app.state.test_conversations.set_conversation_project(session, project)

    response = await _set_mode(writes, session, "auto")

    assert response.status_code == 200, response.text
    assert response.json()["applied"] == "next_launch"
    assert _launch_args(writes, session) == ["--model", "opus", "--permission-mode", "auto"]


@pytest.mark.parametrize(
    ("target", "status"),
    [
        ("otto", 403),
        ("sub_agent", 403),
        ("side_chat", 403),
        ("skipping_mode", 403),
        ("bobs_session", 404),
        ("no_mode", 400),
        ("stopped_codex", 503),
    ],
)
async def test_otto_leaves_its_own_sessions_and_skipping_modes_to_the_person(
    writes: Writes, target: str, status: int
) -> None:
    mode = "bypassPermissions" if target == "skipping_mode" else "auto"
    sessions = {
        "otto": lambda: writes.otto,
        "sub_agent": lambda: _native_session(writes, parent_conversation_id=writes.otto),
        "side_chat": lambda: _native_session(
            writes,
            labels={"omnigent.side_chat": "1", "omnigent.side_chat.source_id": writes.otto},
        ),
        "skipping_mode": lambda: _native_session(writes),
        "bobs_session": lambda: _native_session(writes, owner=BOB),
        "no_mode": lambda: writes.other,
        "stopped_codex": lambda: _native_session(
            writes, labels={"omnigent.wrapper": "codex-native-ui"}
        ),
    }
    session = sessions[target]()
    before = _launch_args(writes, session)

    response = await _set_mode(writes, session, mode)

    assert response.status_code == status, response.text
    assert _launch_args(writes, session) == before


@pytest.mark.parametrize("caller", ["person", "chat"])
async def test_no_other_caller_switches_a_session_through_otto(
    writes: Writes, caller: str
) -> None:
    session = _native_session(writes)

    response = await writes.client.post(
        AGENT_SESSION_MODE_PATH,
        json={"session_id": session, "mode": "auto"},
        headers=_as(ALICE, writes.other if caller == "chat" else None),
    )

    assert response.status_code == 403, response.text
    assert _launch_args(writes, session) is None
