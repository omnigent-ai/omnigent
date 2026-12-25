"""Regression tests: sessions shared into a project stay on "Shared with me".

Projects are a "My sessions"-only sidebar surface — filing a session into a
project is owner-only. When someone shares a session that happens to carry a
project id, the recipient should see it under "Shared with me", NOT as one
of their own project folders under "My sessions".

The sidebar builds project folders from two owner-scoped server surfaces:

- ``GET /v1/sessions/projects`` — the folder *names*, and
- ``GET /v1/sessions?project=<name>`` — the sessions *inside* a folder.

Both must filter by ownership (an ``owner``-level grant), not mere access, or
a shared session leaks into the recipient's "My sessions" project view. These
tests drive the real routes against file-backed SQLite stores with header auth.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

ALICE = "alice@example.com"
BOB = "bob@example.com"


def _multi_user_app(db_uri: str) -> FastAPI:
    """Build a header-auth app mounting the sessions router at ``/v1``."""
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(
        create_sessions_router(
            conversation_store=SqlAlchemyConversationStore(db_uri),
            agent_store=SqlAlchemyAgentStore(db_uri),
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=SqlAlchemyPermissionStore(db_uri),
            project_store=SqlAlchemyProjectStore(db_uri),
        ),
        prefix="/v1",
    )
    return app


def _seed_shared_project_session(db_uri: str) -> str:
    """Seed a session owned by Bob, filed under a project, and read-shared to
    Alice. Returns the session id."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    if agent_store.get("087b7cb7ac30abf4debfaa578d052ec6") is None:
        agent_store.create(
            agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            name="test-agent",
            bundle_location="087b7cb7ac30abf4debfaa578d052ec6/bundle",
        )
    conv = conv_store.create_conversation(
        title="Bob's session", agent_id="087b7cb7ac30abf4debfaa578d052ec6"
    )
    project = SqlAlchemyProjectStore(db_uri).create("b" * 32, "Bob Project", BOB)
    conv_store.set_conversation_project(conv.id, project.id)
    for user in (ALICE, BOB):
        perms.ensure_user(user)
    perms.grant(BOB, conv.id, LEVEL_OWNER)
    perms.grant(ALICE, conv.id, LEVEL_READ)
    return conv.id


@pytest.mark.parametrize("factory_configured", [False, True])
def test_shared_project_not_listed_as_recipients_own_project(
    db_uri: str, factory_configured: bool
) -> None:
    """A project whose only member is a session shared TO Alice (owned by Bob)
    must not appear in Alice's project list — folders are her own sessions."""
    _seed_shared_project_session(db_uri)
    if factory_configured:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            "b" * 32, actor_user_id=BOB, changes={"enabled": True}
        )
    app = _multi_user_app(db_uri)

    # Bob owns the project row, so it appears in his folders.
    bob = TestClient(app).get("/v1/sessions/projects", headers={"X-Forwarded-Email": BOB})
    assert bob.status_code == 200
    assert bob.json() == [
        {
            "id": "b" * 32,
            "name": "Bob Project",
            "icon": None,
            "muted": False,
            "factory_enabled": factory_configured,
        }
    ]

    # Alice can access the session, but doesn't own it — no folder for her.
    alice = TestClient(app).get("/v1/sessions/projects", headers={"X-Forwarded-Email": ALICE})
    assert alice.status_code == 200
    assert alice.json() == []


def test_shared_session_excluded_from_recipients_project_folder(db_uri: str) -> None:
    """Fetching a project folder's sessions (``?project=``) as Alice excludes a
    session merely shared with her — it belongs on "Shared with me"."""
    conv_id = _seed_shared_project_session(db_uri)
    app = _multi_user_app(db_uri)

    # Bob's folder holds the session.
    bob = TestClient(app).get(
        "/v1/sessions?project=Bob%20Project", headers={"X-Forwarded-Email": BOB}
    )
    assert bob.status_code == 200
    assert [s["id"] for s in bob.json()["data"]] == [conv_id]

    # Alice's same-named folder is empty — the shared session isn't hers to file.
    alice = TestClient(app).get(
        "/v1/sessions?project=Bob%20Project", headers={"X-Forwarded-Email": ALICE}
    )
    assert alice.status_code == 200
    assert alice.json()["data"] == []


def test_shared_session_still_visible_in_flat_list(db_uri: str) -> None:
    """The fix is scoped to project surfaces: the shared session still shows up
    in Alice's unfiltered session list, where the "Shared with me" tab reads it
    (the frontend splits owned vs. shared by permission_level there)."""
    conv_id = _seed_shared_project_session(db_uri)
    app = _multi_user_app(db_uri)

    resp = TestClient(app).get("/v1/sessions", headers={"X-Forwarded-Email": ALICE})
    assert resp.status_code == 200
    items = {s["id"]: s for s in resp.json()["data"]}
    assert conv_id in items
    # A direct READ grant with no project access; the frontend files it under "Shared with me".
    assert items[conv_id]["permission_level"] == LEVEL_READ


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"visibility": "mine", "project": "Bob Project"}, {"owned_active"}),
        (
            {"visibility": "archived", "include_archived": "true"},
            {"owned_archived", "owned_archived_first_class", "shared_archived"},
        ),
        (
            {"visibility": "all", "include_archived": "true", "project": "Bob Project"},
            {"owned_active", "owned_archived", "owned_archived_first_class"},
        ),
        (
            {"visibility": "archived", "project": "Bob Project"},
            {"owned_archived", "owned_archived_first_class"},
        ),
        ({"visibility": "all"}, {"owned_active", "shared_active"}),
        ({"visibility": "mine"}, {"owned_active"}),
        # Agents list their own archived workers through sys_session_list.
        (
            {"visibility": "mine", "include_archived": "true"},
            {"owned_active", "owned_archived", "owned_archived_first_class"},
        ),
        (
            {"visibility": "shared", "include_archived": "true"},
            {"shared_active", "shared_archived"},
        ),
    ],
)
def test_client_scopes_preserve_owned_projects_and_shared_archives(
    db_uri: str, params: dict[str, str], expected: set[str]
) -> None:
    """Archive lists retain shared rows; ownership scopes hold with or without archives."""
    ids = {"shared_active": _seed_shared_project_session(db_uri)}
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Bob Project", ALICE)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    shared = conv_store.get_conversation(ids["shared_active"])
    assert shared is not None
    for name, owner, archived in [
        ("owned_active", ALICE, False),
        ("owned_archived", ALICE, True),
        ("shared_archived", BOB, True),
    ]:
        conv = conv_store.create_conversation(title=name, agent_id=shared.agent_id)
        conv_store.set_conversation_project(conv.id, project.id if owner == ALICE else "b" * 32)
        perms.grant(owner, conv.id, LEVEL_OWNER)
        if owner != ALICE:
            perms.grant(ALICE, conv.id, LEVEL_READ)
        if archived:
            conv_store.update_conversation(conv.id, archived=True)
        ids[name] = conv.id

    first_class = conv_store.create_conversation(
        title="owned_archived_first_class", agent_id=shared.agent_id, project_id=project.id
    )
    perms.grant(ALICE, first_class.id, LEVEL_OWNER)
    conv_store.update_conversation(first_class.id, archived=True)
    ids["owned_archived_first_class"] = first_class.id

    with TestClient(_multi_user_app(db_uri)) as client:
        response = client.get("/v1/sessions", params=params, headers={"X-Forwarded-Email": ALICE})
    assert response.status_code == 200
    assert {row["id"] for row in response.json()["data"]} == {ids[name] for name in expected}
