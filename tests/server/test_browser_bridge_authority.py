"""The embedded-browser bridge belongs to a session's bound runner and its owner.

A session editor who posts to the bridge directly would skip the runner's policy
and reach the owner's browser. With enforcement on, ``action_request`` is the
bound runner's and ``action_claim`` / ``action_result`` are the owner's; with it
off (the default) the routes behave as before.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server import browser_bridge_authority
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes._sessions.common import _BROWSER_ACTION_NO_RENDERER_RESULT
from omnigent.server.routes.sessions.routes_browser import register_browser_routes
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

OWNER = {"X-Forwarded-Email": "owner@example.com"}
EDITOR = {"X-Forwarded-Email": "editor@example.com"}
RUNNER_TOKEN = "bound-runner-token"
OTHER_RUNNER_TOKEN = "another-runner-token"


@pytest.fixture(autouse=True)
def _multi_user_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployed multi-user server: the suite-wide single-user marker makes everyone the owner."""
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)


def _bridge(tmp_path: Path, *, enforced: bool) -> tuple[TestClient, str]:
    """The real browser routes over real stores, with one owner, one editor and a bound runner."""
    uri = f"sqlite:///{tmp_path / 'bridge.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    conversation = conversations.create_conversation(workspace=str(tmp_path))
    conversations.set_runner_id(conversation.id, token_bound_runner_id(RUNNER_TOKEN))
    permissions.grant("owner@example.com", conversation.id, LEVEL_OWNER)
    permissions.grant("editor@example.com", conversation.id, LEVEL_EDIT)
    router = APIRouter()
    register_browser_routes(
        router,
        conversation_store=conversations,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
        browser_bridge_authority_enforced=lambda: enforced,
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def bridge_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router)
    return TestClient(app), conversation.id


def _request_action(client: TestClient, session_id: str, headers: dict[str, str]):
    return client.post(
        f"/sessions/{session_id}/browser/action_request",
        json={"action": "snapshot", "args": {}},
        headers=headers,
    )


def test_an_editor_cannot_request_a_browser_action_when_enforced(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path, enforced=True)

    response = _request_action(client, session_id, EDITOR)

    assert response.status_code == 403, response.text
    assert "runner" in response.json()["error"]


def test_the_owner_cannot_request_a_browser_action_without_the_runner_token_when_enforced(
    tmp_path: Path,
) -> None:
    client, session_id = _bridge(tmp_path, enforced=True)

    assert _request_action(client, session_id, OWNER).status_code == 403


def test_another_runners_token_cannot_request_a_browser_action_when_enforced(
    tmp_path: Path,
) -> None:
    client, session_id = _bridge(tmp_path, enforced=True)

    response = _request_action(
        client, session_id, {**OWNER, RUNNER_TUNNEL_TOKEN_HEADER: OTHER_RUNNER_TOKEN}
    )

    assert response.status_code == 403, response.text


@pytest.mark.parametrize("enforced", [False, True])
def test_the_bound_runner_requests_a_browser_action(tmp_path: Path, enforced: bool) -> None:
    client, session_id = _bridge(tmp_path, enforced=enforced)

    response = _request_action(
        client, session_id, {**OWNER, RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN}
    )

    # Admitted: with no desktop app subscribed, the bridge answers that no renderer took it.
    assert response.status_code == 200, response.text
    assert response.json() == _BROWSER_ACTION_NO_RENDERER_RESULT


def test_an_editor_request_is_admitted_while_not_enforced(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path, enforced=False)

    response = _request_action(client, session_id, EDITOR)

    assert response.status_code == 200, response.text
    assert response.json() == _BROWSER_ACTION_NO_RENDERER_RESULT


@pytest.mark.parametrize("route", ["action_claim", "action_result"])
def test_an_editor_cannot_claim_or_resolve_a_browser_action_when_enforced(
    tmp_path: Path, route: str
) -> None:
    client, session_id = _bridge(tmp_path, enforced=True)

    response = client.post(
        f"/sessions/{session_id}/browser/{route}/baction_unknown",
        json={"claim_token": "guess", "result": {"text": "forged"}},
        headers=EDITOR,
    )

    assert response.status_code == 403, response.text
    assert "session owner" in response.json()["error"]


@pytest.mark.parametrize("enforced", [False, True])
def test_the_owner_claims_a_browser_action(tmp_path: Path, enforced: bool) -> None:
    client, session_id = _bridge(tmp_path, enforced=enforced)

    response = client.post(
        f"/sessions/{session_id}/browser/action_claim/baction_unknown", headers=OWNER
    )

    # Admitted: an unknown action has nothing to claim.
    assert response.status_code == 200, response.text
    assert response.json() == {"claimed": False}


def test_an_editor_claim_is_admitted_while_not_enforced(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path, enforced=False)

    response = client.post(
        f"/sessions/{session_id}/browser/action_claim/baction_unknown", headers=EDITOR
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"claimed": False}


def test_the_owner_result_reaches_the_claim_token_check(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path, enforced=True)

    response = client.post(
        f"/sessions/{session_id}/browser/action_result/baction_unknown",
        json={"claim_token": "guess", "result": {}},
        headers=OWNER,
    )

    # Past the owner check: refused for the claim token, as before.
    assert response.status_code == 403, response.text
    assert "claim_token" in response.json()["error"]


def test_enforcement_setting_is_read_per_request() -> None:
    assert browser_bridge_authority.is_enforced(None) is False
    assert browser_bridge_authority.is_enforced(True) is True
    assert browser_bridge_authority.is_enforced(lambda: True) is True
    assert browser_bridge_authority.is_enforced(lambda: False) is False


def test_a_server_without_a_permission_store_has_one_owner() -> None:
    assert browser_bridge_authority.is_session_owner("anyone@example.com", "conv_1", None) is True
