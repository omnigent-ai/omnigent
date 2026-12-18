"""The desktop Chrome binding route and the browser bridge's owner-only ``mac_chrome`` claim."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes import sessions as sessions_routes
from omnigent.stores.conversation_store import CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent
from tests.server.integration.test_browser_action_bridge import _drain_until_action_request

pytestmark = pytest.mark.asyncio

_OWNER = {"X-Forwarded-Email": "owner@example.com"}
_EDITOR = {"X-Forwarded-Email": "editor@example.com"}
_ADMIN = {"X-Forwarded-Email": "admin@example.com"}
_STRANGER = {"X-Forwarded-Email": "stranger@example.com"}
_ALL_ON = frozenset(
    {
        Feature.CHROME_BROWSER,
        Feature.DESKTOP_CHROME_BROWSER,
        Feature.DESKTOP_CHROME_BROWSER_AGENT_TOOLS,
    }
)
_MAC_CHROME = {"executor": "mac_chrome", "device_id": "device-1"}


def _registries() -> tuple[dict[str, Any], ...]:
    return (
        sessions_routes._browser_action_registry,
        sessions_routes._browser_action_claim_events,
        sessions_routes._browser_action_owners,
        sessions_routes._browser_action_claims,
        sessions_routes._browser_action_mac_chrome_devices,
    )


@pytest.fixture(autouse=True)
def _clean_browser_registries() -> Any:
    for registry in _registries():
        registry.clear()
    yield
    for registry in _registries():
        registry.clear()


@pytest_asyncio.fixture()
async def session_id(auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str) -> str:
    """A session owned by the owner, shared with an editor, on a server with an admin."""
    auth_app.state.feature_flags = FeatureFlags(_ALL_ON)
    agent = await create_test_agent(auth_client, user=_OWNER["X-Forwarded-Email"])
    created = await auth_client.post(
        "/v1/sessions", json={"agent_id": agent["id"]}, headers=_OWNER
    )
    assert created.status_code == 201, created.text
    session = created.json()["id"]
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (_EDITOR, _ADMIN, _STRANGER):
        permissions.ensure_user(user["X-Forwarded-Email"])
    permissions.grant(_EDITOR["X-Forwarded-Email"], session, LEVEL_EDIT)
    permissions.set_admin(_ADMIN["X-Forwarded-Email"], True)
    return session


def _set_flags(app: FastAPI, *features: Feature) -> None:
    app.state.feature_flags = FeatureFlags(frozenset(features))


def _binding_path(session: str) -> str:
    return f"/v1/sessions/{session}/resources/chrome_browser/desktop"


async def _bind(client: httpx.AsyncClient, session: str, device_id: str | None) -> None:
    response = await client.put(
        _binding_path(session), json={"device_id": device_id}, headers=_OWNER
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"device_id": device_id}


@pytest_asyncio.fixture()
async def parked(
    auth_client: httpx.AsyncClient, session_id: str
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Park one eligible action and yield its event; the test resolves or abandons it."""
    request_task, event = await _park(auth_client, session_id, eligible=True)
    yield session_id, event
    request_task.cancel()
    await asyncio.gather(request_task, return_exceptions=True)


async def _park(
    client: httpx.AsyncClient, session: str, *, eligible: bool | None
) -> tuple[asyncio.Task[httpx.Response], dict[str, Any]]:
    """Fire ``action_request`` as the runner would and return its published event."""
    subscribed = asyncio.Event()
    drain = asyncio.create_task(_drain_until_action_request(session, subscribed=subscribed))
    await subscribed.wait()
    body: dict[str, Any] = {"action": "navigate", "args": {"url": "https://example.com"}}
    if eligible is not None:
        body["mac_chrome_eligible"] = eligible
    request_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session}/browser/action_request", json=body, headers=_OWNER)
    )
    return request_task, await drain


async def _claim(
    client: httpx.AsyncClient,
    session: str,
    action_id: str,
    *,
    headers: dict[str, str] = _OWNER,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session}/browser/action_claim/{action_id}", json=body, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


# ── binding route ────────────────────────────────────────────────


