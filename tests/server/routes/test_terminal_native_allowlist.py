"""The harness allowlist applies to every native terminal create, not only owner bootstraps.

A terminal named after a native coding agent, requested with the native-ensure
marker and ``session_key="main"``, makes the runner start that agent's native
harness. A collaborator who is not the owner skips the owner bootstrap path, so
the allowlist must also hold on the declared-terminal path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.runtime import _globals, set_runner_client, set_runner_router
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes.sessions import create_sessions_router
from tests.server.routes.test_terminal_native_bootstrap_owner_gate import (
    _TERMINALS_PATH,
    _FakeRunnerRouter,
    _RecordingRunnerClient,
    _StubAgentStore,
    _StubConversationStore,
    _StubPermissionStore,
)

_CURSOR_ENSURE_BODY = {"terminal": "cursor", "session_key": "main", "ensure_native_terminal": True}


@pytest.fixture
def runner_client() -> Iterator[_RecordingRunnerClient]:
    prior_client = _globals._runner_client
    prior_router = _globals._runner_router
    set_runner_client(None)
    client = _RecordingRunnerClient()
    set_runner_router(_FakeRunnerRouter(client))  # type: ignore[arg-type]
    yield client
    set_runner_client(prior_client)
    set_runner_router(prior_router)


@pytest.fixture
def policy() -> dict[str, Any]:
    return {"allowed": None}


@pytest.fixture
def app(
    runner_client: _RecordingRunnerClient,
    policy: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> FastAPI:
    del runner_client
    conv_store = _StubConversationStore()
    conv_store.add("conv_share")
    # The session itself runs an allowed harness; only the requested terminal differs.
    conv = conv_store.get_conversation("conv_share")
    assert conv is not None
    conv.harness_override = "claude-native"
    perm_store = _StubPermissionStore()
    perm_store.add_grant("owner@example.com", "conv_share", LEVEL_OWNER)
    perm_store.add_grant("editor@example.com", "conv_share", LEVEL_EDIT)
    # The session's agent declares a terminal named after the cursor native agent.
    spec = SimpleNamespace(name="custom-agent", terminals={"cursor": {"command": "cursor"}})
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._load_agent_spec_for_session",
        lambda *_a, **_kw: spec,
    )

    application = FastAPI()
    application.state.allowed_harnesses = lambda: policy["allowed"]

    @application.exception_handler(OmnigentError)
    async def _handle_omnigent_error(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    application.include_router(
        create_sessions_router(
            conv_store,  # type: ignore[arg-type]
            _StubAgentStore(),  # type: ignore[arg-type]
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
async def test_editor_native_terminal_for_disallowed_harness_is_refused(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    policy: dict[str, Any],
) -> None:
    """An editor cannot start a disallowed native harness through a declared terminal."""
    policy["allowed"] = ["claude-native"]
    resp = await client.post(
        _TERMINALS_PATH,
        json=_CURSOR_ENSURE_BODY,
        headers={"X-Forwarded-Email": "editor@example.com"},
    )

    assert resp.status_code == 400, resp.text
    assert "cursor-native" in resp.text, resp.text
    assert runner_client.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [None, ["claude-native", "cursor-native"]])
async def test_editor_native_terminal_for_allowed_harness_reaches_runner(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    policy: dict[str, Any],
    allowed: list[str] | None,
) -> None:
    """Unrestricted, or with the harness allowed, the declared terminal is forwarded as before."""
    policy["allowed"] = allowed
    resp = await client.post(
        _TERMINALS_PATH,
        json=_CURSOR_ENSURE_BODY,
        headers={"X-Forwarded-Email": "editor@example.com"},
    )

    assert resp.status_code == 200, resp.text
    assert runner_client.posts == [(_TERMINALS_PATH, _CURSOR_ENSURE_BODY)]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_key", ["main", "s1"])
async def test_ordinary_terminal_sharing_a_native_name_is_not_refused(
    client: httpx.AsyncClient,
    runner_client: _RecordingRunnerClient,
    policy: dict[str, Any],
    session_key: str,
) -> None:
    """A declared terminal that only shares a native agent's name launches no native harness.

    Without the native-ensure marker the runner opens the declared terminal, so the
    allowlist does not refuse it even when the same-named native harness is excluded.
    """
    policy["allowed"] = ["claude-native"]
    body = {"terminal": "cursor", "session_key": session_key}
    resp = await client.post(
        _TERMINALS_PATH,
        json=body,
        headers={"X-Forwarded-Email": "editor@example.com"},
    )

    assert resp.status_code == 200, resp.text
    assert runner_client.posts == [(_TERMINALS_PATH, body)]
