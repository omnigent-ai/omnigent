"""Permission gating for the environment ``/shell`` and ``/filesystem`` proxies.

A shared session's shell runs commands on the runner. When the runner is
not isolated (``sandbox_active: false``), that shell can read files the
session owner can reach. A command has no path to inspect, so there is no
"inside the workspace" form that could be opened to collaborators the way
the filesystem proxy does — the shell is the owner's machine, full stop.

The shell proxy at
``POST /v1/sessions/{id}/resources/environments/{env}/shell`` runs
``_validate_session(required_level=LEVEL_OWNER)`` *before* proxying. These
tests pin that gate end to end at the server boundary:

- a read-only or edit collaborator is rejected with 403 and the request
  never reaches the runner (decisive: the secret-capable shell is
  unreachable),
- the owner (and an admin) is allowed through and the command is proxied,
- an unauthenticated caller is rejected.

The filesystem proxy carries a second, stricter gate. Mutations under the
workspace need ``LEVEL_EDIT``; an ABSOLUTE path is the owner's own machine
and requires ``LEVEL_OWNER`` (matching the host-scoped
``/v1/hosts/{id}/filesystem`` endpoint behind the workspace picker — without
it, a shared session would be a weaker route to the very same files).

Workspace *content reads* (file read/list, changed files, diffs, search, and
the GitHub diff views) are fail-closed for view-level collaborators: they
need ``LEVEL_EDIT`` too, UNLESS the session owner opted into sharing files
(``share_workspace_files`` on the conversation), which lowers the bar to
``LEVEL_READ``. A plain read grant otherwise shares the conversation, not the
raw filesystem — which routinely holds secrets (``.env`` / key files). The
share opt-in never widens absolute-path browsing, which stays owner-only.
The same owner bar decides whether a workspace symlink may lead outside the
workspace: only the owner's workspace-relative reads reach the runner marked
``scope=reach``. ``conv_share`` has sharing off; ``conv_open`` has it on.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.entities import Conversation, ResolvedAccess, SessionPermission
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import _globals, set_runner_client, set_runner_router
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    UnifiedAuthProvider,
    level_satisfies,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes.sessions import create_sessions_router
from tests._helpers.connect_stream import connect_frame
from tests.host.test_workspace_methods import (
    _PULL_REQUEST_OWNER_METHODS,
    _PULL_REQUEST_OWNER_STREAMS,
)

# The server route is mounted under /v1 and proxies to the runner at the
# same path, so the client URL and the recorded runner path are identical.
_SHELL_PATH = "/v1/sessions/conv_share/resources/environments/default/shell"


class _StubConversationStore:
    """In-memory conversation store exposing ``get_conversation``."""

    def __init__(self) -> None:
        self._conversations: dict[str, Conversation] = {}

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        return self._conversations.get(conversation_id)

    def add(
        self,
        conversation_id: str,
        *,
        share_workspace_files: bool = False,
        parent: str | None = None,
    ) -> None:
        self._conversations[conversation_id] = Conversation(
            id=conversation_id,
            created_at=0,
            updated_at=0,
            root_conversation_id=parent or conversation_id,
            parent_conversation_id=parent,
            agent_id="ag_test",
            share_workspace_files=share_workspace_files,
        )


class _StubPermissionStore:
    """In-memory permission store with the methods access checks use."""

    def __init__(self) -> None:
        self._grants: dict[tuple[str, str], SessionPermission] = {}
        self._admins: set[str] = set()

    def get(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        return self._grants.get((user_id, conversation_id))

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins

    def add_admin(self, user_id: str) -> None:
        self._admins.add(user_id)

    def add_grant(self, user_id: str, conversation_id: str, level: int) -> None:
        self._grants[(user_id, conversation_id)] = SessionPermission(
            user_id=user_id,
            conversation_id=conversation_id,
            level=level,
        )

    def check_access(self, user_id: str | None, conversation_id: str, required_level: int) -> bool:
        if user_id is None:
            return False
        grant = self.get(user_id, conversation_id)
        if grant is not None and level_satisfies(grant.level, required_level):
            return True
        public_grant = self.get(RESERVED_USER_PUBLIC, conversation_id)
        if public_grant is not None and level_satisfies(public_grant.level, required_level):
            return True
        return False

    def get_permission_level(self, user_id: str | None, conversation_id: str) -> int | None:
        if user_id is None:
            return None
        if self.is_admin(user_id):
            return LEVEL_OWNER
        grant = self.get(user_id, conversation_id)
        if grant is not None:
            return grant.level
        public_grant = self.get(RESERVED_USER_PUBLIC, conversation_id)
        if public_grant is not None:
            return public_grant.level
        return None

    def resolve_access(self, user_id: str | None, conversation_id: str) -> ResolvedAccess:
        # Mirror the real store's single-round-trip resolution: admin flag
        # plus the user's and public grants, with resolution policy
        # (admin bypass, public fallback) left to the server's
        # ``resolved_allows`` / ``resolved_level`` helpers.
        if user_id is None:
            return ResolvedAccess(
                is_admin=False,
                user_grant_level=None,
                public_grant_level=None,
            )
        user_grant = self.get(user_id, conversation_id)
        public_grant = self.get(RESERVED_USER_PUBLIC, conversation_id)
        return ResolvedAccess(
            is_admin=self.is_admin(user_id),
            user_grant_level=user_grant.level if user_grant is not None else None,
            public_grant_level=public_grant.level if public_grant is not None else None,
        )


class _StubAgentStore:
    def get(self, agent_id: str) -> None:
        return None


class _RecordingRunnerClient:
    """Runner client that records POSTs and returns a canned shell result.

    A POST reaching here means the permission gate let the request through —
    the tests assert this list stays empty for rejected callers.
    """

    def __init__(self) -> None:
        self.posts: list[tuple[str, Any]] = []
        self.gets: list[str] = []
        self.get_params: list[Any] = []
        self.puts: list[tuple[str, Any]] = []
        self.deletes: list[str] = []

    async def post(
        self,
        url: str,
        *,
        json: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        del timeout
        self.posts.append((url, json))
        return httpx.Response(
            status_code=200,
            json={
                "object": "session.environment.shell_result",
                "stdout": "ok\n",
                "stderr": "",
                "exit_code": 0,
                "timed_out": False,
                "cwd": "/workspace",
            },
            request=httpx.Request("POST", url),
        )

    async def get(
        self,
        url: str,
        *,
        params: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        del timeout
        self.get_params.append(params)
        query = "&".join(f"{k}={v}" for k, v in (params or {}).items())
        self.gets.append(f"{url}&{query}" if query and "?" in url else url)
        return httpx.Response(
            status_code=200,
            json={"object": "list", "base": "/", "data": [], "has_more": False},
            request=httpx.Request("GET", url),
        )

    async def put(
        self,
        url: str,
        *,
        json: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        del timeout
        self.puts.append((url, json))
        return httpx.Response(
            status_code=200,
            json={"object": "session.environment.filesystem.write_result"},
            request=httpx.Request("PUT", url),
        )

    async def delete(self, url: str, *, timeout: float | None = None) -> httpx.Response:
        del timeout
        self.deletes.append(url)
        return httpx.Response(
            status_code=200,
            json={"object": "session.environment.filesystem.delete_result"},
            request=httpx.Request("DELETE", url),
        )


class _RoutedRunner:
    def __init__(self, client: _RecordingRunnerClient) -> None:
        self.runner_id = "runner_one"
        self.client = client


class _FakeRunnerRouter:
    def __init__(self, client: _RecordingRunnerClient) -> None:
        self.client = client

    def client_for_session_resources(
        self,
        session_id: str,
        *,
        conversation: Conversation | None = None,
    ) -> _RoutedRunner:
        del session_id, conversation
        return _RoutedRunner(self.client)


@pytest.fixture
def runner_globals_reset() -> Iterator[None]:
    prior_client = _globals._runner_client
    prior_router = _globals._runner_router
    set_runner_client(None)
    set_runner_router(None)
    yield
    set_runner_client(prior_client)
    set_runner_router(prior_router)


@pytest.fixture
def runner_client() -> _RecordingRunnerClient:
    return _RecordingRunnerClient()


@pytest.fixture
def app(runner_globals_reset: None, runner_client: _RecordingRunnerClient) -> FastAPI:
    del runner_globals_reset
    conv_store = _StubConversationStore()
    conv_store.add("conv_share")
    # A second session whose owner opted into sharing workspace files with
    # view-level collaborators — same grant shape, share flag on.
    conv_store.add("conv_open", share_workspace_files=True)
    # A sub-agent of conv_share: nobody holds a direct grant on it, so every
    # caller's access is inherited through the parent.
    conv_store.add("conv_child", parent="conv_share")
    perm_store = _StubPermissionStore()
    perm_store.add_grant("owner@example.com", "conv_share", LEVEL_EDIT)
    perm_store.add_grant("viewer@example.com", "conv_share", LEVEL_READ)
    perm_store.add_grant("commenter@example.com", "conv_share", LEVEL_COMMENT)
    perm_store.add_grant("manager@example.com", "conv_share", LEVEL_MANAGE)
    perm_store.add_grant("real-owner@example.com", "conv_share", LEVEL_OWNER)
    perm_store.add_grant("owner@example.com", "conv_open", LEVEL_EDIT)
    perm_store.add_grant("viewer@example.com", "conv_open", LEVEL_READ)
    perm_store.add_grant("real-owner@example.com", "conv_open", LEVEL_OWNER)
    perm_store.add_admin("admin@example.com")
    set_runner_router(_FakeRunnerRouter(runner_client))  # type: ignore[arg-type]

    application = FastAPI()
    application.state.feature_flags = FeatureFlags(
        frozenset(
            {
                Feature.WORKSPACE_CONTENT_SEARCH,
                Feature.WORKSPACE_DIRECT_ACCESS,
                Feature.WORKSPACE_API_SERVER_ACCESS,
            }
        )
    )

    @application.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    application.include_router(
        create_sessions_router(
            conv_store,  # type: ignore[arg-type]
            _StubAgentStore(),  # type: ignore[arg-type]
            # local_single_user=False: this suite verifies the strict
            # (deployed multi-user) posture where a headerless request is
            # rejected, so opt out of the suite-wide single-user default
            # set in tests/conftest.py (OMNIGENT_LOCAL_SINGLE_USER=1).
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            permission_store=perm_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as c:
        yield c


@pytest.mark.asyncio
async def test_shell_rejects_read_only_collaborator_before_runner(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """A read-only collaborator cannot run shell, and the runner is never hit."""
    resp = await client.post(
        _SHELL_PATH,
        json={"command": "cat ~/.ssh/id_rsa"},
        headers={"X-Forwarded-Email": "viewer@example.com"},
    )
    assert resp.status_code == 403, resp.text
    # Decisive: the command never reached the runner's (unconfined) shell.
    assert runner_client.posts == []


@pytest.mark.asyncio
async def test_shell_rejects_unauthenticated_before_runner(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """Unauthenticated shell exec is rejected.

    Without ``X-Forwarded-Email``, strict header mode fails closed
    with 401 — the request never resolves to a user,
    let alone reaches the permission check or the runner.
    """
    resp = await client.post(_SHELL_PATH, json={"command": "echo hi"})
    assert resp.status_code == 401, resp.text
    assert runner_client.posts == []


@pytest.mark.asyncio
async def test_shell_rejects_edit_collaborator_before_runner(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """Edit is not enough: the shell has no workspace-relative form, so the
    bar is the same one an absolute filesystem path carries."""
    resp = await client.post(
        _SHELL_PATH,
        json={"command": "cat ~/.ssh/id_rsa"},
        headers={"X-Forwarded-Email": "owner@example.com"},
    )
    assert resp.status_code == 403, resp.text
    assert runner_client.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller",
    ["real-owner@example.com", "admin@example.com"],
    ids=["owner", "admin"],
)
async def test_shell_allows_owner_and_proxies(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
) -> None:
    """The owner (or an admin) is allowed through and the command is proxied."""
    resp = await client.post(
        _SHELL_PATH,
        json={"command": "echo hi"},
        headers={"X-Forwarded-Email": caller},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["stdout"] == "ok\n"
    # The owner's command reached the runner verbatim.
    assert runner_client.posts == [(_SHELL_PATH, {"command": "echo hi"})]


_FS_BASE = "/v1/sessions/conv_share/resources/environments/default/filesystem"
# Encoded leading slash: the wire form that means "absolute", not
# workspace-relative. See `browseLocationSegment` on the web side.
_FS_ABSOLUTE = f"{_FS_BASE}/%2Fetc%2Fpasswd"
_FS_RELATIVE = f"{_FS_BASE}/src/app.py"


@pytest.mark.asyncio
async def test_filesystem_allows_edit_collaborator_inside_the_workspace(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """The workspace is the session's shared context: an edit collaborator
    reads it, exactly as before. This is the control for the test below --
    without it, an owner-only gate could pass by breaking browsing outright."""
    resp = await client.get(_FS_RELATIVE, headers={"X-Forwarded-Email": "owner@example.com"})

    assert resp.status_code == 200, resp.text
    assert len(runner_client.gets) == 1


@pytest.mark.asyncio
async def test_filesystem_denies_edit_collaborator_outside_the_workspace(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """An absolute path is the owner's own machine, so edit is not enough.

    Decisive: the request never reaches the runner, so a shared session
    cannot be used as a weaker route around the owner-scoped host
    filesystem endpoint.
    """
    resp = await client.get(_FS_ABSOLUTE, headers={"X-Forwarded-Email": "owner@example.com"})

    assert resp.status_code == 403, resp.text
    assert runner_client.gets == []


@pytest.mark.asyncio
async def test_filesystem_allows_the_owner_outside_the_workspace(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """The owner may browse their own machine, and the path reaches the runner
    still marked absolute.

    Only the LEADING slash is percent-encoded (``%2Fetc/passwd``): a literal
    ``//`` is what proxies collapse, which would silently demote the path to
    workspace-relative. Asserted here because that demotion would look like a
    working feature while quietly reading the wrong file.
    """
    resp = await client.get(_FS_ABSOLUTE, headers={"X-Forwarded-Email": "real-owner@example.com"})

    assert resp.status_code == 200, resp.text
    assert len(runner_client.gets) == 1
    assert runner_client.gets[0].startswith(f"{_FS_BASE}/%2Fetc/passwd")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "workspace"])
@pytest.mark.parametrize(
    "caller,url,marked",
    [
        ("real-owner@example.com", _FS_RELATIVE, True),
        ("admin@example.com", _FS_RELATIVE, True),
        ("owner@example.com", _FS_RELATIVE, False),
        ("commenter@example.com", _FS_RELATIVE, False),
        ("viewer@example.com", _FS_RELATIVE.replace("conv_share", "conv_open"), False),
        ("real-owner@example.com", _FS_ABSOLUTE, False),
        ("real-owner@example.com", _FS_RELATIVE.replace("conv_share", "conv_child"), True),
        ("admin@example.com", _FS_RELATIVE.replace("conv_share", "conv_child"), True),
        ("manager@example.com", _FS_RELATIVE.replace("conv_share", "conv_child"), False),
        ("owner@example.com", _FS_RELATIVE.replace("conv_share", "conv_child"), False),
        ("viewer@example.com", _FS_RELATIVE.replace("conv_share", "conv_child"), False),
    ],
    ids=[
        "owner",
        "admin",
        "edit-collaborator",
        "commenter",
        "shared-viewer",
        "owner-absolute",
        "child-inherited-owner",
        "child-admin",
        "child-inherited-manager",
        "child-inherited-editor",
        "child-inherited-viewer",
    ],
)
async def test_filesystem_marks_reach_scope_for_the_owner_only(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
    url: str,
    marked: bool,
    scope: str | None,
) -> None:
    """Only effective owners receive reach scope for relative reads, including
    ownership inherited through a parent; an absolute path needs no mark."""
    resp = await client.get(
        url,
        headers={"X-Forwarded-Email": caller},
        params={"scope": scope} if scope is not None else None,
    )

    if scope == "workspace" and url == _FS_ABSOLUTE:
        assert resp.status_code == 400, resp.text
        assert runner_client.gets == []
        return
    if caller == "viewer@example.com" and "conv_child" in url:
        # The child does not share its workspace with read-only collaborators.
        assert resp.status_code == 403, resp.text
        assert runner_client.gets == []
        return
    assert resp.status_code == 200, resp.text
    assert len(runner_client.gets) == 1
    assert ("scope=reach" in runner_client.gets[0]) is (marked and scope is None)
    assert resp.headers.get("X-Omnigent-File-Scope") == scope
    if scope == "workspace":
        assert "scope=workspace" in runner_client.gets[0]


@pytest.mark.asyncio
async def test_filesystem_denies_edit_collaborator_writing_outside_the_workspace(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """The same bar applies to mutation, not just reads -- an edit
    collaborator cannot write to the owner's machine."""
    resp = await client.put(
        _FS_ABSOLUTE,
        json={"content": "pwn", "encoding": "utf-8"},
        headers={"X-Forwarded-Email": "owner@example.com"},
    )

    assert resp.status_code == 403, resp.text
    assert runner_client.puts == []


