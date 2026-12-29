"""The desktop Chrome binding route and the browser bridge's owner-only ``mac_chrome`` claim."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import AsyncIterator
from typing import Any, Literal

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI
from pydantic import BaseModel, ValidationError

from omnigent.db.utils import get_or_create_engine
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.permissions import project_session_access_scope
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._mac_chrome_input import session_takes_only_owner_input
from omnigent.server.routes.chrome_browser_desktop import ChromeBrowserDesktopBinding
from omnigent.server.routes.sessions import routes_browser
from omnigent.server.routes.sessions.routes_browser import BrowserActionClaimRequest
from omnigent.stores.conversation_store import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests.server.helpers import create_test_agent
from tests.server.integration.test_browser_action_bridge import _drain_until_action_request
from tests.server.integration.test_browser_action_bridge import (
    _keep_action_claimable as _keep_action_claimable,
)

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
    """An owner-private session on its owner's runner, on a server with an admin.

    Only its owner can add input, as Mac Chrome needs; tests that need an editor share it.
    """
    _set_flags(auth_app, *_ALL_ON)
    session = await _owned_session(
        auth_client, db_uri, runner_token=_RUNNER_TOKEN, name="test-desktop-chrome"
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (_EDITOR, _ADMIN, _STRANGER):
        permissions.ensure_user(user["X-Forwarded-Email"])
    permissions.set_admin(_ADMIN["X-Forwarded-Email"], True)
    return session


def _share(
    db_uri: str, session: str, user: str = _EDITOR["X-Forwarded-Email"], level: int = LEVEL_EDIT
) -> None:
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(user)
    permissions.grant(user, session, level)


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
    _share(db_uri, session_id)
    await _bind(auth_client, session_id, "device-1")
    path = _binding_path(session_id)

    assert (await auth_client.get(path, headers=headers)).status_code == status
    put = await auth_client.put(path, json={"device_id": "device-2"}, headers=headers)
    assert put.status_code == status
    still = await auth_client.get(path, headers=_OWNER)
    assert still.json() == {"device_id": "device-1"}


@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_the_binding_route_reads_its_session_once(
    auth_client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    """Its authorization's row serves the owner check and the binding itself."""
    original_read = SqlAlchemyConversationStore.get_conversation
    reads = 0

    def counted_read(self: SqlAlchemyConversationStore, key: str, **kwargs: Any) -> Any:
        nonlocal reads
        if key == session_id:
            reads += 1
        return original_read(self, key, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", counted_read)
    response = await auth_client.request(
        method,
        _binding_path(session_id),
        headers=_OWNER,
        json={"device_id": "device-1"} if method == "PUT" else None,
    )

    assert response.status_code == 200, response.text
    assert reads == 1


@pytest.mark.parametrize("viewer", ["owner", "reader", "public-link"])
async def test_no_rest_view_shows_the_chrome_browsers_labels(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    session_id: str,
    viewer: str,
) -> None:
    """The owner's desktop and the provenance marks are server-owned: not in a session's
    view, a session list or a child's summary, for anyone; the owner reads the binding
    through its own route."""
    from omnigent.chrome_browser_desktop_binding import FOREIGN_INPUT_LABEL_KEY

    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(_EDITOR["X-Forwarded-Email"])
    permissions.grant(_EDITOR["X-Forwarded-Email"], session_id, LEVEL_READ)
    permissions.grant(RESERVED_USER_PUBLIC, session_id, LEVEL_READ)
    await _bind(auth_client, session_id, "device-secret")
    agent = await create_test_agent(auth_client, "kid", user=_OWNER["X-Forwarded-Email"])
    child = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "parent_session_id": session_id, "title": "w:kid"},
        headers=_OWNER,
    )
    assert child.status_code == 201, child.text
    store = SqlAlchemyConversationStore(db_uri)
    for session in (session_id, child.json()["id"]):
        store.set_labels(
            session,
            {
                CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: "device-secret#1",
                FOREIGN_INPUT_LABEL_KEY: "1",
            },
        )
    headers = {"owner": _OWNER, "reader": _EDITOR, "public-link": _STRANGER}[viewer]

    views = [
        await auth_client.get(f"/v1/sessions/{session_id}", headers=headers),
        await auth_client.get("/v1/sessions?limit=50", headers=headers),
        await auth_client.get(f"/v1/sessions/{session_id}/child_sessions", headers=headers),
    ]

    for view in views:
        assert view.status_code == 200, view.text
        assert "omnigent.chrome_browser." not in view.text
        assert "device-secret" not in view.text
    assert "w:kid" in views[2].text