async def test_owner_binds_reads_and_unbinds_a_device(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    path = _binding_path(session_id)
    assert (await auth_client.get(path, headers=_OWNER)).json() == {"device_id": None}

    await _bind(auth_client, session_id, "device-1")
    assert (await auth_client.get(path, headers=_OWNER)).json() == {"device_id": "device-1"}

    await _bind(auth_client, session_id, None)
    assert (await auth_client.get(path, headers=_OWNER)).json() == {"device_id": None}


@pytest.mark.parametrize(("headers", "status"), [(_EDITOR, 403), (_ADMIN, 403), (_STRANGER, 404)])
async def test_only_the_owner_reaches_the_binding(
    auth_client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    headers: dict[str, str],
    status: int,
) -> None:
    await _bind(auth_client, session_id, "device-1")
    path = _binding_path(session_id)

    assert (await auth_client.get(path, headers=headers)).status_code == status
    put = await auth_client.put(path, json={"device_id": "device-2"}, headers=headers)
    assert put.status_code == status
    labels = SqlAlchemyConversationStore(db_uri).get_labels(
        session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)
    )
    assert labels == {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: "device-1"}


@pytest.mark.parametrize(
    "features",
    [
        (),
        (Feature.CHROME_BROWSER,),
        # desktop_chrome_browser needs chrome_browser.
        (Feature.DESKTOP_CHROME_BROWSER, Feature.DESKTOP_CHROME_BROWSER_AGENT_TOOLS),
    ],
)
async def test_the_binding_route_is_not_found_while_the_flag_is_off(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    session_id: str,
    features: tuple[Feature, ...],
) -> None:
    _set_flags(auth_app, *features)
    path = _binding_path(session_id)

    assert (await auth_client.get(path, headers=_OWNER)).status_code == 404
    put = await auth_client.put(path, json={"device_id": "device-1"}, headers=_OWNER)
    assert put.status_code == 404


@pytest.mark.parametrize("device_id", ["", "-leading-dash", "has space", "x" * 129])
async def test_the_binding_refuses_a_malformed_device_id(
    auth_client: httpx.AsyncClient, session_id: str, device_id: str
) -> None:
    response = await auth_client.put(
        _binding_path(session_id), json={"device_id": device_id}, headers=_OWNER
    )
    assert response.status_code == 422, response.text


async def test_clients_cannot_write_the_binding_label(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    patched = await auth_client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: "device-9"}},
        headers=_OWNER,
    )
    assert patched.status_code == 400, patched.text
    bound = await auth_client.get(_binding_path(session_id), headers=_OWNER)
    assert bound.json() == {"device_id": None}


async def test_a_fork_is_not_bound(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    store = SqlAlchemyConversationStore(db_uri)

    fork = store.fork_conversation(session_id)
    assert store.get_labels(fork.id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)) == {}


# ── action_request event ─────────────────────────────────────────


async def test_an_eligible_action_carries_the_bound_device(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, eligible=True)
    request_task.cancel()
    await asyncio.gather(request_task, return_exceptions=True)

    assert event["mac_chrome_eligible"] is True
    assert event["bound_device"] == "device-1"


@pytest.mark.parametrize("eligible", [None, False])
async def test_an_ineligible_action_carries_no_device(
    auth_client: httpx.AsyncClient, session_id: str, eligible: bool | None
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, eligible=eligible)
    try:
        assert event["mac_chrome_eligible"] is False
        assert event["bound_device"] is None
        refused = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert refused == {"claimed": False, "refused": "not_eligible"}
    finally:
        request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)


