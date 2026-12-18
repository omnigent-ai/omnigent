"""The desktop Chrome binding route and the browser bridge's owner-only ``mac_chrome`` claim."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes.sessions import routes_browser
from omnigent.stores.conversation_store import CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests.server.helpers import create_test_agent
from tests.server.integration.test_browser_action_bridge import _drain_until_action_request

pytestmark = pytest.mark.asyncio

_OWNER = {"X-Forwarded-Email": "owner@example.com"}
_EDITOR = {"X-Forwarded-Email": "editor@example.com"}
_ADMIN = {"X-Forwarded-Email": "admin@example.com"}
_STRANGER = {"X-Forwarded-Email": "stranger@example.com"}
_RUNNER_TOKEN = "session-runner-token"
_OTHER_RUNNER_TOKEN = "other-session-runner-token"
# The session's own runner, acting for its owner.
_RUNNER = {**_OWNER, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN}
# Mac Chrome needs only chrome_browser, not the host Chrome agent tools.
_ALL_ON = (Feature.CHROME_BROWSER,)
_MAC_CHROME = {"executor": "mac_chrome", "device_id": "device-1"}


def _registries() -> tuple[dict[str, Any], ...]:
    return (
        sessions_routes._browser_action_registry,
        sessions_routes._browser_action_claim_events,
        sessions_routes._browser_action_owners,
        sessions_routes._browser_action_claims,
        sessions_routes._browser_action_mac_chrome,
    )


@pytest.fixture(autouse=True)
def _clean_browser_registries() -> Any:
    for registry in _registries():
        registry.clear()
    yield
    for registry in _registries():
        registry.clear()


def _set_flags(app: FastAPI, *features: Feature) -> None:
    app.state.feature_flags = FeatureFlags(frozenset(features))


async def _owned_session(
    client: httpx.AsyncClient, db_uri: str, *, runner_token: str, name: str
) -> str:
    agent = await create_test_agent(client, name, user=_OWNER["X-Forwarded-Email"])
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]}, headers=_OWNER)
    assert created.status_code == 201, created.text
    session = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    assert store.set_runner_id(session, token_bound_runner_id(runner_token))
    return session


@pytest_asyncio.fixture()
async def session_id(auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str) -> str:
    """A session owned by the owner on its runner, shared with an editor, with an admin."""
    _set_flags(auth_app, *_ALL_ON)
    session = await _owned_session(
        auth_client, db_uri, runner_token=_RUNNER_TOKEN, name="test-desktop-chrome"
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (_EDITOR, _ADMIN, _STRANGER):
        permissions.ensure_user(user["X-Forwarded-Email"])
    permissions.grant(_EDITOR["X-Forwarded-Email"], session, LEVEL_EDIT)
    permissions.set_admin(_ADMIN["X-Forwarded-Email"], True)
    return session


def _binding_path(session: str) -> str:
    return f"/v1/sessions/{session}/resources/chrome_browser/desktop"


async def _bind(client: httpx.AsyncClient, session: str, device_id: str | None) -> None:
    response = await client.put(
        _binding_path(session), json={"device_id": device_id}, headers=_OWNER
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"device_id": device_id}


async def _park(
    client: httpx.AsyncClient,
    session: str,
    *,
    headers: dict[str, str] = _RUNNER,
    eligible: Any = True,
) -> tuple[asyncio.Task[httpx.Response], dict[str, Any] | None]:
    """Fire ``action_request`` and return its event, or ``None`` if the route refused it."""
    subscribed = asyncio.Event()
    drain = asyncio.create_task(_drain_until_action_request(session, subscribed=subscribed))
    await subscribed.wait()
    body: dict[str, Any] = {"action": "snapshot", "args": {}}
    if eligible is not None:
        body["mac_chrome_eligible"] = eligible
    request_task = asyncio.create_task(
        client.post(f"/v1/sessions/{session}/browser/action_request", json=body, headers=headers)
    )
    await asyncio.wait({drain, request_task}, return_when=asyncio.FIRST_COMPLETED)
    if not drain.done():
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        return request_task, None
    return request_task, drain.result()


async def _abandon(request_task: asyncio.Task[httpx.Response]) -> None:
    request_task.cancel()
    await asyncio.gather(request_task, return_exceptions=True)


@pytest_asyncio.fixture()
async def bound_action(
    auth_client: httpx.AsyncClient, session_id: str
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """An eligible action from the session's runner while it is bound to ``device-1``."""
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    assert event is not None
    assert event["mac_chrome_eligible"] is True
    assert event["bound_device"] == "device-1"
    yield session_id, event
    await _abandon(request_task)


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
    still = await auth_client.get(path, headers=_OWNER)
    assert still.json() == {"device_id": "device-1"}