@pytest.mark.asyncio
async def test_filesystem_denies_read_only_collaborator_outside_the_workspace(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """A read-only share stays confined to the workspace."""
    resp = await client.get(_FS_ABSOLUTE, headers={"X-Forwarded-Email": "viewer@example.com"})

    assert resp.status_code == 403, resp.text
    assert runner_client.gets == []


_FS_SEARCH_ABSOLUTE = (
    "/v1/sessions/conv_share/resources/environments/default/search/%2Fetc?q=passwd"
)
_FS_SEARCH_RELATIVE = "/v1/sessions/conv_share/resources/environments/default/search?q=todo"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,expected",
    [
        ("real-owner@example.com", 200),
        ("admin@example.com", 200),
        ("owner@example.com", 403),
        ("commenter@example.com", 403),
        ("viewer@example.com", 403),
    ],
    ids=["owner-allowed", "admin-allowed", "edit-denied", "comment-denied", "read-denied"],
)
async def test_filesystem_absolute_read_is_owner_only(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
    expected: int,
) -> None:
    """The whole matrix in one place: only owner-equivalents may read outside
    the workspace, and a denial never reaches the runner."""
    resp = await client.get(_FS_ABSOLUTE, headers={"X-Forwarded-Email": caller})

    assert resp.status_code == expected, resp.text
    assert bool(runner_client.gets) is (expected == 200)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,expected",
    [
        ("real-owner@example.com", 200),
        ("owner@example.com", 403),
        ("viewer@example.com", 403),
    ],
    ids=["owner-allowed", "edit-denied", "read-denied"],
)
async def test_filesystem_absolute_search_is_owner_only(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
    expected: int,
) -> None:
    """Search is a second way to read outside the workspace, so it carries the
    same bar -- otherwise it would be the soft spot in the gate."""
    resp = await client.get(_FS_SEARCH_ABSOLUTE, headers={"X-Forwarded-Email": caller})

    assert resp.status_code == expected, resp.text
    assert bool(runner_client.gets) is (expected == 200)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,expected",
    [("real-owner@example.com", 200), ("owner@example.com", 403)],
    ids=["owner-allowed", "edit-denied"],
)
async def test_filesystem_absolute_delete_is_owner_only(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
    expected: int,
) -> None:
    """Destructive operations outside the workspace are owner-only too."""
    resp = await client.request("DELETE", _FS_ABSOLUTE, headers={"X-Forwarded-Email": caller})

    assert resp.status_code == expected, resp.text
    assert bool(runner_client.deletes) is (expected == 200)


