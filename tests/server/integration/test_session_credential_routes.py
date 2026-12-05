"""Routes that act as a session refuse another session on the same runner.

Otto and a worker session share one runner, so the runner's token speaks for both. The
worker's agent holds that token and tries to act as Otto; Otto's own harness presents Otto's
credential. The six routes Pi's extension calls take the credential in place of the token;
nothing else changes on them.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

from omnigent.automations_availability import MCP_PIN_HEADER
from omnigent.db.db_models import current_workspace_id
from omnigent.mcp_selection import MCP_SELECTION_HEADER
from omnigent.runner.identity import (
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
    SESSION_CREDENTIALS_CAPABILITY_HEADER,
    token_bound_runner_id,
)
from omnigent.server.session_credentials import (
    derive_session_credential,
    session_credential_secret,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.integration.test_assistant_diversion import (
    _AGENT_WRITES,
    _INJECTED,
    _Assistants,
    _texts,
)
from tests.server.integration.test_assistant_diversion import auth_app as auth_app
from tests.server.integration.test_assistant_diversion import (
    orchestration_environment as orchestration_environment,
)
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)
from tests.server.integration.test_sessions_permissions import _create_session_as

_TOKEN = "shared-runner-token"
_BRIDGE_ID = "omnigent.claude_native.bridge_id"


def _credential(conversations: SqlAlchemyConversationStore, session_id: str) -> str:
    state = conversations.session_credential_state(session_id)
    assert state is not None and state.runner_id is not None
    return derive_session_credential(
        session_credential_secret(),
        workspace_id=current_workspace_id(),
        session_id=session_id,
        runner_id=state.runner_id,
        epoch=state.epoch,
    )


@pytest.fixture
async def shared(
    auth_client: Any,
    auth_app: FastAPI,
    db_uri: str,
) -> SimpleNamespace:
    """Alice's Otto and a worker session on one runner; Otto needs its credential."""
    otto = (await _create_session_as(auth_client, "", "alice", title="Otto"))["id"]
    worker = (await _create_session_as(auth_client, "", "alice", title="worker"))["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    for session in (otto, worker):
        assert conversations.set_runner_id(session, token_bound_runner_id(_TOKEN))
    conversations.mark_requires_session_credential(otto)
    auth_client.headers.update({"X-Forwarded-Email": "alice"})
    auth_app.state.assistant_sessions = _Assistants("alice", otto)
    return SimpleNamespace(
        otto=otto,
        worker=worker,
        credentials={
            "otto": _credential(conversations, otto),
            "worker": _credential(conversations, worker),
        },
    )


def _headers(shared: SimpleNamespace, *, token: bool, credential: str | None) -> dict[str, str]:
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN} if token else {}
    if credential is not None:
        headers[SESSION_CREDENTIAL_HEADER] = shared.credentials[credential]
    return headers


_ATTEMPTS = {
    "token only": {"token": True, "credential": None},
    "token and the worker's credential": {"token": True, "credential": "worker"},
    "token and Otto's credential": {"token": True, "credential": "otto"},
    "Otto's credential only": {"token": False, "credential": "otto"},
}
_ALLOWED = {"token and Otto's credential", "Otto's credential only"}


@pytest.mark.parametrize("attempt", list(_ATTEMPTS))
async def test_only_ottos_own_runner_writes_its_transcript(
    auth_client: Any, db_uri: str, shared: SimpleNamespace, attempt: str
) -> None:
    response = await auth_client.post(
        f"/v1/sessions/{shared.otto}/events",
        headers=_headers(shared, **_ATTEMPTS[attempt]),
        json=_AGENT_WRITES["external_assistant_message"],
    )

    if attempt in _ALLOWED:
        assert response.status_code == 202, response.text
        assert _INJECTED in _texts(db_uri, shared.otto)
    else:
        assert response.status_code == 403, response.text
        assert _INJECTED not in _texts(db_uri, shared.otto)


_SESSION_ROUTES = {
    "mcp": ("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
    "policy evaluate": (
        "/policies/evaluate",
        {"event": {"type": "PHASE_TOOL_RESULT", "data": {"tool_name": "Read"}}},
    ),
    "route-turn": ("/hooks/route-turn", {"harness": "claude", "prompt": "hello"}),
    "extension-ui": ("/hooks/pi-extension-ui", {"method": "notify", "message": "hi"}),
}


@pytest.mark.parametrize("route", list(_SESSION_ROUTES))
async def test_a_route_acting_as_otto_refuses_another_sessions_credential(
    auth_client: Any, shared: SimpleNamespace, route: str
) -> None:
    path, body = _SESSION_ROUTES[route]

    refused = await auth_client.post(
        f"/v1/sessions/{shared.otto}{path}",
        headers=_headers(shared, token=True, credential="worker"),
        json=body,
    )
    missing = await auth_client.post(
        f"/v1/sessions/{shared.otto}{path}",
        headers=_headers(shared, token=True, credential=None),
        json=body,
    )
    own = await auth_client.post(
        f"/v1/sessions/{shared.otto}{path}",
        headers=_headers(shared, token=True, credential="otto"),
        json=body,
    )

    assert refused.status_code == 403, refused.text
    assert missing.status_code == 403, missing.text
    assert "credential" in refused.text
    assert own.status_code != 403 or "credential" not in own.text, own.text


@pytest.mark.parametrize("attempt", list(_ATTEMPTS))
async def test_only_ottos_runner_writes_its_runner_owned_labels(
    auth_client: Any, shared: SimpleNamespace, attempt: str
) -> None:
    response = await auth_client.patch(
        f"/v1/sessions/{shared.otto}",
        headers=_headers(shared, **_ATTEMPTS[attempt]),
        json={"labels": {_BRIDGE_ID: "bridge-1"}},
    )

    assert response.status_code == (200 if attempt in _ALLOWED else 403), response.text


async def test_a_credential_adds_nothing_to_a_reserved_label_write(
    auth_client: Any, shared: SimpleNamespace
) -> None:
    body = {"labels": {"omnigent.assistant": "1"}}
    path = f"/v1/sessions/{shared.otto}"

    with_token = await auth_client.patch(
        path, headers=_headers(shared, token=True, credential=None), json=body
    )
    with_credential = await auth_client.patch(
        path, headers=_headers(shared, token=False, credential="otto"), json=body
    )

    assert with_token.status_code >= 400
    assert (with_credential.status_code, with_credential.json()) == (
        with_token.status_code,
        with_token.json(),
    )


async def test_an_older_runner_cannot_load_a_session_that_needs_a_credential(
    auth_client: Any, shared: SimpleNamespace
) -> None:
    fetch = {MCP_SELECTION_HEADER: "1", MCP_PIN_HEADER: "1", RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}

    older = await auth_client.get(f"/v1/sessions/{shared.otto}/agent/contents", headers=fetch)
    current = await auth_client.get(
        f"/v1/sessions/{shared.otto}/agent/contents",
        headers={**fetch, SESSION_CREDENTIALS_CAPABILITY_HEADER: "1"},
    )
    # An ordinary session on the same runner, never marked, still loads on the older runner.
    ordinary = await auth_client.get(f"/v1/sessions/{shared.worker}/agent/contents", headers=fetch)

    assert older.status_code == 409, older.text
    assert "prove which session" in older.text
    assert current.status_code == 200, current.text
    assert ordinary.status_code == 200, ordinary.text
