"""Workspace API calls through a session that inherits its host from another session.

The host session's grants decide whether the caller may use its host. A child whose
workspace or confinement differs from the host session's also needs that session's owner.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.api.workspace.v1alpha1 import workspace_connect
from omnigent.errors import OmnigentError
from omnigent.host.frames import CAP_WORKSPACE_API
from omnigent.inner import sandbox
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    UnifiedAuthProvider,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.sessions import routes_resources
from omnigent.server.workspace_api import HostTarget
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

HOST_ID = "ab" * 16
COLLABORATOR = "collaborator@example.com"
READ_METHOD = "omnigent.workspace.v1alpha1.WorkspaceService/ReadFile"


def _app_for(
    uri: str,
    conversations: SqlAlchemyConversationStore,
    permissions: SqlAlchemyPermissionStore,
    host: object | None,
) -> FastAPI:
    router = APIRouter()
    routes_resources.register_resources_routes(
        router,
        conversation_store=conversations,
        agent_store=SqlAlchemyAgentStore(uri),
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        host_registry=cast(HostRegistry, SimpleNamespace(get=lambda host_id: host)),
    )
    app = FastAPI()
    app.state.feature_flags = SimpleNamespace(enabled=lambda feature: True)

    @app.exception_handler(OmnigentError)
    async def permission_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router)
    return app


def _stub_host_reach(monkeypatch: pytest.MonkeyPatch, weak_conversation_id: str | None) -> None:
    """Give every session a strict spec, except *weak_conversation_id*, which gets a weaker one."""
    monkeypatch.setattr(
        routes_resources,
        "_load_agent_spec_for_session",
        lambda conv, *args: SimpleNamespace(
            os_env="weak" if conv.id == weak_conversation_id else "strict"
        ),
    )

    def declared_filesystem_reach(root: Path, os_env: str) -> tuple[list[Path], bool]:
        # Path resolution touches disk, so it must run off the server's event loop.
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return [Path("/") if os_env == "weak" else root], True

    monkeypatch.setattr(sandbox, "declared_filesystem_reach", declared_filesystem_reach)


def _record_forwarded_workspaces(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    forwarded: list[str] = []

    def fake_application(service, *, read_max_bytes):
        assert isinstance(service._target, HostTarget)

        async def asgi(scope, receive, send):
            forwarded.append(service._target.workspace)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        return asgi

    monkeypatch.setattr(workspace_connect, "WorkspaceServiceASGIApplication", fake_application)
    return forwarded


@pytest.mark.parametrize(
    ("level", "child_workspace", "weaker_confinement", "allowed"),
    [
        # The same workspace and confinement as the host session: the editor keeps access.
        (LEVEL_EDIT, "same", False, True),
        # A workspace of "~", a different path, or a respelled path needs the host's owner.
        (LEVEL_EDIT, "~", False, False),
        (LEVEL_EDIT, "elsewhere", False, False),
        (LEVEL_EDIT, "respelled", False, False),
        # A trailing separator names the same directory.
        (LEVEL_EDIT, "trailing", False, True),
        # Confinement that is not identical needs the host's owner.
        (LEVEL_EDIT, "same", True, False),
        (LEVEL_OWNER, "~", False, True),
        (LEVEL_OWNER, "same", True, True),
    ],
)
def test_child_workspace_and_confinement_must_match_host_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: int,
    child_workspace: str,
    weaker_confinement: bool,
    allowed: bool,
) -> None:
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    HostStore(uri).upsert_on_connect(HOST_ID, HOST_ID, "local")
    work = str(tmp_path / "work")
    workspace = {
        "same": work,
        "respelled": str(tmp_path / "work" / ".." / "work"),
        "trailing": work + "/",
        "~": "~",
        "elsewhere": str(tmp_path.parent),
    }[child_workspace]
    parent = conversations.create_conversation(host_id=HOST_ID, workspace=work)
    child = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, workspace=workspace
    )
    permissions.grant(COLLABORATOR, parent.id, level)
    _stub_host_reach(monkeypatch, weak_conversation_id=child.id if weaker_confinement else None)
    forwarded = _record_forwarded_workspaces(monkeypatch)
    host = SimpleNamespace(hello=SimpleNamespace(capabilities={CAP_WORKSPACE_API}))
    app = _app_for(uri, conversations, permissions, host)

    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        response = client.post(f"/sessions/{child.id}/workspace/{READ_METHOD}", json={})
    assert response.status_code == (200 if allowed else 403), response.text
    assert bool(forwarded) is allowed


def test_side_chat_refuses_a_collaborator_without_access_to_its_host_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    HostStore(uri).upsert_on_connect(HOST_ID, HOST_ID, "local")
    parent = conversations.create_conversation(host_id=HOST_ID, workspace=str(tmp_path))
    side_chat = conversations.create_conversation(
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: parent.id},
        workspace=str(tmp_path),
    )
    permissions.grant(COLLABORATOR, side_chat.id, LEVEL_EDIT)
    _stub_host_reach(monkeypatch, weak_conversation_id=None)
    forwarded = _record_forwarded_workspaces(monkeypatch)
    host = SimpleNamespace(hello=SimpleNamespace(capabilities={CAP_WORKSPACE_API}))
    app = _app_for(uri, conversations, permissions, host)

    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        url = f"/sessions/{side_chat.id}/workspace/{READ_METHOD}"
        # No grant on the host session: refused before anything reaches the host.
        assert client.post(url, json={}).status_code == 404
        assert forwarded == []

        permissions.grant(COLLABORATOR, parent.id, LEVEL_READ)
        # A read grant on the host session does not reach its workspace without sharing.
        assert client.post(url, json={}).status_code == 403
        assert forwarded == []

        permissions.grant(COLLABORATOR, parent.id, LEVEL_EDIT)
        assert client.post(url, json={}).status_code == 200
        assert forwarded == [str(tmp_path)]


@pytest.mark.parametrize(("level", "allowed"), [(LEVEL_COMMENT, True), (LEVEL_READ, False)])
def test_a_sub_agents_workspace_takes_the_parents_comment_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: int, allowed: bool
) -> None:
    """A commenter on the parent keeps a sub-agent's workspace, as on the parent itself,
    though a Comment grant ranks below Edit; a read-only viewer needs file sharing.

    The sub-agent runs on its own host, so the parent chain decides alone: no host
    session is checked again."""
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    HostStore(uri).upsert_on_connect(HOST_ID, HOST_ID, "local")
    work = str(tmp_path / "work")
    parent = conversations.create_conversation(workspace=work)
    child = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=parent.id, host_id=HOST_ID, workspace=work
    )
    permissions.grant(COLLABORATOR, parent.id, level)
    _stub_host_reach(monkeypatch, weak_conversation_id=None)
    forwarded = _record_forwarded_workspaces(monkeypatch)
    host = SimpleNamespace(hello=SimpleNamespace(capabilities={CAP_WORKSPACE_API}))
    app = _app_for(uri, conversations, permissions, host)

    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        response = client.post(f"/sessions/{child.id}/workspace/{READ_METHOD}", json={})
    assert response.status_code == (200 if allowed else 403), response.text
    assert forwarded == ([work] if allowed else [])