@pytest.mark.asyncio
async def test_filesystem_absolute_rejects_unauthenticated_before_runner(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """No identity at all fails closed at 401, before the permission check."""
    resp = await client.get(_FS_ABSOLUTE)

    assert resp.status_code == 401, resp.text
    assert runner_client.gets == []


@pytest.mark.asyncio
async def test_filesystem_relative_search_stays_open_to_edit_collaborators(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """Control: the owner-only bar applies to absolute paths ONLY. Searching
    the workspace is still available to an edit collaborator, so the gate
    cannot pass by having broken shared sessions. (A view-only viewer is
    fail-closed here unless the owner shared files — see the matrix below.)"""
    resp = await client.get(
        _FS_SEARCH_RELATIVE, headers={"X-Forwarded-Email": "owner@example.com"}
    )

    assert resp.status_code == 200, resp.text
    assert len(runner_client.gets) == 1


# ── Workspace content-read gate: view-level share opt-in ──────────────────────
# The content-bearing reads a shared viewer could use to see workspace files.
# ``{cid}`` is filled per session (sharing off vs on).
_CONTENT_READ_PATHS = (
    "/v1/sessions/{cid}/resources/environments/default/filesystem/src/app.py",
    "/v1/sessions/{cid}/resources/environments/default/filesystem",
    "/v1/sessions/{cid}/resources/environments/default/changes",
    "/v1/sessions/{cid}/resources/environments/default/diff/src/app.py",
    "/v1/sessions/{cid}/resources/environments/default/search?q=todo",
    "/v1/sessions/{cid}/resources/environments/default/content-search?q=todo",
    "/v1/sessions/{cid}/resources/github/changes",
    "/v1/sessions/{cid}/resources/github/diff",
    "/v1/sessions/{cid}/resources/github/diff/src/app.py",
)
_CONTENT_READ_IDS = (
    "file-read",
    "root-list",
    "changed-files",
    "file-diff",
    "search",
    "content-search",
    "github-changes",
    "github-pr-diff",
    "github-file-diff",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("url_tmpl", _CONTENT_READ_PATHS, ids=_CONTENT_READ_IDS)
async def test_workspace_reads_deny_view_only_when_not_shared(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    url_tmpl: str,
) -> None:
    """With sharing off (the default), a view-only grant cannot read the
    workspace on ANY content surface, and the request never reaches the
    runner — so no file bytes or paths can leak."""
    resp = await client.get(
        url_tmpl.format(cid="conv_share"), headers={"X-Forwarded-Email": "viewer@example.com"}
    )

    assert resp.status_code == 403, resp.text
    assert runner_client.gets == []


@pytest.mark.asyncio
@pytest.mark.parametrize("url_tmpl", _CONTENT_READ_PATHS, ids=_CONTENT_READ_IDS)
async def test_workspace_reads_allow_view_only_when_shared(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    url_tmpl: str,
) -> None:
    """Once the owner opts into sharing files (``share_workspace_files``), the
    same view-only grant reaches every content surface."""
    resp = await client.get(
        url_tmpl.format(cid="conv_open"), headers={"X-Forwarded-Email": "viewer@example.com"}
    )

    assert resp.status_code == 200, resp.text
    assert len(runner_client.gets) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("email", "routing_error", "status", "error_code"),
    [
        ("viewer@example.com", None, 200, None),
        ("viewer@example.com", ErrorCode.RUNNER_UNAVAILABLE, 403, ErrorCode.FORBIDDEN),
        ("owner@example.com", ErrorCode.WRONG_REPLICA, 400, ErrorCode.WRONG_REPLICA),
    ],
)
async def test_shared_download_does_not_wake_without_edit_access_or_on_wrong_replica(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    email: str,
    routing_error: str | None,
    status: int,
    error_code: str | None,
) -> None:
    """Shared viewers can download live files; recovery needs edit access and the right replica."""
    from unittest.mock import AsyncMock

    from omnigent.server.routes.sessions import routes_resources

    payload = b"shared file"
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            stream=httpx.ByteStream(payload),
            headers={"Content-Disposition": 'attachment; filename="report.txt"'},
        )
    )
    wake = AsyncMock()
    monkeypatch.setattr(routes_resources, "ensure_runner_connected", wake)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as runner:
        lookup = AsyncMock(return_value=runner)
        if routing_error is not None:
            lookup.side_effect = OmnigentError("runner unavailable here", code=routing_error)
        monkeypatch.setattr(routes_resources, "_get_runner_client_for_resource_access", lookup)
        response = await client.get(
            "/v1/sessions/conv_open/resources/environments/default/filesystem/report.txt",
            params={"download": "true"},
            headers={"X-Forwarded-Email": email},
        )
    assert response.status_code == status, response.text
    if error_code is None:
        assert response.content == payload
    else:
        assert response.json()["error"]["code"] == error_code
    wake.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("url_tmpl", _CONTENT_READ_PATHS, ids=_CONTENT_READ_IDS)
