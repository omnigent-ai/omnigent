"""A session's launch metadata carries project MCP disables only for its owner or its runner."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.mcp_disabled_servers import ServerKey
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.project_mcp_disabled import (
    ProjectMcpDisabledResolver,
    register_project_mcp_disabled_resolver,
)
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.test"
VIEWER = "viewer@example.test"
AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"
RUNNER_TOKEN = "runner-binding-token"
PARAMS = {"include_items": "false", "include_mcp_project_disabled": "true"}


@pytest.fixture
def sessions(db_uri: str) -> Iterator[tuple[str, str]]:
    """A filed session and its unfiled child, both bound to one runner."""
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    agents.create(agent_id=AGENT_ID, name="test-agent", bundle_location=f"{AGENT_ID}/bundle")
    project_id = uuid.uuid4().hex
    projects.create(project_id, "work", OWNER)
    projects.set_mcp_disabled(
        project_id, user_id=OWNER, key=ServerKey("claude", "browser"), disabled=True
    )
    session = conversations.create_conversation(
        agent_id=AGENT_ID, project_id=project_id, runner_id=token_bound_runner_id(RUNNER_TOKEN)
    )
    # A child is stored unfiled and readable through its parent's grants.
    child = conversations.create_conversation(
        agent_id=AGENT_ID,
        parent_conversation_id=session.id,
        runner_id=token_bound_runner_id(RUNNER_TOKEN),
    )
    for user in (OWNER, VIEWER):
        permissions.ensure_user(user)
    permissions.grant(OWNER, session.id, LEVEL_OWNER)
    permissions.grant(VIEWER, session.id, LEVEL_READ)
    unregister = register_project_mcp_disabled_resolver(
        ProjectMcpDisabledResolver(
            project_store=projects,
            conversation_store=conversations,
            gate=True,
            feature_flags=FeatureFlags(frozenset({Feature.MCP_DISABLED_SERVERS_CLAUDE})),
        )
    )
    yield session.id, child.id
    unregister()


@pytest.fixture
def client(db_uri: str) -> TestClient:
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.include_router(
        create_sessions_router(
            conversation_store=SqlAlchemyConversationStore(db_uri),
            agent_store=SqlAlchemyAgentStore(db_uri),
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=SqlAlchemyPermissionStore(db_uri),
        ),
        prefix="/v1",
    )
    return TestClient(app)


def _read(client: TestClient, session_id: str, user: str, **headers: str) -> dict[str, object]:
    response = client.get(
        f"/v1/sessions/{session_id}",
        params=PARAMS,
        headers={"X-Forwarded-Email": user, **headers},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_owner_receives_project_disables(client: TestClient, sessions: tuple[str, str]) -> None:
    session_id, _ = sessions
    assert _read(client, session_id, OWNER)["mcp_project_disabled"] == [
        {"harness": "claude", "server": "browser"}
    ]


def test_collaborator_read_leaves_them_out(client: TestClient, sessions: tuple[str, str]) -> None:
    session_id, _ = sessions
    assert "mcp_project_disabled" not in _read(client, session_id, VIEWER)


def test_bound_runner_receives_them_for_a_collaborator(
    client: TestClient, sessions: tuple[str, str]
) -> None:
    session_id, _ = sessions
    body = _read(client, session_id, VIEWER, **{RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN})
    assert body["mcp_project_disabled"] == [{"harness": "claude", "server": "browser"}]
    other = _read(client, session_id, VIEWER, **{RUNNER_TUNNEL_TOKEN_HEADER: "another-runner"})
    assert "mcp_project_disabled" not in other


def test_ordinary_reads_leave_them_out(client: TestClient, sessions: tuple[str, str]) -> None:
    session_id, _ = sessions
    response = client.get(
        f"/v1/sessions/{session_id}",
        params={"include_items": "false"},
        headers={"X-Forwarded-Email": OWNER},
    )
    assert "mcp_project_disabled" not in response.json()


def test_collaborator_reading_a_child_through_its_parent_gets_none(
    client: TestClient, sessions: tuple[str, str]
) -> None:
    _, child_id = sessions
    assert "mcp_project_disabled" not in _read(client, child_id, VIEWER)
    # Its runner still receives the parent project's disables.
    body = _read(client, child_id, VIEWER, **{RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN})
    assert body["mcp_project_disabled"] == [{"harness": "claude", "server": "browser"}]