@pytest.mark.parametrize(
    ("change", "route", "accepted"),
    [
        # The route's authorization decides, as on main; only the mark now follows it.
        ("upgraded", "comments", True),
        ("upgraded", "events", False),
        ("revoked", "comments", False),
        ("revoked", "events", True),
    ],
)
async def test_a_write_accepted_from_someone_else_is_marked_whatever_the_replica_cache(
    auth_client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    route: str,
    accepted: bool,
) -> None:
    """Another replica changes an editor's grant; this replica's short-lived access cache
    still holds the old one. Whichever the route goes by, a write it accepts is marked and
    one it refuses isn't."""
    from omnigent.chrome_browser_desktop_binding import FOREIGN_INPUT_LABEL_KEY
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    # Another replica: its own store and cache, so its writes don't evict this one's.
    other_replica = SqlAlchemyPermissionStore(db_uri)
    editor = _EDITOR["X-Forwarded-Email"]
    other_replica.ensure_user(editor)
    other_replica.grant(editor, session_id, LEVEL_READ if change == "upgraded" else LEVEL_EDIT)
    # Viewing the session caches the editor's standing on this replica.
    viewed = await auth_client.get(f"/v1/sessions/{session_id}", headers=_EDITOR)
    assert viewed.status_code == 200, viewed.text
    if change == "upgraded":
        other_replica.grant(editor, session_id, LEVEL_EDIT)
    else:
        other_replica.revoke(editor, session_id)
    _stub_late_runner_bind(monkeypatch)
    if route == "comments":
        written = await auth_client.post(
            f"/v1/sessions/{session_id}/comments",
            json={"path": "a.md", "body": "do X", "start_index": 0, "end_index": 1},
            headers=_EDITOR,
        )
    else:
        written = await auth_client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "do X"}]},
            },
            headers=_EDITOR,
        )

    assert (written.status_code < 300) is accepted, written.text
    labels = SqlAlchemyConversationStore(db_uri).get_labels(session_id, (FOREIGN_INPUT_LABEL_KEY,))
    assert (FOREIGN_INPUT_LABEL_KEY in labels) is accepted


async def test_a_binding_racing_a_session_delete_answers_404_and_leaves_no_label(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import chrome_browser_desktop

    is_session_owner = chrome_browser_desktop.is_session_owner

    def then_deleted(*args: Any, **kwargs: Any) -> bool:
        owner = is_session_owner(*args, **kwargs)
        # The session is deleted between the owner check and the binding write. This runs
        # in the route's worker thread, which has no event loop of its own.
        asyncio.run(SqlAlchemyConversationStore(db_uri).delete_conversation(session_id))
        return owner

    monkeypatch.setattr(chrome_browser_desktop, "is_session_owner", then_deleted)
    response = await auth_client.put(
        _binding_path(session_id), json={"device_id": "device-1"}, headers=_OWNER
    )

    assert response.status_code == 404, response.text
    labels = SqlAlchemyConversationStore(db_uri).get_labels(
        session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)
    )
    assert labels == {}