@pytest.mark.parametrize("features", [(), (Feature.CHROME_BROWSER_AGENT_TOOLS,)])
async def test_the_binding_route_is_not_found_while_chrome_browser_is_off(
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


@pytest.mark.parametrize(
    "agent_headers",
    [
        pytest.param({ORCHESTRATION_SOURCE_HEADER: "SESSION"}, id="orchestration-source"),
        pytest.param({RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN}, id="runner-token"),
    ],
)
async def test_an_agent_acting_as_the_owner_cannot_change_the_binding(
    auth_client: httpx.AsyncClient, session_id: str, agent_headers: dict[str, str]
) -> None:
    await _bind(auth_client, session_id, "device-1")
    headers = {
        **_OWNER,
        **{
            name: session_id if value == "SESSION" else value
            for name, value in agent_headers.items()
        },
    }
    path = _binding_path(session_id)

    for device_id in (None, "device-2"):
        put = await auth_client.put(path, json={"device_id": device_id}, headers=headers)
        assert put.status_code == 403, put.text
    # Reading it is harmless.
    read = await auth_client.get(path, headers=headers)
    assert (read.status_code, read.json()) == (200, {"device_id": "device-1"})


@pytest.mark.parametrize("device_id", ["", "-leading-dash", "has space", "x" * 129])
async def test_the_binding_refuses_a_malformed_device_id(
    auth_client: httpx.AsyncClient, session_id: str, device_id: str
) -> None:
    response = await auth_client.put(
        _binding_path(session_id), json={"device_id": device_id}, headers=_OWNER
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("headers", [_OWNER, _EDITOR])
async def test_clients_cannot_write_the_binding_label(
    auth_client: httpx.AsyncClient, session_id: str, headers: dict[str, str]
) -> None:
    patched = await auth_client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: "device-9"}},
        headers=headers,
    )
    assert patched.status_code == 400, patched.text
    bound = await auth_client.get(_binding_path(session_id), headers=_OWNER)
    assert bound.json() == {"device_id": None}


async def test_a_session_created_with_a_copied_binding_is_not_bound(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    agent = await create_test_agent(auth_client, "test-copy", user=_OWNER["X-Forwarded-Email"])
    created = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "labels": {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: "device-1"},
        },
        headers=_OWNER,
    )
    assert created.status_code == 201, created.text
    copy = await auth_client.get(_binding_path(created.json()["id"]), headers=_OWNER)
    assert copy.json() == {"device_id": None}


async def test_a_fork_is_not_bound(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    store = SqlAlchemyConversationStore(db_uri)

    fork = store.fork_conversation(session_id)
    assert store.get_labels(fork.id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)) == {}


# ── eligibility: only the session's own runner ───────────────────


