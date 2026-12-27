"""Regression coverage for comment-only session permissions: grants and resource browsing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.entities import Conversation, ResolvedAccess, ScheduledTask, SessionPermission
from omnigent.errors import OmnigentError
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    SharingMode,
    UnifiedAuthProvider,
    level_satisfies,
)
from omnigent.server.permissions import (
    check_session_access,
    project_level,
    project_session_access_scope,
    resolved_level,
)
from omnigent.server.routes._auth_helpers import is_session_owner, require_access_and_level_sync
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.comments import create_comments_router
from omnigent.server.routes.scheduled_task_permissions import (
    register_scheduled_task_permissions_routes,
)
from omnigent.server.routes.sessions import routes_resources
from omnigent.server.routes.sessions.routes_permissions import register_permissions_routes
from omnigent.server.session_orchestration import require_owned_session
from omnigent.server.session_sharing import (
    SCHEDULED_TASK_GRANT_LEVELS,
    require_sharing_mode_allows_grant,
)
from omnigent.server.sharing_settings import PublicSharingMaxLevel, public_sharing_policy_scope
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


def test_comment_level_does_not_satisfy_owner():
    assert not level_satisfies(LEVEL_COMMENT, LEVEL_OWNER)


@pytest.mark.parametrize(
    "level", [LEVEL_READ, LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER]
)
def test_session_owner_check_uses_permission_ranks(tmp_path: Path, level: int) -> None:
    # Side chats and the side-chat listing are owner-only; a comment grant is stored as 5.
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    conversation = conversations.create_conversation(workspace=str(tmp_path))
    permissions.grant("collaborator@example.com", conversation.id, level)

    owner = is_session_owner(
        "collaborator@example.com",
        conversation,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )

    assert owner is (level == LEVEL_OWNER)


@pytest.mark.parametrize("min_level", [LEVEL_OWNER, LEVEL_EDIT])
@pytest.mark.parametrize(
    "level", [LEVEL_READ, LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER]
)
def test_owned_session_check_uses_permission_ranks(
    tmp_path: Path, level: int, min_level: int
) -> None:
    # Orchestration senders must own their session and peer messages need an editable
    # destination; a comment grant is stored as 5, above both raw levels.
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    conversation = conversations.create_conversation(workspace=str(tmp_path))
    permissions.grant("collaborator@example.com", conversation.id, level)
    allowed = (
        level == LEVEL_OWNER
        if min_level == LEVEL_OWNER
        else level in (LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER)
    )

    def check() -> Conversation:
        return require_owned_session(
            conversation.id,
            "collaborator@example.com",
            conversations,
            permissions,
            min_level=min_level,
        )

    if allowed:
        assert check().id == conversation.id
    else:
        with pytest.raises(OmnigentError):
            check()


@dataclass(frozen=True)
class ProjectGrant:
    """Projects that give *user_id* *level* on every session, as a server's project access does."""

    user_id: str
    level: int

    def session_levels(
        self, user_id: str | None, sessions: Sequence[Conversation]
    ) -> dict[str, int]:
        return {session.id: self.level for session in sessions} if user_id == self.user_id else {}

    def shares_input(self, user_id: str, session: Conversation) -> bool:
        return False


@pytest.fixture
def owned_session(
    tmp_path: Path,
) -> tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, Conversation]:
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    conversation = conversations.create_conversation(workspace=str(tmp_path))
    permissions.grant("owner@example.com", conversation.id, LEVEL_OWNER)
    return conversations, permissions, conversation


@pytest.mark.parametrize(
    ("level", "refused"),
    [(LEVEL_READ, False), (LEVEL_COMMENT, True), (LEVEL_EDIT, True), (LEVEL_MANAGE, True)],
)
def test_private_session_check_counts_comment_grants(
    owned_session: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, Conversation],
    level: int,
    refused: bool,
) -> None:
    # Owner-private checks refuse sessions others can add input to; a commenter's comments
    # reach the agent, so a Comment grant counts.
    conversations, permissions, conversation = owned_session
    permissions.grant("collaborator@example.com", conversation.id, level)

    def check() -> Conversation:
        return require_owned_session(
            conversation.id,
            "owner@example.com",
            conversations,
            permissions,
            private=True,
            owner_private=True,
        )

    if refused:
        with pytest.raises(OmnigentError, match="shared with edit access"):
            check()
    else:
        assert check().id == conversation.id


@pytest.mark.parametrize(
    ("conferred", "allowed"), [(LEVEL_READ, False), (LEVEL_EDIT, True), (LEVEL_MANAGE, True)]
)
def test_project_access_satisfies_comment_level(
    owned_session: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, Conversation],
    conferred: int,
    allowed: bool,
) -> None:
    # A project confers at most Manage, whose raw level (3) is below Comment's (5).
    conversations, permissions, conversation = owned_session
    with project_session_access_scope(ProjectGrant("member@example.com", conferred)):
        assert (
            check_session_access(
                "member@example.com", conversation.id, LEVEL_COMMENT, permissions, conversations
            )
            is allowed
        )
        if allowed:
            access = require_access_and_level_sync(
                "member@example.com", conversation.id, LEVEL_COMMENT, permissions, conversations
            )
            assert access.level == conferred
        else:
            with pytest.raises(OmnigentError):
                require_access_and_level_sync(
                    "member@example.com",
                    conversation.id,
                    LEVEL_COMMENT,
                    permissions,
                    conversations,
                )