async def test_workspace_reads_stay_open_to_edit_collaborators(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    url_tmpl: str,
) -> None:
    """Control: an edit collaborator keeps every workspace read surface even
    when sharing is off — the fix cannot pass by breaking shared browsing
    outright."""
    resp = await client.get(
        url_tmpl.format(cid="conv_share"), headers={"X-Forwarded-Email": "owner@example.com"}
    )

    assert resp.status_code == 200, resp.text
    assert len(runner_client.gets) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("url_tmpl", _CONTENT_READ_PATHS, ids=_CONTENT_READ_IDS)
async def test_workspace_reads_stay_open_to_commenters(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    url_tmpl: str,
) -> None:
    """Comments are anchored to workspace files, so a comment grant reads
    every workspace surface even when the owner hasn't shared files with
    readers."""
    resp = await client.get(
        url_tmpl.format(cid="conv_share"), headers={"X-Forwarded-Email": "commenter@example.com"}
    )

    assert resp.status_code == 200, resp.text
    assert len(runner_client.gets) == 1


@pytest.mark.asyncio
async def test_workspace_writes_stay_closed_to_commenters(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """Reading the files to comment on them never extends to changing them."""
    resp = await client.put(
        _FS_RELATIVE,
        json={"content": "changed", "encoding": "utf-8"},
        headers={"X-Forwarded-Email": "commenter@example.com"},
    )

    assert resp.status_code == 403, resp.text
    assert runner_client.puts == []


@pytest.mark.asyncio
async def test_share_opt_in_does_not_widen_absolute_browsing(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
) -> None:
    """The file-share opt-in governs the workspace only. An absolute path is
    still the owner's own machine, so a view-only viewer of a shared session
    is refused it before the runner is reached."""
    resp = await client.get(
        "/v1/sessions/conv_open/resources/environments/default/filesystem/%2Fetc%2Fpasswd",
        headers={"X-Forwarded-Email": "viewer@example.com"},
    )

    assert resp.status_code == 403, resp.text
    assert runner_client.gets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path_segment",
    ["C:%5CUsers%5Ccorey%5Csecret.txt", "%5C%5Cserver%5Cshare%5Csecret.txt"],
    ids=["windows-drive", "windows-unc"],
)
async def test_filesystem_windows_absolute_is_owner_gated_too(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    path_segment: str,
) -> None:
    """A Windows-shaped absolute path is gated at owner as well.

    The wire form this API defines is a POSIX leading slash, so a
    ``C:\\Users\\...`` path is not what a client should send -- but the gate
    decides *identity*, and must fail closed on anything absolute on any
    platform rather than trust the shape. Before this, such a path was
    treated as workspace-relative and admitted at the collaborator level,
    stopped only by the runner refusing it further down; the identity
    decision should not depend on a later layer catching it.
    """
    resp = await client.get(
        f"{_FS_BASE}/{path_segment}", headers={"X-Forwarded-Email": "owner@example.com"}
    )

    assert resp.status_code == 403, resp.text
    assert runner_client.gets == []


