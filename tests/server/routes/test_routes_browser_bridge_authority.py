"""The embedded-browser bridge admits only the session's bound runner and its owner.

Each end accepts only the caller that holds it: ``action_request`` from the bound
runner, and ``action_claim`` / ``action_result`` from the session owner. Other
callers are refused while the authority is enforced, and only counted otherwise.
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
from omnigent.server.routes.sessions import routes_browser
from omnigent.server.routes.sessions.routes_browser import register_browser_routes
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements

OWNER = {"X-Forwarded-Email": "owner@example.com"}
EDITOR = {"X-Forwarded-Email": "editor@example.com"}
RUNNER_TOKEN = "bound-runner-token"
OTHER_RUNNER_TOKEN = "another-runner-token"


@pytest.fixture(autouse=True)
def _multi_user_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests run with the local single-user marker set; these tests need a multi-user server.

    The authority is enforced unless a test turns it off.
    """
    monkeypatch.setattr(browser_bridge_authority, "local_single_user_enabled", lambda: False)
    monkeypatch.setenv(browser_bridge_authority.ENFORCED_ENV, "1")


def _bridge(tmp_path: Path, *, with_permissions: bool = True) -> tuple[TestClient, str]:
    """The real browser routes over real stores: an owner, an editor and a bound runner."""
    uri = f"sqlite:///{tmp_path / 'bridge.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    conversation = conversations.create_conversation()
    assert conversations.set_runner_id(conversation.id, token_bound_runner_id(RUNNER_TOKEN))
    permissions = None
    if with_permissions:
        permissions = SqlAlchemyPermissionStore(uri)
        for user in ("owner@example.com", "editor@example.com"):
            permissions.ensure_user(user)
        permissions.grant("owner@example.com", conversation.id, LEVEL_OWNER)
        permissions.grant("editor@example.com", conversation.id, LEVEL_EDIT)
    router = APIRouter()
    register_browser_routes(
        router,
        conversation_store=conversations,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False)
        if with_permissions
        else None,
        permission_store=permissions,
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


def test_an_editor_cannot_request_a_browser_action(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path)

    response = _request_action(client, session_id, EDITOR)

    assert response.status_code == 403, response.text
    assert "runner" in response.json()["error"]


def test_the_owner_cannot_request_a_browser_action_without_the_runner_token(
    tmp_path: Path,
) -> None:
    client, session_id = _bridge(tmp_path)

    assert _request_action(client, session_id, OWNER).status_code == 403


def test_another_runners_token_cannot_request_a_browser_action(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path)

    response = _request_action(
        client, session_id, {**OWNER, RUNNER_TUNNEL_TOKEN_HEADER: OTHER_RUNNER_TOKEN}
    )

    assert response.status_code == 403, response.text


def test_the_bound_runner_requests_a_browser_action(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path)

    response = _request_action(
        client, session_id, {**OWNER, RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN}
    )

    # Admitted: with no desktop app subscribed, the bridge answers that no renderer took it.
    assert response.status_code == 200, response.text
    assert response.json() == _BROWSER_ACTION_NO_RENDERER_RESULT


@pytest.mark.parametrize("route", ["action_claim", "action_result"])
def test_an_editor_cannot_claim_or_resolve_a_browser_action(tmp_path: Path, route: str) -> None:
    client, session_id = _bridge(tmp_path)

    response = client.post(
        f"/sessions/{session_id}/browser/{route}/baction_unknown",
        json={"claim_token": "guess", "result": {"text": "forged"}},
        headers=EDITOR,
    )

    assert response.status_code == 403, response.text
    assert "session owner" in response.json()["error"]


def test_the_owner_claims_a_browser_action(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path)

    response = client.post(
        f"/sessions/{session_id}/browser/action_claim/baction_unknown", headers=OWNER
    )

    # Admitted: an unknown action has nothing to claim.
    assert response.status_code == 200, response.text
    assert response.json() == {"claimed": False}


def test_the_owner_result_reaches_the_claim_token_check(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path)

    response = client.post(
        f"/sessions/{session_id}/browser/action_result/baction_unknown",
        json={"claim_token": "guess", "result": {}},
        headers=OWNER,
    )

    # Past the owner check: refused for the claim token, as before.
    assert response.status_code == 403, response.text
    assert "claim_token" in response.json()["error"]


def test_refusals_are_counted_and_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded, logged = _record_refusals(monkeypatch)
    client, session_id = _bridge(tmp_path)

    _request_action(client, session_id, EDITOR)
    client.post(f"/sessions/{session_id}/browser/action_claim/baction_unknown", headers=EDITOR)

    assert recorded == [
        (browser_bridge_authority.ROUTE_ACTION_REQUEST, True),
        (browser_bridge_authority.ROUTE_ACTION_CLAIM, True),
    ]
    assert "not the session's bound runner" in logged[0]
    assert "not the session owner" in logged[1]


