"""Sessions started as a Factory project identity: its overrides, label and binding."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.session_overlay import identity_create_fields
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
PROJECT_AGENT_ID = "187b7cb7ac30abf4debfaa578d052ec6"
IDENTITY_AGENT_ID = "287b7cb7ac30abf4debfaa578d052ec6"
HEADERS = {"X-Forwarded-Email": ALICE}


@pytest_asyncio.fixture
async def client_for(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    clients: list[httpx.AsyncClient] = []

    def make(features: str) -> httpx.AsyncClient:
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        agents = SqlAlchemyAgentStore(db_uri)
        for agent_id, name in (
            (PROJECT_AGENT_ID, "project-agent"),
            (IDENTITY_AGENT_ID, "role-agent"),
        ):
            if agents.get(agent_id) is None:
                agents.create(agent_id, name, f"{agent_id}/bundle")
        app: FastAPI = create_app(
            agent_store=agents,
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=artifacts,
            agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
            permission_store=SqlAlchemyPermissionStore(db_uri),
            project_store=SqlAlchemyProjectStore(db_uri),
            auth_provider=UnifiedAuthProvider(source="header"),
            feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        clients.append(client)
        return client

    yield make
    for client in clients:
        await client.aclose()


async def _project_with_identity(
    client: httpx.AsyncClient, db_uri: str, *, factory_on: bool
) -> tuple[str, str]:
    response = await client.post(
        "/v1/projects",
        json={"name": "Board", "config": {"agent_id": PROJECT_AGENT_ID, "workspace": "/work/p"}},
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    project_id = response.json()["id"]
    if factory_on:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": True}
        )
    identity = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id,
        actor_user_id=ALICE,
        name="Reviewer",
        session_overrides={"agent_id": IDENTITY_AGENT_ID, "workspace": "/work/reviewer"},
    )
    return project_id, identity.id


def _capture(db_uri: str) -> tuple[list[str], Any]:
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    return statements, lambda: sa.event.remove(engine, "before_cursor_execute", record)


async def test_a_session_started_as_an_identity_takes_its_overrides_label_and_binding(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)

    response = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": identity_id},
        headers=HEADERS,
    )
    assert response.status_code == 201, response.text
    session = response.json()
    # The identity's overrides beat the project's defaults.
    assert (session["agent_id"], session["workspace"]) == (IDENTITY_AGENT_ID, "/work/reviewer")
    assert session["labels"][PROJECT_IDENTITY_LABEL_KEY] == identity_id
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == session["id"]

    # What the request sets itself still wins.
    explicit = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": identity_id,
            "workspace": "/work/mine",
        },
        headers=HEADERS,
    )
    assert explicit.status_code == 201, explicit.text
    assert (explicit.json()["agent_id"], explicit.json()["workspace"]) == (
        IDENTITY_AGENT_ID,
        "/work/mine",
    )
    missing = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": "0" * 31 + "2"},
        headers=HEADERS,
    )
    assert missing.status_code == 404


async def test_with_the_flag_off_the_identity_is_ignored_without_a_factory_query(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    statements, stop = _capture(db_uri)
    try:
        response = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "project_identity_id": identity_id},
            headers=HEADERS,
        )
    finally:
        stop()
    assert response.status_code == 201, response.text
    session = response.json()
    # Exactly as before: the project's defaults apply, and nothing marks the session.
    assert (session["agent_id"], session["workspace"]) == (PROJECT_AGENT_ID, "/work/p")
    assert PROJECT_IDENTITY_LABEL_KEY not in session["labels"]
    assert not [s for s in statements if "project_identities" in s]
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None


async def test_a_project_without_factory_refuses_an_identity_session_without_a_factory_query(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=False)
    statements, stop = _capture(db_uri)
    try:
        response = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "project_identity_id": identity_id},
            headers=HEADERS,
        )
    finally:
        stop()
    assert response.status_code == 400
    assert not [s for s in statements if "project_identities" in s]
    # An ordinary session in that project is unaffected.
    plain = await client.post("/v1/sessions", json={"project_id": project_id}, headers=HEADERS)
    assert plain.status_code == 201, plain.text


async def test_clients_cant_set_the_identity_label(client_for: Any, db_uri: str) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    seeded = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "labels": {PROJECT_IDENTITY_LABEL_KEY: identity_id}},
        headers=HEADERS,
    )
    assert seeded.status_code == 400
    created = await client.post("/v1/sessions", json={"project_id": project_id}, headers=HEADERS)
    assert created.status_code == 201, created.text
    patched = await client.patch(
        f"/v1/sessions/{created.json()['id']}",
        json={"labels": {PROJECT_IDENTITY_LABEL_KEY: identity_id}},
        headers=HEADERS,
    )
    assert patched.status_code == 400


@pytest.mark.parametrize(
    ("overrides", "explicit", "expected"),
    [
        (
            {"model": "m1", "effort": "high"},
            set(),
            {"model_override": "m1", "reasoning_effort": "high"},
        ),
        ({"model": "m1"}, {"model_override"}, {}),
        ({"use_worktree": True, "base_branch": "main"}, set(), {"git": {"base_branch": "main"}}),
        ({"use_worktree": True}, {"git"}, {}),
        # A request that picks how it runs drops the identity's permission mode.
        ({"permission_mode": "plan"}, {"terminal_launch_args"}, {}),
        ({"mcp_services": ["docs"]}, set(), {"mcp_registry_services": ["docs"]}),
    ],
)
async def test_overrides_map_onto_create_fields_the_request_left_open(
    overrides: dict[str, Any], explicit: set[str], expected: dict[str, Any]
) -> None:
    assert identity_create_fields(overrides, explicit=explicit) == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"terminal_launch_args": ["--verbose"]},
        {"permission_mode": "plan", "terminal_launch_args": ["--model", "auto"]},
        {"permission_mode": "bypassPermissions"},
    ],
)
async def test_identity_launch_args_and_approval_skipping_modes_are_refused(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(OmnigentError):
        identity_create_fields(overrides, explicit=set())


async def test_a_requests_own_launch_args_still_apply(client_for: Any, db_uri: str) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    response = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": identity_id,
            "terminal_launch_args": ["--verbose"],
        },
        headers=HEADERS,
    )
    assert response.status_code == 201, response.text
    assert response.json()["agent_id"] == IDENTITY_AGENT_ID


async def test_a_failed_binding_doesnt_fail_the_create(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)

    def broken(*_args: Any) -> bool:
        raise SQLAlchemyError("database unavailable")

    monkeypatch.setattr(SqlAlchemyProjectIdentityStore, "set_active_session", broken)
    response = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": identity_id},
        headers=HEADERS,
    )
    assert response.status_code == 201, response.text
    assert response.json()["labels"][PROJECT_IDENTITY_LABEL_KEY] == identity_id