# ── Elicitation resolve gate ─────────────────────────────────────
#
# Elicitations (policy ASK gates, harness permission prompts, questions to
# the user) are answered by any collaborator who can drive the agent
# (``LEVEL_EDIT``); a read-only share can neither see nor answer them.

_ELICITATION_PATH = "/v1/sessions/conv_share/elicitations/elicit_0123456789abcdef"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,expected",
    [
        ("real-owner@example.com", 202),
        ("owner@example.com", 202),
        ("viewer@example.com", 403),
    ],
    ids=["owner-allowed", "edit-allowed", "read-denied"],
)
async def test_elicitation_resolve_requires_edit(
    client: httpx.AsyncClient,
    caller: str,
    expected: int,
) -> None:
    """The verdict endpoint is gated at edit, like the events route that
    delivers the same verdict in-band."""
    resp = await client.post(
        f"{_ELICITATION_PATH}/resolve",
        json={"action": "accept"},
        headers={"X-Forwarded-Email": caller},
    )

    assert resp.status_code == expected, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,expected",
    [("owner@example.com", 200), ("viewer@example.com", 403)],
    ids=["edit-allowed", "read-denied"],
)
async def test_elicitation_get_requires_edit(
    client: httpx.AsyncClient,
    caller: str,
    expected: int,
) -> None:
    """Reading a pending prompt carries the same bar as answering it."""
    resp = await client.get(_ELICITATION_PATH, headers={"X-Forwarded-Email": caller})

    assert resp.status_code == expected, resp.text


@pytest.mark.asyncio
async def test_elicitation_resolve_rejects_unauthenticated(
    client: httpx.AsyncClient,
) -> None:
    """No identity fails closed at 401 before the permission check."""
    resp = await client.post(f"{_ELICITATION_PATH}/resolve", json={"action": "accept"})

    assert resp.status_code == 401, resp.text


@pytest.mark.asyncio
async def test_content_search_disabled_never_reaches_runner(
    app: FastAPI, client: httpx.AsyncClient, runner_client: _RecordingRunnerClient
) -> None:
    app.state.feature_flags = FeatureFlags()
    response = await client.get(
        "/v1/sessions/conv_share/resources/environments/default/content-search?q=todo",
        headers={"X-Forwarded-Email": "real-owner@example.com"},
    )
    assert response.status_code == 404
    assert runner_client.gets == []


@pytest.mark.asyncio
async def test_content_search_forwards_options(
    client: httpx.AsyncClient, runner_client: _RecordingRunnerClient
) -> None:
    path = "/v1/sessions/conv_share/resources/environments/default/content-search"
    params = {
        "q": "  Needle.* & more  ",
        "case_sensitive": "true",
        "regex": "true",
        "include": "src/**, *.{py,txt}",
        "exclude": "**/tests/**, a & b/**",
        "limit": "7",
    }
    response = await client.get(
        path, params=params, headers={"X-Forwarded-Email": "owner@example.com"}
    )
    assert response.status_code == 200, response.text
    assert runner_client.gets == [path]
    assert runner_client.get_params == [params]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_endpoint", [True, False])
async def test_content_search_distinguishes_older_runner_from_missing_resource(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
    missing_endpoint: bool,
) -> None:
    from unittest.mock import AsyncMock

    payload = (
        {"detail": "Not Found"}
        if missing_endpoint
        else {"error": {"code": "not_found", "message": "Environment not found"}}
    )
    monkeypatch.setattr(
        runner_client, "get", AsyncMock(return_value=httpx.Response(404, json=payload))
    )
    response = await client.get(
        "/v1/sessions/conv_share/resources/environments/default/content-search?q=needle",
        headers={"X-Forwarded-Email": "owner@example.com"},
    )
    assert response.status_code == (503 if missing_endpoint else 404)
    error = response.json()["error"]
    assert error["code"] == ("runner_unavailable" if missing_endpoint else "not_found")
    assert error["message"] == (
        "Session runner does not support content search; update the host and restart the session"
        if missing_endpoint
        else "Environment not found"
    )


_LABELS_PATH = "/v1/sessions/conv_share/resources/github/labels"
_LABELS_PR_URL = "https://github.com/acme/widgets/pull/17"
_REVIEWERS_PATH = "/v1/sessions/conv_share/resources/github/reviewers"
_REVIEWER = {"login": "octocat", "kind": "user"}