def test_project_access_raises_a_comment_grant(
    owned_session: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, Conversation],
) -> None:
    conversations, permissions, conversation = owned_session
    permissions.grant("member@example.com", conversation.id, LEVEL_COMMENT)
    with project_session_access_scope(ProjectGrant("member@example.com", LEVEL_EDIT)):
        assert project_level("member@example.com", conversation, LEVEL_COMMENT) == LEVEL_EDIT
        access = require_access_and_level_sync(
            "member@example.com", conversation.id, LEVEL_EDIT, permissions, conversations
        )
        assert access.level == LEVEL_EDIT


def test_displayed_level_ranks_comment_below_public_edit() -> None:
    access = ResolvedAccess(
        is_admin=False, user_grant_level=LEVEL_COMMENT, public_grant_level=LEVEL_EDIT
    )
    with public_sharing_policy_scope(lambda: PublicSharingMaxLevel.EDIT):
        assert resolved_level(access) == LEVEL_EDIT
    assert resolved_level(access) == LEVEL_COMMENT


@pytest.mark.parametrize(
    "project_level,listed_level",
    [(None, LEVEL_COMMENT), (LEVEL_READ, LEVEL_COMMENT), (LEVEL_EDIT, LEVEL_EDIT)],
)
def test_session_list_item_ranks_direct_and_project_levels(
    project_level: int | None, listed_level: int
) -> None:
    # A raw max() would keep the direct comment grant (5) over a project Edit grant.
    conversation = Conversation(
        id="conv_a", created_at=100, updated_at=200, root_conversation_id="conv_a", agent_id="ag"
    )
    item = orchestration._build_session_list_item(
        conversation,
        agent_names_by_id={},
        grants=[SessionPermission("commenter@example.com", "conv_a", LEVEL_COMMENT)],
        user_id="commenter@example.com",
        user_is_admin=False,
        permissions_enabled=True,
        pending_count=0,
        child_session_ids=[],
        comments_fingerprint=None,
        project_level=project_level,
    )
    assert item.permission_level == listed_level


@pytest.mark.parametrize("comment_sharing", [False, True])
@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_COMMENT])
def test_session_comment_grants_need_comment_sharing(
    tmp_path: Path, comment_sharing: bool, level: int
) -> None:
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    conversation = conversations.create_conversation(workspace=str(tmp_path))
    permissions.grant("owner@example.com", conversation.id, LEVEL_OWNER)
    router = APIRouter()
    register_permissions_routes(
        router,
        conversation_store=conversations,
        agent_store=SqlAlchemyAgentStore(uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    app = FastAPI()
    app.state.comment_sharing = lambda: comment_sharing

    @app.exception_handler(OmnigentError)
    async def permission_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router)
    with TestClient(app, headers={"X-Forwarded-Email": "owner@example.com"}) as client:
        response = client.put(
            f"/sessions/{conversation.id}/permissions",
            json={"user_id": "reviewer@example.com", "level": level},
        )

    allowed = comment_sharing or level != LEVEL_COMMENT
    assert response.status_code == (200 if allowed else 403), response.text
    granted = permissions.get("reviewer@example.com", conversation.id)
    assert (granted.level if granted else None) == (level if allowed else None)


@pytest.mark.parametrize("mode", [SharingMode.READ_ONLY, SharingMode.RESTRICTED_READ_ONLY])
def test_read_only_sharing_allows_comment_for_sessions_only(mode: SharingMode) -> None:
    state = SimpleNamespace(sharing_mode=lambda: mode)

    require_sharing_mode_allows_grant(state, level=LEVEL_COMMENT, load_workspace=lambda: "/repo")
    with pytest.raises(OmnigentError):
        require_sharing_mode_allows_grant(state, level=LEVEL_EDIT, load_workspace=lambda: "/repo")
    # Automations grant Read only, whatever the session policy allows.
    assert frozenset({LEVEL_READ}) == SCHEDULED_TASK_GRANT_LEVELS


def test_automation_grant_refuses_comment_even_with_comment_sharing(tmp_path: Path) -> None:
    permissions = SqlAlchemyPermissionStore(f"sqlite:///{tmp_path / 'permissions.db'}")
    task = ScheduledTask(
        id="ab" * 16,
        name="nightly",
        prompt="Summarize",
        rrule="FREQ=HOURLY",
        user_id="owner@example.com",
        agent_id="cd" * 16,
        timezone="UTC",
        created_at=0,
    )
    router = APIRouter()
    register_scheduled_task_permissions_routes(
        router,
        load_owned_task=lambda request, task_id: task,
        conversation_store=SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'permissions.db'}"),
        permission_store=permissions,
    )
    app = FastAPI()
    app.state.comment_sharing = lambda: True
    app.state.feature_flags = SimpleNamespace(enabled=lambda feature: True)

    @app.exception_handler(OmnigentError)
    async def permission_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router)
    with TestClient(app) as client:
        response = client.put(
            f"/scheduled-tasks/{task.id}/permissions",
            json={"user_id": "reviewer@example.com", "level": LEVEL_COMMENT},
        )

    assert response.status_code == 400, response.text
    assert "read access" in response.json()["error"]
    assert permissions.list_for_scheduled_task(task.id) == ([], None)