async def test_the_session_runner_makes_an_eligible_bound_action(
    bound_action: tuple[str, dict[str, Any]],
) -> None:
    _session, event = bound_action
    assert sessions_routes._browser_action_mac_chrome[event["action_id"]].bound_device == (
        "device-1"
    )


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(_OWNER, id="owner-without-runner-token"),
        pytest.param({**_EDITOR, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN}, id="editor"),
        pytest.param({**_ADMIN, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN}, id="admin"),
        pytest.param(
            {**_OWNER, RUNNER_TUNNEL_TOKEN_HEADER: _OTHER_RUNNER_TOKEN}, id="another-runner"
        ),
    ],
)
async def test_a_stamp_from_anyone_but_the_session_runner_is_not_eligible(
    auth_client: httpx.AsyncClient,
    session_id: str,
    headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _bind(auth_client, session_id, "device-1")
    caplog.set_level(logging.INFO, logger=routes_browser.__name__)
    request_task, event = await _park(auth_client, session_id, headers=headers)
    try:
        assert event is not None
        assert "Ignoring mac_chrome_eligible" in caplog.text
        assert event["mac_chrome_eligible"] is False
        assert event["bound_device"] is None
        refused = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert refused == {"claimed": False, "refused": "not_eligible"}
    finally:
        await _abandon(request_task)


async def test_another_sessions_agent_cannot_make_an_eligible_action(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    other = await _owned_session(
        auth_client, db_uri, runner_token=_OTHER_RUNNER_TOKEN, name="test-other-agent"
    )
    headers = {
        **_OWNER,
        ORCHESTRATION_SOURCE_HEADER: other,
        RUNNER_TUNNEL_TOKEN_HEADER: _OTHER_RUNNER_TOKEN,
    }
    request_task, event = await _park(auth_client, session_id, headers=headers)
    try:
        if event is None:
            # The agent scope may refuse the call outright; either way it's no Mac action.
            response = await request_task
            assert response.status_code in (403, 404), response.text
        else:
            assert event["mac_chrome_eligible"] is False
            assert event["bound_device"] is None
    finally:
        await _abandon(request_task)
    assert sessions_routes._browser_action_mac_chrome == {}


@pytest.mark.parametrize("eligible", [None, False, "true", 1])
async def test_the_runner_must_stamp_true(
    auth_client: httpx.AsyncClient, session_id: str, eligible: Any
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, eligible=eligible)
    await _abandon(request_task)

    assert event is not None
    assert event["mac_chrome_eligible"] is False
    assert event["bound_device"] is None


@pytest.mark.parametrize("features", [(), (Feature.CHROME_BROWSER_AGENT_TOOLS,)])
async def test_with_chrome_browser_off_the_stamp_is_ignored(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    session_id: str,
    features: tuple[Feature, ...],
) -> None:
    await _bind(auth_client, session_id, "device-1")
    _set_flags(auth_app, *features)
    request_task, event = await _park(auth_client, session_id)
    await _abandon(request_task)

    assert event is not None
    assert event["mac_chrome_eligible"] is False
    assert event["bound_device"] is None
    assert sessions_routes._browser_action_mac_chrome == {}


async def _recorded_request(
    client: httpx.AsyncClient, session: str, db_uri: str, *, eligible: bool | None
) -> tuple[dict[str, Any] | None, list[str]]:
    """The event of one runner ``action_request`` and the SQL it ran, own work only.

    An unrecorded request first warms the per-server caches, so both runs compare alike.
    """
    warm_task, _warm_event = await _park(client, session, eligible=eligible)
    await _abandon(warm_task)
    with recorded_statements(db_uri, own_work_only=True) as statements:
        request_task, event = await _park(client, session, eligible=eligible)
    await _abandon(request_task)
    return event, list(statements)


def _session_reads(statements: list[str]) -> int:
    return sum(1 for statement in statements if re.search(r"\bFROM conversations\b", statement))


async def test_an_eligible_request_reads_its_session_no_more_than_any_other(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    plain_event, plain = await _recorded_request(auth_client, session_id, db_uri, eligible=None)
    stamped_event, stamped = await _recorded_request(
        auth_client, session_id, db_uri, eligible=True
    )

    assert plain_event is not None and stamped_event is not None
    assert stamped_event["bound_device"] == "device-1"
    # The authorization's row serves the binding and the runner's ownership check.
    assert _session_reads(stamped) == _session_reads(plain) >= 1


@pytest.mark.parametrize("features", [(), (Feature.CHROME_BROWSER_AGENT_TOOLS,)])
async def test_with_chrome_browser_off_a_stamped_request_runs_no_extra_sql(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    features: tuple[Feature, ...],
) -> None:
    await _bind(auth_client, session_id, "device-1")
    _set_flags(auth_app, *features)
    _plain_event, plain = await _recorded_request(auth_client, session_id, db_uri, eligible=None)
    _stamped_event, stamped = await _recorded_request(
        auth_client, session_id, db_uri, eligible=True
    )

    assert stamped == plain


# ── mac_chrome claim ─────────────────────────────────────────────


async def test_the_owners_bound_device_claims_and_resolves(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    assert event is not None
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
    bound_action: tuple[str, dict[str, Any]],
    headers: dict[str, str],
    body: dict[str, Any],
    refused: str,
) -> None:
    session, event = bound_action
    claim = await _claim(auth_client, session, event["action_id"], headers=headers, body=body)
    assert claim == {"claimed": False, "refused": refused}
    # A refusal takes no lease: the bound device can still claim.
    winner = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert winner["claimed"] is True


async def test_a_mac_chrome_claim_on_an_unbound_session_is_refused(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        assert event["mac_chrome_eligible"] is True
        assert event["bound_device"] is None
        claim = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert claim == {"claimed": False, "refused": "not_bound"}
    finally:
        await _abandon(request_task)


async def test_a_binding_made_after_the_action_does_not_count(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        await _bind(auth_client, session_id, "device-1")
        claim = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert claim == {"claimed": False, "refused": "not_bound"}
    finally:
        await _abandon(request_task)


@pytest.mark.parametrize(
    "rebinds",
    [
        pytest.param([None], id="unbind"),
        pytest.param(["device-2"], id="rebind"),
        pytest.param([None, "device-1"], id="unbind-then-same-device"),
        pytest.param(["device-2", "device-1"], id="away-and-back"),
        pytest.param(["device-1"], id="same-device-again"),
    ],
)
async def test_unbinding_or_rebinding_revokes_a_pending_action(
    auth_client: httpx.AsyncClient,
    bound_action: tuple[str, dict[str, Any]],
    rebinds: list[str | None],
) -> None:
    session, event = bound_action
    for device_id in rebinds:
        await _bind(auth_client, session, device_id)

    old = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert old == {"claimed": False, "refused": "binding_changed"}
    new_binding = rebinds[-1]
    if new_binding not in (None, "device-1"):
        # The action was issued for device-1, so the new device can't take it either.
        new = await _claim(
            auth_client,
            session,
            event["action_id"],
            body={"executor": "mac_chrome", "device_id": new_binding},
        )
        assert new == {"claimed": False, "refused": "wrong_device"}
    # The refusals took no lease, so the embedded browser can still run it.
    embedded = await _claim(auth_client, session, event["action_id"], headers=_EDITOR)
    assert embedded["claimed"] is True


@pytest.mark.parametrize("new_binding", [None, "device-2"])
async def test_a_revocation_during_the_owner_lookup_refuses_the_old_device(
    auth_client: httpx.AsyncClient,
    bound_action: tuple[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    new_binding: str | None,
) -> None:
    session, event = bound_action
    paused = threading.Event()
    release = threading.Event()
    owner_check = routes_browser.is_session_owner

    def paused_owner_check(*args: Any, **kwargs: Any) -> bool:
        paused.set()
        assert release.wait(5)
        return owner_check(*args, **kwargs)

    monkeypatch.setattr(routes_browser, "is_session_owner", paused_owner_check)
    claim = asyncio.create_task(_claim(auth_client, session, event["action_id"], body=_MAC_CHROME))
    try:
        assert await asyncio.to_thread(paused.wait, 5)
        # The owner's unbind or rebind commits and returns while the claim is paused.
        await _bind(auth_client, session, new_binding)
    finally:
        release.set()
    assert await asyncio.wait_for(claim, 5) == {"claimed": False, "refused": "binding_changed"}
    assert sessions_routes._browser_action_claims == {}


@pytest.mark.parametrize("features", [(), (Feature.CHROME_BROWSER_AGENT_TOOLS,)])
async def test_a_mac_chrome_claim_is_refused_once_chrome_browser_turns_off(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    bound_action: tuple[str, dict[str, Any]],
    features: tuple[Feature, ...],
) -> None:
    session, event = bound_action
    _set_flags(auth_app, *features)

    claim = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert claim == {"claimed": False, "refused": "turned_off"}


async def test_a_mac_chrome_claim_for_a_finished_action_takes_no_lease(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    claim = await _claim(auth_client, session_id, "baction_gone", body=_MAC_CHROME)
    assert claim == {"claimed": False}
    assert sessions_routes._browser_action_claims == {}


async def test_an_unknown_executor_is_rejected(
    auth_client: httpx.AsyncClient, bound_action: tuple[str, dict[str, Any]]
) -> None:
    session, event = bound_action
    response = await auth_client.post(
        f"/v1/sessions/{session}/browser/action_claim/{event['action_id']}",
        json={"executor": "host_chrome"},
        headers=_OWNER,
    )
    assert response.status_code == 422, response.text


# ── the bound device's head start ────────────────────────────────


async def test_the_bound_device_wins_over_an_earlier_embedded_claim(
    auth_client: httpx.AsyncClient, bound_action: tuple[str, dict[str, Any]]
) -> None:
    session, event = bound_action
    embedded = asyncio.create_task(
        _claim(auth_client, session, event["action_id"], headers=_EDITOR)
    )
    # custom-lint: disable-next=sleep-then-assert -- only orders the claims; mac wins either way
    await asyncio.sleep(0.05)
    assert not embedded.done()

    mac = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert mac["claimed"] is True
    assert await asyncio.wait_for(embedded, 1.0) == {"claimed": False}


async def test_a_non_owner_naming_the_bound_device_keeps_the_head_start(
    auth_client: httpx.AsyncClient, bound_action: tuple[str, dict[str, Any]]
) -> None:
    session, event = bound_action
    refused = await _claim(
        auth_client, session, event["action_id"], headers=_EDITOR, body=_MAC_CHROME
    )
    assert refused == {"claimed": False, "refused": "not_owner"}
    embedded = asyncio.create_task(
        _claim(auth_client, session, event["action_id"], headers=_EDITOR)
    )
    mac = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert mac["claimed"] is True
    assert await asyncio.wait_for(embedded, 1.0) == {"claimed": False}


async def test_an_embedded_claim_takes_the_action_after_the_head_start(
    auth_client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sessions_routes, "_BROWSER_ACTION_MAC_CHROME_HEAD_START_S", 0.2)
    caplog.set_level(logging.INFO, logger=routes_browser.__name__)
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        mac_action = sessions_routes._browser_action_mac_chrome[event["action_id"]]
        claim = await _claim(auth_client, session_id, event["action_id"], headers=_EDITOR)
        assert claim["claimed"] is True
        assert asyncio.get_running_loop().time() >= mac_action.head_start_ends_at
        assert "didn't claim within its head start" in caplog.text
        late = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert late == {"claimed": False}
    finally:
        await _abandon(request_task)


@pytest.mark.parametrize(
    ("headers", "body", "answer", "ends_head_start"),
    [
        pytest.param(
            _OWNER,
            {**_MAC_CHROME, "decline": True},
            {"claimed": False, "declined": True},
            True,
            id="bound-device",
        ),
        pytest.param(
            _OWNER,
            {"executor": "mac_chrome", "device_id": "device-2", "decline": True},
            {"claimed": False, "refused": "wrong_device"},
            False,
            id="another-device",
        ),
        pytest.param(
            _EDITOR,
            {**_MAC_CHROME, "decline": True},
            {"claimed": False, "refused": "not_owner"},
            False,
            id="non-owner",
        ),
    ],
)
async def test_only_the_bound_device_can_decline_and_end_the_head_start(
    auth_client: httpx.AsyncClient,
    bound_action: tuple[str, dict[str, Any]],
    headers: dict[str, str],
    body: dict[str, Any],
    answer: dict[str, Any],
    ends_head_start: bool,
) -> None:
    session, event = bound_action
    mac_action = sessions_routes._browser_action_mac_chrome[event["action_id"]]

    declined = await _claim(auth_client, session, event["action_id"], headers=headers, body=body)
    assert declined == answer
    assert mac_action.head_start_over.is_set() is ends_head_start
    # A decline takes no lease, so the action still goes to whoever claims next.
    assert event["action_id"] not in sessions_routes._browser_action_claims


async def test_a_declined_action_goes_to_the_embedded_browser_at_once(
    auth_client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions_routes, "_BROWSER_ACTION_MAC_CHROME_HEAD_START_S", 5.0)
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        started = time.monotonic()
        declined = await _claim(
            auth_client, session_id, event["action_id"], body={**_MAC_CHROME, "decline": True}
        )
        assert declined == {"claimed": False, "declined": True}
        embedded = await _claim(auth_client, session_id, event["action_id"])
        assert embedded["claimed"] is True
        assert time.monotonic() - started < 2.0
    finally:
        await _abandon(request_task)


async def test_a_refused_bound_device_ends_the_head_start(
    auth_client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions_routes, "_BROWSER_ACTION_MAC_CHROME_HEAD_START_S", 1.5)
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        started = time.monotonic()
        embedded = asyncio.create_task(
            _claim(auth_client, session_id, event["action_id"], headers=_EDITOR)
        )
        # Lets the embedded claim start waiting; one that hasn't finds the head start over.
        # custom-lint: disable-next=sleep-then-assert -- only orders requests
        await asyncio.sleep(0.05)
        await _bind(auth_client, session_id, None)
        refused = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert refused == {"claimed": False, "refused": "binding_changed"}
        assert (await asyncio.wait_for(embedded, 1.0))["claimed"] is True
        assert time.monotonic() - started < 1.0
    finally:
        await _abandon(request_task)


@pytest.mark.parametrize(
    ("bind", "headers"),
    [
        pytest.param(True, _OWNER, id="not-eligible"),
        pytest.param(False, _RUNNER, id="eligible-unbound"),
    ],
)
@pytest.mark.parametrize("body", [None, {"executor": "embedded"}])
async def test_other_actions_keep_todays_embedded_claim(
    auth_client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    bind: bool,
    headers: dict[str, str],
    body: dict[str, Any] | None,
) -> None:
    monkeypatch.setattr(sessions_routes, "_BROWSER_ACTION_MAC_CHROME_HEAD_START_S", 5.0)
    if bind:
        await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id, headers=headers)
    try:
        assert event is not None
        started = time.monotonic()
        claim = await _claim(
            auth_client, session_id, event["action_id"], headers=_EDITOR, body=body
        )
        assert claim["claimed"] is True
        assert time.monotonic() - started < 1.0
        loser = await _claim(auth_client, session_id, event["action_id"])
        assert loser == {"claimed": False}
    finally:
        await _abandon(request_task)