@pytest.mark.asyncio
@pytest.mark.parametrize("session", ["conv_share", "conv_open"])
@pytest.mark.parametrize("caller", ["owner@example.com", "viewer@example.com"])
@pytest.mark.parametrize(
    "resource,code_context,after",
    [
        ("", False, None),
        ("/review-threads", True, None),
        ("/review-threads", True, "cursor"),
        ("/review-threads/thread-1/comments", False, "cursor"),
    ],
)
async def test_review_conversation_reads_follow_file_sharing(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    resource: str,
    code_context: bool,
    after: str | None,
    session: str,
    caller: str,
) -> None:
    path = f"/v1/sessions/{session}/resources/github{resource}"
    params = {"pr_url": _LABELS_PR_URL}
    if after:
        params["after"] = after
        if resource == "/review-threads":
            params.update(head_sha="a" * 40, base_sha="b" * 40)
    response = await client.get(path, params=params, headers={"X-Forwarded-Email": caller})
    if code_context and session == "conv_share" and caller == "viewer@example.com":
        assert response.status_code == 403, response.text
        assert runner_client.gets == []
        return
    assert response.status_code == 200, response.text
    assert runner_client.gets == [path]
    forwarded = (
        {**params, "after": "", "head_sha": "", "base_sha": ""}
        if code_context and not after
        else params
    )
    assert runner_client.get_params == [forwarded]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, added",
    [(_LABELS_PATH, "bug"), (_REVIEWERS_PATH, _REVIEWER)],
    ids=["labels", "reviewers"],
)
@pytest.mark.parametrize(
    "caller,expected",
    # owner@example.com holds an edit grant; only the owner grant changes a pull request.
    [("real-owner@example.com", 200), ("owner@example.com", 403), ("viewer@example.com", 403)],
    ids=["owner-allowed", "edit-denied", "read-denied"],
)
async def test_pr_edit_routes_require_edit(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
    expected: int,
    path: str,
    added: object,
) -> None:
    """PR label and reviewer routes act as the host's account, so only the owner reaches it."""
    headers = {"X-Forwarded-Email": caller}
    listed = await client.get(path, params={"pr_url": _LABELS_PR_URL}, headers=headers)
    edited = await client.post(
        path,
        json={"pr_url": _LABELS_PR_URL, "add": [added], "session_id": "untrusted"},
        headers=headers,
    )

    assert (listed.status_code, edited.status_code) == (expected, expected), edited.text
    if expected == 403:
        assert runner_client.gets == runner_client.posts == []
        return
    assert runner_client.gets == [path]
    assert runner_client.get_params == [{"pr_url": _LABELS_PR_URL}]
    assert runner_client.posts == [
        (path, {"pr_url": _LABELS_PR_URL, "add": [added], "remove": []})
    ]


_MERGE_PATH = "/v1/sessions/conv_share/resources/github/merge"
_MERGE_OPTIONS_PATH = "/v1/sessions/conv_share/resources/github/merge-options"
_DISABLE_AUTO_MERGE_PATH = "/v1/sessions/conv_share/resources/github/disable-auto-merge"
_MERGE_BODY = {"pr_url": _LABELS_PR_URL, "merge_method": "squash", "expected_head": "a" * 40}
_MERGE_AS_PATH = "/v1/sessions/conv_share/resources/github/merge-as"
_MERGE_AS_BODY = {**_MERGE_BODY, "account": "personal"}
_COMMENTS_PATH = "/v1/sessions/conv_share/resources/github/comments"
_REVIEW_REPLY_PATH = "/v1/sessions/conv_share/resources/github/review-threads/thread-1/replies"
_DETAILS_PATH = "/v1/sessions/conv_share/resources/github/details"
_ATTACHMENTS_PATH = "/v1/sessions/conv_share/resources/github/attachments"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,expected",
    # owner@example.com holds an edit grant; only the owner grant changes a pull request.
    [("real-owner@example.com", 200), ("owner@example.com", 403), ("viewer@example.com", 403)],
    ids=["owner-allowed", "edit-denied", "read-denied"],
)
async def test_pr_merge_routes_require_edit(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
    expected: int,
) -> None:
    """Merging acts with the host's account, so only the owner reaches the runner."""
    headers = {"X-Forwarded-Email": caller}
    options = await client.get(
        _MERGE_OPTIONS_PATH, params={"pr_url": _LABELS_PR_URL}, headers=headers
    )
    merged = await client.post(_MERGE_PATH, json=_MERGE_BODY, headers=headers)
    merged_as = await client.post(_MERGE_AS_PATH, json=_MERGE_AS_BODY, headers=headers)
    disabled = await client.post(
        _DISABLE_AUTO_MERGE_PATH, json={"pr_url": _LABELS_PR_URL}, headers=headers
    )

    assert (
        options.status_code,
        merged.status_code,
        merged_as.status_code,
        disabled.status_code,
    ) == (expected, expected, expected, expected), merged.text
    if expected == 403:
        assert runner_client.gets == runner_client.posts == []
        return
    assert runner_client.gets == [_MERGE_OPTIONS_PATH]
    assert runner_client.posts == [
        (_MERGE_PATH, _MERGE_BODY),
        (_MERGE_AS_PATH, _MERGE_AS_BODY),
        (_DISABLE_AUTO_MERGE_PATH, {"pr_url": _LABELS_PR_URL}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller,expected",
    # owner@example.com holds an edit grant; only the owner grant changes a pull request.
    [("real-owner@example.com", 200), ("owner@example.com", 403), ("viewer@example.com", 403)],
    ids=["owner-allowed", "edit-denied", "read-denied"],
)
@pytest.mark.parametrize("resource", ["details", "comment", "reply", "thread"])
async def test_pr_details_route_requires_edit(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    caller: str,
    expected: int,
    resource: str,
) -> None:
    """Writing PR text acts as the host's account, so only the owner may."""
    comment = resource != "details"
    path = {
        "details": _DETAILS_PATH,
        "comment": _COMMENTS_PATH,
        "reply": _REVIEW_REPLY_PATH,
        "thread": _REVIEW_REPLY_PATH.removesuffix("/thread-1/replies"),
    }[resource]
    fields = {"body": "Hello"} if comment else {"title": "Renamed"}
    if resource == "thread":
        fields["anchor"] = {"line": 2}
    forwarded = {**fields, **({"thread_id": "thread-1"} if resource == "reply" else {})}
    edited = await client.post(
        path,
        json={"pr_url": _LABELS_PR_URL, **fields, "session_id": "untrusted"},
        headers={"X-Forwarded-Email": caller},
    )

    assert edited.status_code == expected, edited.text
    expected_posts = [
        (path, {"pr_url": _LABELS_PR_URL, **({"body": None} if not comment else {}), **forwarded})
    ]
    assert runner_client.posts == ([] if expected == 403 else expected_posts)


@pytest.mark.asyncio
async def test_pr_attachment_upload_refuses_viewers_before_the_runner(
    client: httpx.AsyncClient, runner_client: _RecordingRunnerClient
) -> None:
    """An upload lands on the provider as the host's account, so viewers cannot send one."""
    uploaded = await client.post(
        _ATTACHMENTS_PATH,
        data={"pr_url": _LABELS_PR_URL},
        files={"file": ("shot.png", b"\x89PNG", "image/png")},
        headers={"X-Forwarded-Email": "viewer@example.com"},
    )

    assert uploaded.status_code == 403
    assert runner_client.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,body",
    [
        (_LABELS_PATH, {"pr_url": _LABELS_PR_URL, "add": ["bug"]}),
        (_REVIEWERS_PATH, {"pr_url": _LABELS_PR_URL, "add": [_REVIEWER]}),
        (_DETAILS_PATH, {"pr_url": _LABELS_PR_URL, "title": "Renamed"}),
        (_COMMENTS_PATH, {"pr_url": _LABELS_PR_URL, "body": "Hello"}),
        (_REVIEW_REPLY_PATH, {"pr_url": _LABELS_PR_URL, "body": "Hello"}),
        (_MERGE_PATH, _MERGE_BODY),
        (_MERGE_AS_PATH, _MERGE_AS_BODY),
        (_DISABLE_AUTO_MERGE_PATH, {"pr_url": _LABELS_PR_URL}),
    ],
    ids=[
        "labels",
        "reviewers",
        "details",
        "comments",
        "reply",
        "merge",
        "merge-as",
        "disable-auto-merge",
    ],
)
async def test_pr_edit_requires_a_json_body(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    path: str,
    body: dict[str, object],
) -> None:
    """A cross-site form post cannot act with the host's account."""
    resp = await client.post(
        path,
        content=json.dumps(body),
        headers={"X-Forwarded-Email": "real-owner@example.com", "Content-Type": "text/plain"},
    )

    assert resp.status_code == 415, resp.text
    assert runner_client.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user", "status"),
    [
        ("viewer@example.com", 403),
        # Comment is stored as 5, above Owner's 4, but isn't ownership.
        ("commenter@example.com", 403),
        ("owner@example.com", 403),  # an edit collaborator, despite the name
        ("manager@example.com", 403),
        # The owner passes the gate; this harness has no connected host to offer.
        ("real-owner@example.com", 404),
    ],
)
async def test_workspace_direct_access_is_owner_only(
    client: httpx.AsyncClient, user: str, status: int
) -> None:
    """A direct-access token reads the workspace with no per-read server check,
    so only the session owner may get one."""
    resp = await client.post(
        "/v1/sessions/conv_share/workspace/direct-access", headers={"X-Forwarded-Email": user}
    )

    assert resp.status_code == status, resp.text
    if status == 404:
        assert "host is not connected" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("session", "passes"), [("conv_share", False), ("conv_open", True)])