@pytest.mark.parametrize("value", [None, "", "0", "false"])
def test_unenforced_authority_only_counts_other_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(browser_bridge_authority.ENFORCED_ENV)
    else:
        monkeypatch.setenv(browser_bridge_authority.ENFORCED_ENV, value)
    recorded, logged = _record_refusals(monkeypatch)
    client, session_id = _bridge(tmp_path)

    request = _request_action(client, session_id, EDITOR)
    claim = client.post(
        f"/sessions/{session_id}/browser/action_claim/baction_unknown", headers=EDITOR
    )
    result = client.post(
        f"/sessions/{session_id}/browser/action_result/baction_unknown",
        json={"claim_token": "guess", "result": {}},
        headers=EDITOR,
    )

    # Each request goes on as it did before the check.
    assert request.status_code == 200, request.text
    assert request.json() == _BROWSER_ACTION_NO_RENDERER_RESULT
    assert claim.status_code == 200, claim.text
    assert claim.json() == {"claimed": False}
    assert result.status_code == 403, result.text
    assert "claim_token" in result.json()["error"]
    assert recorded == [
        (browser_bridge_authority.ROUTE_ACTION_REQUEST, False),
        (browser_bridge_authority.ROUTE_ACTION_CLAIM, False),
        (browser_bridge_authority.ROUTE_ACTION_RESULT, False),
    ]
    assert all("enforced=False" in line for line in logged)


def _record_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[str, bool]], list[str]]:
    """Capture the counted (route, enforced) pairs and the logged lines."""
    recorded: list[tuple[str, bool]] = []
    logged: list[str] = []

    class _RecordingLogger:
        def info(self, message: str, *args: object) -> None:
            logged.append(message % args)

    def record(route: str, *, enforced: bool) -> None:
        recorded.append((route, enforced))

    monkeypatch.setattr(browser_bridge_authority, "record_unauthorized_caller", record)
    monkeypatch.setattr(routes_browser, "_logger", _RecordingLogger())
    return recorded, logged


def test_a_server_without_a_permission_store_has_one_owner(tmp_path: Path) -> None:
    client, session_id = _bridge(tmp_path, with_permissions=False)

    claim = client.post(f"/sessions/{session_id}/browser/action_claim/baction_unknown")
    request = _request_action(client, session_id, {})

    assert claim.status_code == 200, claim.text
    assert claim.json() == {"claimed": False}
    # The runner check still applies: owning the one user does not make a caller the runner.
    assert request.status_code == 403, request.text


def test_local_single_user_mode_counts_every_caller_as_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_bridge_authority, "local_single_user_enabled", lambda: True)
    uri = f"sqlite:///{tmp_path / 'bridge.db'}"

    assert browser_bridge_authority.is_owner(
        "editor@example.com",
        None,
        auth_provider=None,
        permission_store=SqlAlchemyPermissionStore(uri),
    )


def test_authority_reads_load_no_labels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Without a permission store the access check returns no session, so the runner check
    # reads it. That read loads no labels, and the owner check reads nothing at all.
    client, session_id = _bridge(tmp_path, with_permissions=False)
    reads: list[tuple[str, ...] | None] = []
    real_get = SqlAlchemyConversationStore.get_conversation

    def recording_get(self, conversation_id, *, label_keys=None):
        reads.append(label_keys)
        return real_get(self, conversation_id, label_keys=label_keys)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", recording_get)

    claim = client.post(f"/sessions/{session_id}/browser/action_claim/baction_unknown")
    assert claim.status_code == 200, claim.text
    assert reads == []

    response = _request_action(client, session_id, {RUNNER_TUNNEL_TOKEN_HEADER: RUNNER_TOKEN})
    assert response.status_code == 200, response.text
    assert reads == [()]


@pytest.mark.parametrize("caller", [OWNER, EDITOR], ids=["owner", "editor"])
@pytest.mark.parametrize("route", ["action_claim", "action_result"])
def test_owner_check_reuses_the_grant_the_access_check_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, caller: dict[str, str]
) -> None:
    monkeypatch.delenv(browser_bridge_authority.ENFORCED_ENV)
    client, session_id = _bridge(tmp_path)

    with recorded_statements(f"sqlite:///{tmp_path / 'bridge.db'}") as statements:
        client.post(
            f"/sessions/{session_id}/browser/{route}/baction_unknown",
            json={"claim_token": "guess", "result": {}},
            headers=caller,
        )

    grant_reads = [sql for sql in statements if "session_permissions" in sql]
    assert len(grant_reads) == 1, grant_reads
