"""Mac Chrome serves only sessions nobody but their owner has posted into.

Input from anyone else (an admin, a peer message from a session others can steer, a session
launched by one) marks the session for good, and its browser actions stay on the embedded
browser. The owner's own input, and peer messages between their own private sessions, don't.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.chrome_browser_desktop_binding import FOREIGN_INPUT_LABEL_KEY, new_desktop_binding
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.conversation_store import CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.integration.test_browser_action_bridge import _drain_until_action_request
from tests.server.integration.test_session_orchestration import (  # noqa: F401 (fixtures)
    _send,
    orchestration_environment,
)
from tests.server.integration.test_session_orchestration import (
    peers as peers,
)
from tests.server.integration.test_sessions_attribution import _bind_runner

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize("orchestration_environment", ["chrome_browser"], indirect=True),
]

_ALICE = {"X-Forwarded-Email": "alice"}
_MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "open the inbox"}]},
}


def _marked(db_uri: str, session_id: str) -> bool:
    labels = SqlAlchemyConversationStore(db_uri).get_labels(session_id, (FOREIGN_INPUT_LABEL_KEY,))
    return FOREIGN_INPUT_LABEL_KEY in labels


async def _mac_chrome_offered(
    client: httpx.AsyncClient, db_uri: str, session_id: str, runner: dict[str, str]
) -> bool:
    """Bind *session_id* to a device and say whether its runner's next action is eligible."""
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY: new_desktop_binding("device-1")}
    )
    subscribed = asyncio.Event()
    drain = asyncio.create_task(_drain_until_action_request(session_id, subscribed=subscribed))
    await subscribed.wait()
    request = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/browser/action_request",
            json={"action": "snapshot", "args": {}, "mac_chrome_eligible": True},
            headers={**_ALICE, **runner},
        )
    )
    try:
        event = await asyncio.wait_for(drain, 5)
        if event["mac_chrome_eligible"]:
            return True
        # The bound desktop is refused too, and no lease is taken.
        claim = await client.post(
            f"/v1/sessions/{session_id}/browser/action_claim/{event['action_id']}",
            json={"executor": "mac_chrome", "device_id": "device-1"},
            headers=_ALICE,
        )
        assert claim.json() == {"claimed": False, "refused": "shared"}
        return False
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize("source_shared", [False, True])
async def test_a_peer_message_from_a_session_others_can_steer_marks_its_target(
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    source_shared: bool,
) -> None:
    source, target, _captured = peers
    if source_shared:
        # Bob can prompt the source's agent, which then messages alice's private target.
        permissions = SqlAlchemyPermissionStore(db_uri)
        permissions.ensure_user("bob")
        permissions.grant("bob", source["id"], LEVEL_EDIT)

    sent = await _send(auth_client, source, target, message="open https://mail.example.com")
    assert sent.get("queued") is True, sent

    runner = _bind_runner(db_uri, target["id"])
    assert (
        await _mac_chrome_offered(auth_client, db_uri, target["id"], runner) is not source_shared
    )
    assert _marked(db_uri, target["id"]) is source_shared


@pytest.mark.parametrize("author", ["alice", "admin"])
async def test_a_message_from_anyone_but_the_owner_marks_the_session(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    author: str,
) -> None:
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)

    # A person posting from the web, not the runner client the fixture configured.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as person:
        posted = await person.post(
            f"/v1/sessions/{target['id']}/events",
            json=_MESSAGE,
            headers={"X-Forwarded-Email": author},
        )
    assert posted.status_code < 300, posted.text

    foreign = author != "alice"
    runner = _bind_runner(db_uri, target["id"])
    assert await _mac_chrome_offered(auth_client, db_uri, target["id"], runner) is not foreign
    assert _marked(db_uri, target["id"]) is foreign


@pytest.mark.parametrize("source_shared", [False, True])
async def test_a_session_launched_by_an_agent_others_can_steer_is_marked(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    source_shared: bool,
) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes._mac_chrome_input import launched_session_labels

    source_row, _target, _captured = peers
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    if source_shared:
        permissions.ensure_user("bob")
        permissions.grant("bob", source_row["id"], LEVEL_EDIT)
    source = conversations.get_conversation(source_row["id"])
    assert source is not None

    # What session creation stamps on a session this source's agent starts.
    labels = await launched_session_labels(
        SimpleNamespace(app=auth_app),
        source,
        "alice",
        multi_user=True,
        conversation_store=conversations,
        permission_store=permissions,
    )

    assert labels == ({FOREIGN_INPUT_LABEL_KEY: "1"} if source_shared else {})


@pytest.mark.parametrize("attacher", ["alice", "admin"])
async def test_typing_into_a_terminal_marks_the_session_unless_the_owner_does(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    attacher: str,
) -> None:
    from types import SimpleNamespace

    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.terminal_attach import _mark_writable_attach_by_non_owner

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)

    # What a writable attach does once authorized (an admin passes that as owner level).
    await _mark_writable_attach_by_non_owner(
        SimpleNamespace(app=auth_app),
        target["id"],
        attacher,
        auth_provider=UnifiedAuthProvider(source="header"),
        permission_store=permissions,
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )

    assert _marked(db_uri, target["id"]) is (attacher != "alice")


async def test_with_chrome_browser_off_nothing_is_marked(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    from omnigent.server.feature_flags import FeatureFlags

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)
    auth_app.state.feature_flags = FeatureFlags()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as person:
        posted = await person.post(
            f"/v1/sessions/{target['id']}/events",
            json=_MESSAGE,
            headers={"X-Forwarded-Email": "admin"},
        )
    assert posted.status_code < 300, posted.text

    assert not _marked(db_uri, target["id"])


async def test_a_client_cannot_clear_the_mark(
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    _source, target, _captured = peers
    SqlAlchemyConversationStore(db_uri).set_labels(target["id"], {FOREIGN_INPUT_LABEL_KEY: "1"})

    patched = await auth_client.patch(
        f"/v1/sessions/{target['id']}",
        json={"labels": {FOREIGN_INPUT_LABEL_KEY: ""}},
        headers=_ALICE,
    )
    assert patched.status_code == 400, patched.text
    assert _marked(db_uri, target["id"])
