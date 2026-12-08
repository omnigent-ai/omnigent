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
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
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
    role = await _role(writes_factory.client, ALICE, project, "Product Designer")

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