async def test_an_ownership_change_after_authorization_still_refuses_the_binding(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reused row carries no ownership: the owner check reads the grant itself."""
    from omnigent.server.routes import chrome_browser_desktop

    require_access_and_level = chrome_browser_desktop.require_access_and_level
    permissions = SqlAlchemyPermissionStore(db_uri)

    async def then_moved(*args: Any, **kwargs: Any) -> Any:
        access = await require_access_and_level(*args, **kwargs)
        # The session changes hands between authorization and the owner check.
        permissions.grant(_OWNER["X-Forwarded-Email"], session_id, LEVEL_EDIT)
        return access

    monkeypatch.setattr(chrome_browser_desktop, "require_access_and_level", then_moved)
    response = await auth_client.put(
        _binding_path(session_id), json={"device_id": "device-1"}, headers=_OWNER
    )

    assert response.status_code == 403, response.text
    labels = SqlAlchemyConversationStore(db_uri).get_labels(
        session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)
    )
    assert labels == {}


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


@pytest.mark.parametrize(
    ("model", "body"),
    [
        *[
            pytest.param(ChromeBrowserDesktopBinding, {"device_id": device_id}, id=name)
            for name, device_id in (
                ("empty-device", ""),
                ("leading-dash", "-device"),
                ("space", "has space"),
                ("generation-separator", "device#1"),
                ("too-long", "x" * 129),
            )
        ],
        pytest.param(BrowserActionClaimRequest, {"executor": "host_chrome"}, id="executor"),
    ],
)
async def test_malformed_request_bodies_are_refused(
    model: type[BaseModel], body: dict[str, Any]
) -> None:
    # FastAPI answers these 422 before any route code runs.
    with pytest.raises(ValidationError):
        model.model_validate(body)


@pytest.mark.parametrize("headers", [_OWNER, _EDITOR])
async def test_clients_cannot_write_the_binding_label(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str, headers: dict[str, str]
) -> None:
    _share(db_uri, session_id)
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


# ── eligibility: only the session's own runner ───────────────────


@pytest.mark.usefixtures("_keep_action_claimable")
@pytest.mark.parametrize(
    ("headers", "eligible"),
    [
        pytest.param(_OWNER, True, id="owner-without-runner-token"),
        pytest.param({**_EDITOR, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN}, True, id="editor"),
        pytest.param({**_ADMIN, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN}, True, id="admin"),
        pytest.param(
            {**_OWNER, RUNNER_TUNNEL_TOKEN_HEADER: _OTHER_RUNNER_TOKEN},
            True,
            id="another-runner",
        ),
        # The session's own runner, without a stamp of exactly true.
        *[
            pytest.param(_RUNNER, stamp, id=f"runner-stamp-{stamp!r}")
            for stamp in (None, False, "true", 1)
        ],
    ],
)
async def test_only_a_true_stamp_from_the_session_runner_is_eligible(
    auth_client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    headers: dict[str, str],
    eligible: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An editor can reach the route only on a session shared with them, and an admin's
    # write marks the session as reached by someone else; either way it isn't private.
    editor = headers["X-Forwarded-Email"] == _EDITOR["X-Forwarded-Email"]
    shared = editor or headers["X-Forwarded-Email"] == _ADMIN["X-Forwarded-Email"]
    if editor:
        _share(db_uri, session_id)
    await _bind(auth_client, session_id, "device-1")
    caplog.set_level(logging.INFO, logger=routes_browser.__name__)
    request_task, event = await _park(auth_client, session_id, headers=headers, eligible=eligible)
    try:
        assert event is not None
        assert ("Ignoring mac_chrome_eligible" in caplog.text) is (eligible is True)
        assert event["mac_chrome_eligible"] is False
        assert event["bound_device"] is None
        refused = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert refused == {"claimed": False, "refused": "shared" if shared else "not_eligible"}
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


def _permission_reads(statements: list[str]) -> tuple[int, int]:
    """(owner-grant lookups, grant-list pages) among *statements*."""
    reads = [statement for statement in statements if "FROM session_permissions" in statement]
    lookups = sum(1 for statement in reads if "AS session_permissions_workspace_id" in statement)
    return lookups, len(reads) - lookups


@pytest.mark.usefixtures("_keep_action_claimable")
async def test_publishing_and_claiming_read_the_owners_grant_once_each(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    await _bind(auth_client, session_id, "device-1")
    stamped_event, published = await _recorded_request(
        auth_client, session_id, db_uri, eligible=True
    )
    assert stamped_event is not None and stamped_event["mac_chrome_eligible"] is True
    # One ownership walk proves the runner's owner and that no one else can add input.
    assert _permission_reads(published) == (1, 1)

    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        with recorded_statements(db_uri, own_work_only=True) as claimed:
            claim = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert claim["claimed"] is True
        assert _permission_reads(list(claimed)) == (1, 1)
    finally:
        await _abandon(request_task)


async def test_a_sub_agents_eligible_request_reads_its_sessions_no_more_than_any_other(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    agent = await create_test_agent(
        auth_client, "test-desktop-chrome-child", user=_OWNER["X-Forwarded-Email"]
    )
    created = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "parent_session_id": session_id, "title": "w:child"},
        headers=_OWNER,
    )
    assert created.status_code == 201, created.text
    child = created.json()["id"]
    # A sub-agent runs on its parent's runner.
    child_row = SqlAlchemyConversationStore(db_uri).get_conversation(child, label_keys=())
    assert child_row is not None
    assert child_row.runner_id == token_bound_runner_id(_RUNNER_TOKEN)
    await _bind(auth_client, child, "device-1")

    plain_event, plain = await _recorded_request(auth_client, child, db_uri, eligible=None)
    stamped_event, stamped = await _recorded_request(auth_client, child, db_uri, eligible=True)

    assert plain_event is not None and stamped_event is not None
    assert stamped_event["bound_device"] == "device-1"
    # The parent chain authorization walked serves the runner's ownership check too.
    assert _session_reads(stamped) == _session_reads(plain) >= 2


@pytest.mark.parametrize("features", [(), (Feature.CHROME_BROWSER_AGENT_TOOLS,)])
async def test_with_chrome_browser_off_a_stamp_is_ignored_with_no_extra_sql(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    features: tuple[Feature, ...],
) -> None:
    await _bind(auth_client, session_id, "device-1")
    _set_flags(auth_app, *features)
    _plain_event, plain = await _recorded_request(auth_client, session_id, db_uri, eligible=None)
    stamped_event, stamped = await _recorded_request(
        auth_client, session_id, db_uri, eligible=True
    )

    # The stamp is ignored, with no read of the binding or the runner.
    assert stamped_event is not None
    assert stamped_event["mac_chrome_eligible"] is False
    assert stamped_event["bound_device"] is None
    assert stamped == plain


# ── owner-private sessions only ──────────────────────────────────


@pytest.mark.parametrize(
    ("grants", "eligible"),
    [
        pytest.param([], True, id="owner-private"),
        pytest.param([(_EDITOR["X-Forwarded-Email"], LEVEL_READ)], True, id="reader"),
        pytest.param([(_EDITOR["X-Forwarded-Email"], LEVEL_EDIT)], False, id="editor"),
        pytest.param([(_EDITOR["X-Forwarded-Email"], LEVEL_MANAGE)], False, id="manager"),
        pytest.param([(RESERVED_USER_PUBLIC, LEVEL_EDIT)], False, id="public-edit"),
        pytest.param([(RESERVED_USER_PUBLIC, LEVEL_READ)], True, id="public-read"),
        # More grants than the bounded read takes, all readers: counted as shared.
        pytest.param(
            [(f"reader-{index}@example.com", LEVEL_READ) for index in range(60)],
            False,
            id="too-many-grants",
        ),
    ],
)
async def test_only_a_session_no_one_else_can_add_input_to_offers_mac_chrome(
    auth_client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    grants: list[tuple[str, int]],
    eligible: bool,
) -> None:
    for user, level in grants:
        _share(db_uri, session_id, user, level)
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        assert event["mac_chrome_eligible"] is eligible
        assert event["bound_device"] == ("device-1" if eligible else None)
        if not eligible:
            refused = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
            assert refused == {"claimed": False, "refused": "shared"}
            # A shared session keeps today's embedded browser, with no head start.
            started = time.monotonic()
            embedded = await _claim(auth_client, session_id, event["action_id"])
            assert embedded["claimed"] is True
            assert time.monotonic() - started < 1.0
    finally:
        await _abandon(request_task)


async def test_sharing_a_session_revokes_its_pending_mac_chrome_action(
    auth_client: httpx.AsyncClient,
    bound_action: tuple[str, dict[str, Any]],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions_routes, "_BROWSER_ACTION_MAC_CHROME_HEAD_START_S", 5.0)
    session, event = bound_action
    _share(db_uri, session)

    refused = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert refused == {"claimed": False, "refused": "shared"}
    # The refusal ends the bound device's head start, so the embedded browser takes it now.
    started = time.monotonic()
    embedded = await _claim(auth_client, session, event["action_id"], headers=_EDITOR)
    assert embedded["claimed"] is True
    assert time.monotonic() - started < 1.0


async def test_a_side_chat_of_a_shared_session_keeps_the_embedded_browser(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    _share(db_uri, session_id)
    side_chat = await _owned_session(
        auth_client, db_uri, runner_token=_RUNNER_TOKEN, name="test-desktop-chrome-side-chat"
    )
    SqlAlchemyConversationStore(db_uri).set_labels(
        side_chat, {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: session_id}
    )
    await _bind(auth_client, side_chat, "device-1")
    request_task, event = await _park(auth_client, side_chat)
    await _abandon(request_task)

    assert event is not None
    assert event["mac_chrome_eligible"] is False
    assert event["bound_device"] is None


class _ProjectShares:
    """A server's projects, sharing input on every session or none."""

    def __init__(self, shares_input: bool) -> None:
        self._shares_input = shares_input

    def session_levels(self, user_id: str | None, sessions: Any) -> dict[str, int]:
        del user_id, sessions
        return {}

    def shares_input(self, user_id: str, session: Any) -> bool:
        del user_id, session
        return self._shares_input


@pytest.mark.parametrize("project_shares_input", [False, True])
async def test_a_project_that_shares_a_sessions_input_rules_out_mac_chrome(
    session_id: str, db_uri: str, project_shares_input: bool
) -> None:
    owner = _OWNER["X-Forwarded-Email"]

    def only_owner_input() -> bool:
        return session_takes_only_owner_input(
            session_id,
            owner,
            multi_user=True,
            conversation_store=SqlAlchemyConversationStore(db_uri),
            permission_store=SqlAlchemyPermissionStore(db_uri),
            conversation_cache={},
        )

    with project_session_access_scope(_ProjectShares(project_shares_input)):
        assert only_owner_input() is not project_shares_input


# ── mac_chrome claim ─────────────────────────────────────────────


@pytest.mark.usefixtures("_keep_action_claimable")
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


@pytest.mark.usefixtures("_keep_action_claimable")
@pytest.mark.parametrize(
    ("headers", "body", "refused"),
    [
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


@pytest.mark.usefixtures("_keep_action_claimable")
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


@pytest.mark.usefixtures("_keep_action_claimable")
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


@pytest.mark.usefixtures("_keep_action_claimable")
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
    embedded = await _claim(auth_client, session, event["action_id"])
    assert embedded["claimed"] is True


@pytest.mark.usefixtures("_keep_action_claimable")
@pytest.mark.parametrize("new_binding", [None, "device-2"])
async def test_a_revocation_during_the_owner_lookup_refuses_the_old_device(
    auth_client: httpx.AsyncClient,
    bound_action: tuple[str, dict[str, Any]],
    db_uri: str,
    new_binding: str | None,
) -> None:
    session, event = bound_action
    paused = threading.Event()
    release = threading.Event()
    armed = threading.Event()
    engine = get_or_create_engine(db_uri)

    def hold_the_owner_grant_read(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        # A barrier at the database: the claim's owner-grant read waits, with
        # authorization itself untouched. One-shot, so the binding PUT goes through.
        if armed.is_set() and statement.lstrip().startswith("SELECT session_permissions."):
            armed.clear()
            paused.set()
            assert release.wait(5)

    sa.event.listen(engine, "before_cursor_execute", hold_the_owner_grant_read)
    try:
        armed.set()
        claim = asyncio.create_task(
            _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
        )
        try:
            assert await asyncio.to_thread(paused.wait, 5)
            # The owner's unbind or rebind commits and returns while the claim waits.
            await _bind(auth_client, session, new_binding)
        finally:
            release.set()
        assert await asyncio.wait_for(claim, 5) == {
            "claimed": False,
            "refused": "binding_changed",
        }
    finally:
        sa.event.remove(engine, "before_cursor_execute", hold_the_owner_grant_read)
    assert sessions_routes._browser_action_claims == {}


@pytest.mark.usefixtures("_keep_action_claimable")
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


# ── bind-if-unbound and promoting an unbound action's lease ─────


async def _bind_if_unbound(
    client: httpx.AsyncClient,
    session: str,
    device_id: str,
    *,
    headers: dict[str, str] = _OWNER,
) -> httpx.Response:
    return await client.post(
        f"{_binding_path(session)}/bind_if_unbound", json={"device_id": device_id}, headers=headers
    )


async def test_bind_if_unbound_binds_an_unbound_session_and_names_its_generation(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    response = await _bind_if_unbound(auth_client, session_id, "device-1")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["device_id"] == "device-1"
    label = SqlAlchemyConversationStore(db_uri).get_labels(
        session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)
    )[CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY]
    assert label == f"device-1#{body['generation']}"


async def test_bind_if_unbound_never_takes_a_session_bound_to_another_device(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    await _bind(auth_client, session_id, "device-2")
    store = SqlAlchemyConversationStore(db_uri)
    before = store.get_labels(session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,))
    response = await _bind_if_unbound(auth_client, session_id, "device-1")
    assert response.status_code == 409, response.text
    assert store.get_labels(session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)) == before


async def test_bind_if_unbound_answers_the_same_devices_binding_as_it_is(
    auth_client: httpx.AsyncClient, session_id: str, db_uri: str
) -> None:
    # Another window on the same Mac bound it first, from its Chrome tab.
    await _bind(auth_client, session_id, "device-1")
    store = SqlAlchemyConversationStore(db_uri)
    before = store.get_labels(session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,))
    response = await _bind_if_unbound(auth_client, session_id, "device-1")
    assert response.status_code == 200, response.text
    assert store.get_labels(session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)) == before
    assert response.json() == {
        "device_id": "device-1",
        "generation": before[CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY].partition("#")[2],
    }


async def test_the_plain_binding_put_still_moves_a_bound_session(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    # "Use this Mac's Chrome instead": the user's own choice, unconditional as before.
    await _bind(auth_client, session_id, "device-2")
    await _bind(auth_client, session_id, "device-1")
    read = await auth_client.get(_binding_path(session_id), headers=_OWNER)
    assert read.json() == {"device_id": "device-1"}


async def test_only_one_of_two_racing_binds_if_unbound_wins(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    first, second = await asyncio.gather(
        _bind_if_unbound(auth_client, session_id, "device-1"),
        _bind_if_unbound(auth_client, session_id, "device-2"),
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    winner = (first if first.status_code == 200 else second).json()["device_id"]
    read = await auth_client.get(_binding_path(session_id), headers=_OWNER)
    assert read.json() == {"device_id": winner}


@pytest.mark.parametrize(("headers", "status"), [(_EDITOR, 403), (_ADMIN, 403), (_STRANGER, 404)])
async def test_bind_if_unbound_is_the_owners_alone(
    auth_client: httpx.AsyncClient,
    session_id: str,
    db_uri: str,
    headers: dict[str, str],
    status: int,
) -> None:
    _share(db_uri, session_id)
    response = await _bind_if_unbound(auth_client, session_id, "device-1", headers=headers)
    assert response.status_code == status
    read = await auth_client.get(_binding_path(session_id), headers=_OWNER)
    assert read.json() == {"device_id": None}


async def test_bind_if_unbound_racing_a_session_delete_answers_404_and_leaves_no_label(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import chrome_browser_desktop

    is_session_owner = chrome_browser_desktop.is_session_owner

    def then_deleted(*args: Any, **kwargs: Any) -> bool:
        owner = is_session_owner(*args, **kwargs)
        # Deleted between the owner check and the conditional write, in the route's worker
        # thread, which has no event loop of its own.
        asyncio.run(SqlAlchemyConversationStore(db_uri).delete_conversation(session_id))
        return owner

    monkeypatch.setattr(chrome_browser_desktop, "is_session_owner", then_deleted)
    response = await _bind_if_unbound(auth_client, session_id, "device-1")

    assert response.status_code == 404, response.text
    labels = SqlAlchemyConversationStore(db_uri).get_labels(
        session_id, (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,)
    )
    assert labels == {}


@pytest.mark.parametrize("who", ["editor", "admin"])
async def test_a_refused_promotion_doesnt_mark_the_session_as_others_input(
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
    db_uri: str,
    who: str,
) -> None:
    from omnigent.chrome_browser_desktop_binding import FOREIGN_INPUT_LABEL_KEY

    session, event, token, _request = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    if who == "editor":
        _share(db_uri, session)
    refused = await _promote(
        auth_client,
        session,
        event["action_id"],
        claim_token=token,
        generation=bound["generation"],
        headers=_EDITOR if who == "editor" else _ADMIN,
    )
    assert refused["promoted"] is False
    store = SqlAlchemyConversationStore(db_uri)
    assert store.get_labels(session, (FOREIGN_INPUT_LABEL_KEY,)) == {}
    # Unshared again, the owner's own promotion still goes through.
    if who == "editor":
        SqlAlchemyPermissionStore(db_uri).revoke(_EDITOR["X-Forwarded-Email"], session)
    promoted = await _promote(
        auth_client, session, event["action_id"], claim_token=token, generation=bound["generation"]
    )
    assert promoted == {"promoted": True}


@pytest_asyncio.fixture()
async def held_unbound_action(
    auth_client: httpx.AsyncClient, session_id: str
) -> AsyncIterator[tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]]]:
    """An eligible action issued unbound, its embedded lease held by the owner's desktop."""
    request_task, event = await _park(auth_client, session_id)
    assert event is not None
    assert event["mac_chrome_eligible"] is True
    assert event["bound_device"] is None
    embedded = await _claim(auth_client, session_id, event["action_id"])
    assert embedded["claimed"] is True
    yield session_id, event, embedded["claim_token"], request_task
    await _abandon(request_task)


async def _promote(
    client: httpx.AsyncClient,
    session: str,
    action_id: str,
    *,
    claim_token: str,
    generation: str,
    device_id: str = "device-1",
    headers: dict[str, str] = _OWNER,
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session}/browser/action_promote/{action_id}",
        json={"claim_token": claim_token, "device_id": device_id, "generation": generation},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_owner_promotes_a_held_unbound_action_to_the_device_they_bound(
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
) -> None:
    session, event, token, request_task = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    promoted = await _promote(
        auth_client, session, event["action_id"], claim_token=token, generation=bound["generation"]
    )
    assert promoted == {"promoted": True}
    assert sessions_routes._browser_action_mac_chrome[event["action_id"]].promoted_device == (
        "device-1"
    )
    # The same lease answers the action.
    result = await auth_client.post(
        f"/v1/sessions/{session}/browser/action_result/{event['action_id']}",
        json={"result": {"ok": True}, "claim_token": token},
        headers=_OWNER,
    )
    assert result.json() == {"resolved": True}
    assert (await request_task).json() == {"ok": True}


async def test_promotion_is_refused_once_the_session_is_shared(
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
    db_uri: str,
) -> None:
    session, event, token, _request = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    _share(db_uri, session)
    refused = await _promote(
        auth_client, session, event["action_id"], claim_token=token, generation=bound["generation"]
    )
    assert refused == {"promoted": False, "refused": "shared"}


async def test_promotion_is_refused_once_chrome_browser_turns_off(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
) -> None:
    session, event, token, _request = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    _set_flags(auth_app)
    refused = await _promote(
        auth_client, session, event["action_id"], claim_token=token, generation=bound["generation"]
    )
    assert refused == {"promoted": False, "refused": "turned_off"}


async def test_promotion_is_the_owners_alone(
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
) -> None:
    session, event, token, _request = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    refused = await _promote(
        auth_client,
        session,
        event["action_id"],
        claim_token=token,
        generation=bound["generation"],
        headers=_ADMIN,
    )
    assert refused == {"promoted": False, "refused": "not_owner"}


@pytest.mark.parametrize(
    ("rebind", "device_id", "refused"),
    [
        pytest.param(None, "device-1", "not_bound", id="unbound-since"),
        pytest.param("device-2", "device-1", "wrong_device", id="taken-by-another-device"),
        pytest.param("device-1", "device-1", "binding_changed", id="rebound-same-device"),
        pytest.param(False, "device-2", "wrong_device", id="another-device-asks"),
    ],
)
async def test_promotion_needs_the_live_binding_to_be_the_callers_bind(
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
    rebind: str | Literal[False] | None,
    device_id: str,
    refused: str,
) -> None:
    session, event, token, _request = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    if rebind is not False:
        await _bind(auth_client, session, rebind)
    answer = await _promote(
        auth_client,
        session,
        event["action_id"],
        claim_token=token,
        generation=bound["generation"],
        device_id=device_id,
    )
    assert answer == {"promoted": False, "refused": refused}


async def test_promotion_needs_the_held_lease(
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
) -> None:
    session, event, _token, _request = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    refused = await _promote(
        auth_client,
        session,
        event["action_id"],
        claim_token="not-the-lease",
        generation=bound["generation"],
    )
    assert refused == {"promoted": False, "refused": "wrong_token"}


@pytest.mark.usefixtures("_keep_action_claimable")
async def test_an_unclaimed_action_cant_be_promoted(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        bound = (await _bind_if_unbound(auth_client, session_id, "device-1")).json()
        refused = await _promote(
            auth_client,
            session_id,
            event["action_id"],
            claim_token="anything",
            generation=bound["generation"],
        )
        assert refused == {"promoted": False, "refused": "wrong_token"}
    finally:
        await _abandon(request_task)


async def test_a_finished_action_cant_be_promoted(
    auth_client: httpx.AsyncClient,
    held_unbound_action: tuple[str, dict[str, Any], str, asyncio.Task[httpx.Response]],
) -> None:
    session, event, token, request_task = held_unbound_action
    bound = (await _bind_if_unbound(auth_client, session, "device-1")).json()
    await auth_client.post(
        f"/v1/sessions/{session}/browser/action_result/{event['action_id']}",
        json={"result": {"ok": True}, "claim_token": token},
        headers=_OWNER,
    )
    await request_task
    refused = await _promote(
        auth_client, session, event["action_id"], claim_token=token, generation=bound["generation"]
    )
    assert refused == {"promoted": False, "refused": "expired"}


@pytest.mark.usefixtures("_keep_action_claimable")
async def test_an_action_issued_bound_is_claimed_not_promoted(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    bound = (await _bind_if_unbound(auth_client, session_id, "device-1")).json()
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        assert event["bound_device"] == "device-1"
        embedded = await _claim(auth_client, session_id, event["action_id"])
        refused = await _promote(
            auth_client,
            session_id,
            event["action_id"],
            claim_token=embedded["claim_token"],
            generation=bound["generation"],
        )
        assert refused == {"promoted": False, "refused": "issued_bound"}
    finally:
        await _abandon(request_task)


@pytest.mark.usefixtures("_keep_action_claimable")
async def test_an_ineligible_action_cant_be_promoted(
    auth_client: httpx.AsyncClient, session_id: str
) -> None:
    request_task, event = await _park(auth_client, session_id, eligible=None)
    try:
        assert event is not None
        assert event["mac_chrome_eligible"] is False
        embedded = await _claim(auth_client, session_id, event["action_id"])
        bound = (await _bind_if_unbound(auth_client, session_id, "device-1")).json()
        refused = await _promote(
            auth_client,
            session_id,
            event["action_id"],
            claim_token=embedded["claim_token"],
            generation=bound["generation"],
        )
        assert refused == {"promoted": False, "refused": "not_eligible"}
    finally:
        await _abandon(request_task)


# ── the bound device's head start ────────────────────────────────


class _ObservedHeadStart(asyncio.Event):
    """A head start whose waiters can be seen, so a test knows an embedded claim waits."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = asyncio.Event()

    async def wait(self) -> Literal[True]:
        self.waiting.set()
        return await super().wait()


def _observe_head_start(action_id: str) -> _ObservedHeadStart:
    observed = _ObservedHeadStart()
    sessions_routes._browser_action_mac_chrome[action_id].head_start_over = observed
    return observed


@pytest.fixture
def _extend_bound_device_head_start(monkeypatch: pytest.MonkeyPatch) -> None:
    # The action records its deadline when bound_action publishes it.
    monkeypatch.setattr(sessions_routes, "_BROWSER_ACTION_MAC_CHROME_HEAD_START_S", 5.0)


@pytest.mark.usefixtures("_keep_action_claimable", "_extend_bound_device_head_start")
async def test_the_bound_device_wins_over_an_earlier_embedded_claim(
    auth_client: httpx.AsyncClient, bound_action: tuple[str, dict[str, Any]]
) -> None:
    session, event = bound_action
    head_start = _observe_head_start(event["action_id"])
    embedded = asyncio.create_task(_claim(auth_client, session, event["action_id"]))
    await asyncio.wait_for(head_start.waiting.wait(), 5)
    assert not embedded.done()

    mac = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert mac["claimed"] is True
    assert await asyncio.wait_for(embedded, 1.0) == {"claimed": False}


@pytest.mark.usefixtures("_keep_action_claimable", "_extend_bound_device_head_start")
async def test_a_non_owner_naming_the_bound_device_keeps_the_head_start(
    auth_client: httpx.AsyncClient, bound_action: tuple[str, dict[str, Any]]
) -> None:
    session, event = bound_action
    refused = await _claim(
        auth_client, session, event["action_id"], headers=_ADMIN, body=_MAC_CHROME
    )
    assert refused == {"claimed": False, "refused": "not_owner"}
    embedded = asyncio.create_task(_claim(auth_client, session, event["action_id"]))
    mac = await _claim(auth_client, session, event["action_id"], body=_MAC_CHROME)
    assert mac["claimed"] is True
    assert await asyncio.wait_for(embedded, 1.0) == {"claimed": False}


@pytest.mark.usefixtures("_keep_action_claimable", "_extend_bound_device_head_start")
async def test_an_embedded_claim_takes_the_action_after_the_head_start(
    auth_client: httpx.AsyncClient,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=routes_browser.__name__)
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        mac_action = sessions_routes._browser_action_mac_chrome[event["action_id"]]
        head_start = _observe_head_start(event["action_id"])
        embedded = asyncio.create_task(_claim(auth_client, session_id, event["action_id"]))
        await asyncio.wait_for(head_start.waiting.wait(), 5)
        assert not embedded.done()
        loop = asyncio.get_running_loop()
        assert loop.time() < mac_action.head_start_ends_at
        real_loop_time = loop.time
        clock_offset = mac_action.head_start_ends_at - real_loop_time()
        # Advance the loop clock once the claim waits, so the real timeout expires.
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: real_loop_time() + clock_offset)
            claim = await embedded
            assert claim["claimed"] is True
            assert loop.time() >= mac_action.head_start_ends_at
            assert "didn't claim within its head start" in caplog.text
            late = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
            assert late == {"claimed": False}
    finally:
        await _abandon(request_task)


@pytest.mark.usefixtures("_keep_action_claimable")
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
            _ADMIN,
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


@pytest.mark.usefixtures("_keep_action_claimable", "_extend_bound_device_head_start")
async def test_a_refused_bound_device_ends_the_head_start(
    auth_client: httpx.AsyncClient,
    session_id: str,
) -> None:
    await _bind(auth_client, session_id, "device-1")
    request_task, event = await _park(auth_client, session_id)
    try:
        assert event is not None
        mac_action = sessions_routes._browser_action_mac_chrome[event["action_id"]]
        head_start = _observe_head_start(event["action_id"])
        embedded = asyncio.create_task(_claim(auth_client, session_id, event["action_id"]))
        await asyncio.wait_for(head_start.waiting.wait(), 5)
        assert not embedded.done()
        await _bind(auth_client, session_id, None)
        refused = await _claim(auth_client, session_id, event["action_id"], body=_MAC_CHROME)
        assert refused == {"claimed": False, "refused": "binding_changed"}
        assert (await asyncio.wait_for(embedded, 1.0))["claimed"] is True
        assert asyncio.get_running_loop().time() < mac_action.head_start_ends_at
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
        claim = await _claim(auth_client, session_id, event["action_id"], body=body)
        assert claim["claimed"] is True
        assert time.monotonic() - started < 1.0
        loser = await _claim(auth_client, session_id, event["action_id"])
        assert loser == {"claimed": False}
    finally:
        await _abandon(request_task)