async def test_with_agent_tools_off_the_event_reads_no_binding(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, session_id: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    _set_flags(auth_app, Feature.CHROME_BROWSER, Feature.DESKTOP_CHROME_BROWSER)
    request_task, event = await _park(auth_client, session_id, eligible=True)
    request_task.cancel()
    await asyncio.gather(request_task, return_exceptions=True)

    assert event["mac_chrome_eligible"] is True
    assert event["bound_device"] is None
    assert sessions_routes._browser_action_mac_chrome_devices == {}


# ── mac_chrome claim ─────────────────────────────────────────────


async def test_the_owners_bound_device_claims_and_resolves(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, eligible=True)
    claim = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
    assert claim["claimed"] is True

    result = await auth_client.post(
        f"/v1/sessions/{session_id}/browser/action_result/{event['action_id']}",
        json={"result": {"ok": True}, "claim_token": claim["claim_token"]},
        headers=_OWNER,
    )
    assert result.status_code == 202, result.text
    response = await request_task
    assert response.json() == {"ok": True}
    for registry in _registries():
        assert registry == {}


@pytest.mark.parametrize(
    ("headers", "body", "refused"),
    [
        (_EDITOR, _MAC_CHROME, "not_owner"),
        (_ADMIN, _MAC_CHROME, "not_owner"),
        (_OWNER, {"executor": "mac_chrome", "device_id": "device-2"}, "wrong_device"),
        (_OWNER, {"executor": "mac_chrome"}, "wrong_device"),
    ],
)
async def test_a_mac_chrome_claim_needs_the_owner_on_the_bound_device(
    auth_client: httpx.AsyncClient,
    session_id: str,
    headers: dict[str, str],
    body: dict[str, Any],
    refused: str,
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, eligible=True)
    try:
        claim = await _claim(
            auth_client, session_id, event["action_id"], headers=headers, body=body
        )
        assert claim == {"claimed": False, "refused": refused}
        # A refusal takes no lease: the bound device can still claim.
        winner = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert winner["claimed"] is True
    finally:
        request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)


async def test_a_mac_chrome_claim_on_an_unbound_session_is_refused(
    auth_client: httpx.AsyncClient, parked: tuple[str, dict[str, Any]]
) -> None:
    session, event = parked
    assert event["bound_device"] is None

    claim = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert claim == {"claimed": False, "refused": "not_bound"}


async def test_the_binding_is_read_when_the_action_is_issued(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    request_task, event = await _park(auth_client, session_id, eligible=True)
    try:
        await _bind(auth_client, session_id, "device-1")
        claim = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert claim == {"claimed": False, "refused": "not_bound"}
    finally:
        request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)


@pytest.mark.parametrize(
    "features",
    [
        (Feature.CHROME_BROWSER, Feature.DESKTOP_CHROME_BROWSER),
        (Feature.CHROME_BROWSER, Feature.DESKTOP_CHROME_BROWSER_AGENT_TOOLS),
        (Feature.DESKTOP_CHROME_BROWSER, Feature.DESKTOP_CHROME_BROWSER_AGENT_TOOLS),
    ],
)
async def test_a_mac_chrome_claim_is_refused_once_the_flags_turn_off(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    session_id: str,
    features: tuple[Feature, ...],
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, eligible=True)
    try:
        assert event["bound_device"] == "device-1"
        _set_flags(auth_app, *features)
        claim = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert claim == {"claimed": False, "refused": "turned_off"}
    finally:
        request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)


async def test_a_mac_chrome_claim_for_a_finished_action_takes_no_lease(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    claim = await _claim(auth_client, session_id, "baction_gone", body=_MAC_CHROME)
    assert claim == {"claimed": False}
    assert sessions_routes._browser_action_claims == {}


async def test_an_unknown_executor_is_rejected(
    auth_client: httpx.AsyncClient, parked: tuple[str, dict[str, Any]]
) -> None:
    session, event = parked
    response = await auth_client.post(
        f"/v1/sessions/{session}/browser/action_claim/{event['action_id']}",
        json={"executor": "host_chrome"},
        headers=_OWNER,
    )
    assert response.status_code == 422, response.text


# ── embedded claims are unchanged ────────────────────────────────


@pytest.mark.parametrize("body", [None, {"executor": "embedded"}])
async def test_an_editor_still_claims_for_the_embedded_browser(
    auth_client: httpx.AsyncClient,
    session_id: str,
    body: dict[str, Any] | None,
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, eligible=True)
    try:
        claim = await _claim(
            auth_client, session_id, event["action_id"], headers=_EDITOR, body=body
        )
        assert claim["claimed"] is True
        # The lease is single-winner across executors.
        loser = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert loser == {"claimed": False}
    finally:
        request_task.cancel()
        await asyncio.gather(request_task, return_exceptions=True)