@dataclass
class WorkspaceClient:
    client: TestClient
    session_id: str
    level: int
    shared: bool
    file: Path

    @property
    def filesystem_url(self) -> str:
        return f"/sessions/{self.session_id}/resources/environments/default/filesystem"


@pytest.fixture(
    params=[
        (level, shared)
        for level in (LEVEL_READ, LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER)
        for shared in (False, True)
    ]
)
def workspace_client(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[WorkspaceClient]:
    level, shared = request.param
    uri = f"sqlite:///{tmp_path / 'permissions.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    comments = SqlAlchemyCommentStore(uri)
    conversation = conversations.create_conversation(workspace=str(tmp_path))
    conversations.update_conversation(conversation.id, share_workspace_files=shared)
    permissions.grant("collaborator@example.com", conversation.id, level)
    file = tmp_path / "note.txt"
    file.write_text("original")

    # Replace only the remote runner transport; routes, authorization and stores stay real.
    def runner_response(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            file.write_text(json.loads(request.content)["content"])
        elif request.method == "PATCH":
            body = json.loads(request.content)
            file.write_text(file.read_text().replace(body["old_text"], body["new_text"]))
        elif request.method == "DELETE":
            file.unlink()
        return httpx.Response(200, json={"content": file.read_text() if file.exists() else None})

    runner = httpx.AsyncClient(
        base_url="http://runner.test", transport=httpx.MockTransport(runner_response)
    )

    async def runner_client(session_id: str, *, conversation: Conversation) -> httpx.AsyncClient:
        return runner

    async def connected_runner(
        *, conv: Conversation, **kwargs: object
    ) -> tuple[None, Conversation]:
        return None, conv

    monkeypatch.setattr(routes_resources, "_get_runner_client_for_resource_access", runner_client)
    monkeypatch.setattr(routes_resources, "ensure_runner_connected", connected_runner)
    monkeypatch.setattr(routes_resources, "get_server_runner_router", lambda: None)
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    router = APIRouter()
    routes_resources.register_resources_routes(
        router,
        conversation_store=conversations,
        agent_store=SqlAlchemyAgentStore(uri),
        permission_store=permissions,
        auth_provider=auth,
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def permission_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router)
    app.include_router(create_comments_router(comments, auth, permissions, conversations))
    try:
        with TestClient(app, headers={"X-Forwarded-Email": "collaborator@example.com"}) as client:
            yield WorkspaceClient(client, conversation.id, level, shared, file)
    finally:
        asyncio.run(runner.aclose())


@pytest.mark.parametrize("path", ["", "/note.txt"])
def test_working_file_reads(workspace_client: WorkspaceClient, path: str) -> None:
    response = workspace_client.client.get(workspace_client.filesystem_url + path)
    allowed = workspace_client.level != LEVEL_READ or workspace_client.shared
    assert response.status_code == (200 if allowed else 403), response.text
    if allowed:
        assert response.json()["content"] == "original"


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_working_file_mutations_require_edit(
    workspace_client: WorkspaceClient, method: str
) -> None:
    response = workspace_client.client.request(
        method,
        workspace_client.filesystem_url + "/note.txt",
        json={"content": "changed", "old_text": "original", "new_text": "changed"},
    )
    allowed = workspace_client.level in (LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER)
    assert response.status_code == (200 if allowed else 403), response.text
    if allowed and method == "DELETE":
        assert not workspace_client.file.exists()
    else:
        assert workspace_client.file.read_text() == ("changed" if allowed else "original")


def test_comments_require_comment_permission(workspace_client: WorkspaceClient) -> None:
    url = f"/sessions/{workspace_client.session_id}/comments"
    response = workspace_client.client.post(
        url, json={"path": "note.txt", "body": "Review this", "start_index": 0, "end_index": 1}
    )
    allowed = workspace_client.level != LEVEL_READ
    assert response.status_code == (200 if allowed else 403), response.text
    saved = workspace_client.client.get(url).json()
    assert [comment["body"] for comment in saved] == (["Review this"] if allowed else [])


def test_host_file_reads_require_owner(workspace_client: WorkspaceClient) -> None:
    response = workspace_client.client.get(
        workspace_client.filesystem_url + "/etc/passwd?base=host"
    )
    assert response.status_code == (200 if workspace_client.level == LEVEL_OWNER else 403), (
        response.text
    )