@pytest.mark.parametrize(
    "method",
    [
        "ReadFile",
        "StatPath",
        "ReadLinkText",
        "SearchFiles",
        "SearchText",
        "ResolveWorkingCopyBase",
        "ListWorkingCopyChanges",
        "ReadBaseFile",
        "ReadComparisonPatch",
        "ListRepositoryRefs",
        "ListBranchCommits",
        "ResolveRepositoryContext",
    ],
)
async def test_workspace_api_follows_the_file_read_gate(
    client: httpx.AsyncClient, session: str, passes: bool, method: str
) -> None:
    """A view-only collaborator reads the workspace API only where files are shared."""
    streaming = method in ("ReadFile", "SearchText", "ReadBaseFile", "ReadComparisonPatch")
    resp = await client.post(
        f"/v1/sessions/{session}/workspace"
        f"/omnigent.api.workspace.v1alpha1.WorkspaceService/{method}",
        headers={
            "X-Forwarded-Email": "viewer@example.com",
            "Content-Type": "application/connect+json" if streaming else "application/json",
        },
        # A stream takes one enveloped Connect message; a unary call, the bare message.
        content=b"\x00\x00\x00\x00\x02{}" if streaming else b"{}",
    )

    if not passes:
        assert resp.status_code == 403, resp.text
        return
    # Past the gate; this harness has no host, so the call ends with that error. A
    # stream reports it in its body, a unary call as its status.
    assert resp.status_code == (200 if streaming else 503), resp.text
    assert b"unavailable" in resp.content


@pytest.mark.asyncio
@pytest.mark.parametrize(("session", "passes"), [("conv_share", False), ("conv_open", True)])
@pytest.mark.parametrize(
    "method",
    [
        "ResolveWorkingCopyBase",
        "ListWorkingCopyChanges",
        "ReadBaseFile",
        "ReadComparisonPatch",
        "ListRepositoryRefs",
        "ListBranchCommits",
    ],
)
async def test_workspace_api_gates_a_repository_folder_like_the_workspace(
    client: httpx.AsyncClient, session: str, passes: bool, method: str
) -> None:
    """Naming a folder inside the workspace needs the same file read gate, and no other."""
    body = b'{"repository": ".worktrees/feature"}'
    streaming = method in ("ReadBaseFile", "ReadComparisonPatch")
    resp = await client.post(
        f"/v1/sessions/{session}/workspace"
        f"/omnigent.api.workspace.v1alpha1.WorkspaceService/{method}",
        headers={
            "X-Forwarded-Email": "viewer@example.com",
            "Content-Type": "application/connect+json" if streaming else "application/json",
        },
        content=connect_frame(body) if streaming else body,
    )

    if not passes:
        assert resp.status_code == 403, resp.text
        return
    assert resp.status_code == (200 if streaming else 503), resp.text
    assert b"unavailable" in resp.content


_PR_BROWSE_READS = [
    "ListPullRequestFiles",
    "GetPullRequestDiff",
    "ListPullRequestCommits",
    "GetCommitDiff",
    "ComparePullRequestRange",
    "ListReviewThreads",
]


# One owner method per way through the route, each valid for the server so a call past
# the gate reaches the missing host. The host-side gate table test pins every other one.
_PR_OWNER_METHOD_CASES = {
    # A change.
    "CreateComment": {"body": "Looks good"},
    # A read that only feeds a change control.
    "ListLabels": {},
    # A batch names its pull requests in its list, not in ``prUrl``.
    "EnableAutoMerge": {
        "pullRequests": [
            {
                "prUrl": "https://github.com/example/app/pull/7",
                "mergeMethod": "squash",
                "expectedHeadOid": "a" * 40,
            }
        ]
    },
    # The owner alone gets the larger read limit; JSON carries the bytes base64-encoded.
    "UploadAttachment": {"name": "shot.png", "content": "iVBORw0KGgo="},
    # The owner stream.
    "ReadPullRequestImage": {
        "imageUrl": "https://github.com/user-attachments/assets/0f1e2d3c-aaaa"
    },
}


def test_the_owner_method_cases_are_owner_methods() -> None:
    assert set(_PR_OWNER_METHOD_CASES) <= _PULL_REQUEST_OWNER_METHODS
    assert set(_PR_OWNER_METHOD_CASES) >= _PULL_REQUEST_OWNER_STREAMS


def _pull_request_call_passes(method: str, caller: str | None, session: str) -> int:
    """The status a pull request call gets: 503 past the gate (no host here), else a refusal."""
    if caller is None:
        return 401
    if caller == "manager@example.com" and session == "conv_open":
        return 404  # No grant on this session: it isn't revealed.
    if method == "GetPullRequest" or method in _PULL_REQUEST_OWNER_METHODS:
        # Its overview carries the host account's identities: the owner grant only, no admin.
        return 503 if caller == "real-owner@example.com" else 403
    if method in _PR_BROWSE_READS and caller == "viewer@example.com" and session == "conv_share":
        return 403
    return 503


_PR_GATE_CALLERS = (
    "real-owner@example.com",
    "owner@example.com",
    "manager@example.com",
    "viewer@example.com",
    "admin@example.com",
    None,
)


@pytest.mark.asyncio
async def test_workspace_api_pull_request_reads_keep_their_rest_gates(
    client: httpx.AsyncClient, subtests: Any
) -> None:
    """Each read has its REST route's gate; GetPullRequest is the owner's alone for now."""
    for method in ["GetPullRequest", *_PR_BROWSE_READS, "ListReviewThreadComments"]:
        for caller in _PR_GATE_CALLERS:
            for session in ("conv_share", "conv_open"):
                with subtests.test(method=method, caller=caller, session=session):
                    # Give each request its own runner call logs.
                    set_runner_router(_FakeRunnerRouter(_RecordingRunnerClient()))
                    headers = {"Content-Type": "application/json"}
                    if caller is not None:
                        headers["X-Forwarded-Email"] = caller
                    resp = await client.post(
                        f"/v1/sessions/{session}/workspace"
                        f"/omnigent.api.workspace.v1alpha1.WorkspaceService/{method}",
                        headers=headers,
                        content=b'{"prUrl": "https://github.com/example/app/pull/7"}',
                    )

                    assert resp.status_code == _pull_request_call_passes(
                        method, caller, session
                    ), resp.text
                    if resp.status_code == 503:
                        assert b"unavailable" in resp.content


@pytest.mark.asyncio
async def test_workspace_api_refuses_every_owner_method_to_anyone_but_the_owner(
    client: httpx.AsyncClient, subtests: Any
) -> None:
    """The route refuses each owner method before reading its body, so a new one is covered too."""
    callers = (
        "owner@example.com",  # an edit collaborator, despite the name
        "manager@example.com",
        "viewer@example.com",
        "admin@example.com",
    )
    for method in sorted(_PULL_REQUEST_OWNER_METHODS):
        for caller in callers:
            with subtests.test(method=method, caller=caller):
                resp = await client.post(
                    "/v1/sessions/conv_share/workspace"
                    f"/omnigent.api.workspace.v1alpha1.WorkspaceService/{method}",
                    headers={"X-Forwarded-Email": caller, "Content-Type": "application/json"},
                    content=b"{}",
                )

                assert resp.status_code == 403, resp.text
                assert "Only the session's owner can use this" in resp.text


@pytest.mark.asyncio
async def test_workspace_api_pull_request_changes_are_the_session_owners_alone(
    client: httpx.AsyncClient, subtests: Any
) -> None:
    """They act as the host's account, so no editor or admin makes them, as on REST."""
    for method, fields in _PR_OWNER_METHOD_CASES.items():
        for caller in _PR_GATE_CALLERS:
            for session in ("conv_share", "conv_open"):
                with subtests.test(method=method, caller=caller, session=session):
                    # Give each request its own runner call logs.
                    set_runner_router(_FakeRunnerRouter(_RecordingRunnerClient()))
                    headers = {"Content-Type": "application/json"}
                    if caller is not None:
                        headers["X-Forwarded-Email"] = caller
                    named = "pullRequests" in fields
                    pr_url = {} if named else {"prUrl": "https://github.com/example/app/pull/7"}
                    content = json.dumps({**pr_url, **fields}).encode()
                    expected = _pull_request_call_passes(method, caller, session)
                    if method in _PULL_REQUEST_OWNER_STREAMS:
                        content = connect_frame(content)
                        headers["Content-Type"] = "application/connect+json"
                        # A stream past the gate ends with its error inside a 200 answer.
                        expected = 200 if expected == 503 else expected
                    resp = await client.post(
                        f"/v1/sessions/{session}/workspace"
                        f"/omnigent.api.workspace.v1alpha1.WorkspaceService/{method}",
                        headers=headers,
                        content=content,
                    )

                    assert resp.status_code == expected, resp.text
                    if resp.status_code == 403:
                        assert "Only the session's owner can use this" in resp.text
                    if expected in (200, 503):
                        assert b"unavailable" in resp.content


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["Bogus", "ListDirectory"])
async def test_workspace_api_refuses_a_method_it_has_no_gate_for(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A method the service serves but the gate table leaves out is refused, not served."""
    from omnigent.server import workspace_access

    gates = {name: gate for name, gate in workspace_access.METHOD_GATES.items() if name != method}
    monkeypatch.setattr(workspace_access, "METHOD_GATES", gates)
    resp = await client.post(
        "/v1/sessions/conv_open/workspace"
        f"/omnigent.api.workspace.v1alpha1.WorkspaceService/{method}",
        headers={
            "X-Forwarded-Email": "real-owner@example.com",
            "Content-Type": "application/json",
        },
        content=b"{}",
    )

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Unknown workspace method"
