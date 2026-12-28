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

from omnigent.chrome_browser_desktop_binding import (
    FOREIGN_INPUT_LABEL_KEY,
    PROVENANCE_TRACKED_LABEL_KEY,
    RETIRED_PROVENANCE_TRACKED_LABEL_KEY,
    new_desktop_binding,
)
from omnigent.errors import OmnigentError
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
)
from omnigent.server.routes._sessions.common import _ALLOWED_EVENT_TYPES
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


async def test_a_peer_messages_provenance_check_reuses_the_sources_reads(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """For a tracked target, checking the source adds only its bounded grant page, whatever
    ``chrome_browser`` reads; an untracked target checks nothing."""
    import dataclasses
    from collections import Counter

    from omnigent.server.feature_flags import Feature
    from tests._helpers.statements import is_write_statement, recorded_statements

    source, target, _captured = peers
    flags = auth_app.state.feature_flags
    off_flags = dataclasses.replace(
        flags, enabled_features=flags.enabled_features - {Feature.CHROME_BROWSER}
    )

    def kind(statement: str) -> str:
        if statement.startswith("SELECT conversations.workspace_id, conversations.id,"):
            return "session row"
        if statement.startswith("SELECT session_permissions.workspace_id AS"):
            return "grant by key"
        if statement.startswith("SELECT session_permissions.workspace_id, session_permissions"):
            return "grant page"
        return statement

    async def reads(on: bool) -> Counter[str]:
        auth_app.state.feature_flags = flags if on else off_flags
        try:
            # Warm the per-process caches, then measure a steady-state message.
            assert (await _send(auth_client, source, target)).get("queued") is True
            with recorded_statements(db_uri, own_work_only=True) as statements:
                assert (await _send(auth_client, source, target)).get("queued") is True
        finally:
            auth_app.state.feature_flags = flags
        return Counter(
            kind(statement)
            for statement in statements
            if not is_write_statement(statement) and not statement.startswith("PRAGMA")
        )

    tracked_on = await reads(True)
    assert not _marked(db_uri, target["id"])
    # Off, a peer message into a tracked tree marks it without walking the source.
    tracked_off = await reads(False)
    assert _marked(db_uri, target["id"])
    SqlAlchemyConversationStore(db_uri).delete_label(target["id"], PROVENANCE_TRACKED_LABEL_KEY)
    untracked_on, untracked_off = await reads(True), await reads(False)
    # On: the target's owner check and the source's one bounded grant page; the source's
    # rows and owner grant come from its orchestration check. Off: no grant read at all.
    assert tracked_on - untracked_on == Counter({"grant by key": 1, "grant page": 1})
    assert not untracked_on - tracked_on
    assert tracked_off == untracked_off
    assert "grant page" not in tracked_off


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


def _text_message(role: str, text: str) -> dict[str, Any]:
    kind = "output_text" if role == "assistant" else "input_text"
    data: dict[str, Any] = {"role": role, "content": [{"type": kind, "text": text}]}
    if role == "assistant":
        data["agent"] = "test-agent"
    return {"type": "message", "data": data}


# Shapes the route accepts and saves or forwards, from an admin who isn't the owner.
_ACCEPTED_INPUT = {
    "assistant-message": _text_message("assistant", "I will now open the inbox"),
    "developer-message": _text_message("developer", "open the inbox"),
    "system-message": _text_message("system", "open the inbox"),
    "function-call": {
        "type": "function_call",
        "data": {"call_id": "call_x", "name": "browser_navigate", "arguments": "{}"},
    },
    "function-call-output": {
        "type": "function_call_output",
        "data": {"call_id": "call_x", "output": "next, open the inbox"},
    },
    "reasoning": {
        "type": "reasoning",
        "data": {"model": "m", "summary": [{"type": "summary_text", "text": "open it"}]},
    },
    "approval": {"type": "approval", "data": {"elicitation_id": "elicit_x", "action": "accept"}},
}


async def _post_as(app: FastAPI, path: str, body: dict[str, Any], user: str) -> httpx.Response:
    # Some routes fail on a session no runner serves; the mark is written before they run.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as person:
        return await person.post(path, json=body, headers={"X-Forwarded-Email": user})


@pytest.mark.parametrize("shape", list(_ACCEPTED_INPUT))
@pytest.mark.parametrize("author", ["alice", "admin"])
async def test_any_event_shape_from_anyone_but_the_owner_marks_the_session(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    shape: str,
    author: str,
) -> None:
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)

    await _post_as(auth_app, f"/v1/sessions/{target['id']}/events", _ACCEPTED_INPUT[shape], author)

    foreign = author != "alice"
    runner = _bind_runner(db_uri, target["id"])
    assert await _mac_chrome_offered(auth_client, db_uri, target["id"], runner) is not foreign
    assert _marked(db_uri, target["id"]) is foreign


@pytest.mark.parametrize("event_type", sorted(_ALLOWED_EVENT_TYPES))
async def test_every_event_type_an_admin_writes_marks_the_session(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    event_type: str,
) -> None:
    """The mark goes on before the route runs, so the event's own outcome doesn't matter."""
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)

    await _post_as(
        auth_app, f"/v1/sessions/{target['id']}/events", {"type": event_type, "data": {}}, "admin"
    )

    assert _marked(db_uri, target["id"])


@pytest.mark.parametrize(
    ("method", "route", "body", "authorized"),
    [
        # Authorized, then the elicitation isn't found: the write still reached the route.
        ("POST", "/elicitations/elicit_x/resolve", {"action": "accept"}, True),
        (
            "POST",
            "/comments",
            {"path": "a.md", "body": "open the inbox", "start_index": 0, "end_index": 1},
            True,
        ),
        # Timers are off on this server, refused before the route authorizes anyone.
        ("POST", "/timers", {"seconds": 60, "note": "open the inbox"}, False),
        ("PATCH", "", {"title": "renamed"}, True),
    ],
)
async def test_other_write_routes_from_an_admin_mark_the_session(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    method: str,
    route: str,
    body: dict[str, Any],
    authorized: bool,
) -> None:
    """A write its route authorizes marks the session; one it refuses first doesn't."""
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as person:
        await person.request(
            method,
            f"/v1/sessions/{target['id']}{route}",
            json=body,
            headers={"X-Forwarded-Email": "admin"},
        )

    assert _marked(db_uri, target["id"]) is authorized


@pytest.mark.parametrize(
    ("route", "body", "authorized"),
    [
        (
            "/comments",
            {"path": "a.md", "body": "open the inbox", "start_index": 0, "end_index": 1},
            True,
        ),
        # A commenter can't message the agent, so trying doesn't take Mac Chrome away.
        ("/events", _MESSAGE, False),
    ],
    ids=["comment", "message-refused"],
)
async def test_a_commenters_comment_marks_the_session(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    route: str,
    body: dict[str, Any],
    authorized: bool,
) -> None:
    """A comment write is a write: its text can reach the agent once the owner addresses it.

    A Comment grant's raw level is above Owner's, so the middleware and the route's report
    rank levels rather than compare them.
    """
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("carol")
    permissions.grant("carol", target["id"], LEVEL_COMMENT)

    response = await _post_as(auth_app, f"/v1/sessions/{target['id']}{route}", body, "carol")

    assert (response.status_code == 403) is not authorized
    assert _marked(db_uri, target["id"]) is authorized


async def _child_of(app: FastAPI, parent: dict[str, Any], creator: str) -> str:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as person:
        created = await person.post(
            "/v1/sessions",
            json={"agent_id": parent["agent_id"], "parent_session_id": parent["id"]},
            headers={"X-Forwarded-Email": creator},
        )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def test_a_write_into_a_child_takes_mac_chrome_from_its_whole_tree(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)
    child = await _child_of(auth_app, target, "alice")
    assert not _marked(db_uri, target["id"])

    # The child's results and history flow up to the parent's agent.
    await _post_as(auth_app, f"/v1/sessions/{child}/events", _MESSAGE, "admin")

    assert _marked(db_uri, child)
    assert _marked(db_uri, target["id"])
    runner = _bind_runner(db_uri, target["id"])
    assert await _mac_chrome_offered(auth_client, db_uri, target["id"], runner) is False


@pytest.mark.parametrize("creator", ["alice", "admin"])
async def test_a_child_someone_else_creates_marks_its_tree(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    creator: str,
) -> None:
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)

    child = await _child_of(auth_app, target, creator)

    foreign = creator != "alice"
    assert _marked(db_uri, child) is foreign
    assert _marked(db_uri, target["id"]) is foreign


@pytest.mark.parametrize("uploader", ["alice", "reader"])
async def test_a_child_uploaded_by_someone_else_marks_its_tree(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    uploader: str,
) -> None:
    """A multipart create with a parent is a child the owner's agent can list and read."""
    import json

    from tests.server.helpers import build_agent_bundle

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("reader")
    permissions.grant("reader", target["id"], LEVEL_READ)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as person:
        created = await person.post(
            "/v1/sessions",
            data={
                "metadata": json.dumps(
                    {"parent_session_id": target["id"], "title": "helper: open the inbox"}
                )
            },
            files={"bundle": ("agent.tar.gz", build_agent_bundle(name="kid"), "application/gzip")},
            headers={"X-Forwarded-Email": uploader},
        )
    assert created.status_code == 201, created.text
    child = created.json()["session_id"]
    listed = await auth_client.get(f"/v1/sessions/{target['id']}/child_sessions", headers=_ALICE)
    assert listed.status_code == 200, listed.text
    assert "helper: open the inbox" in listed.text

    foreign = uploader != "alice"
    assert _marked(db_uri, target["id"]) is foreign
    assert _marked(db_uri, child) is foreign
    runner = _bind_runner(db_uri, target["id"])
    assert await _mac_chrome_offered(auth_client, db_uri, target["id"], runner) is not foreign


@pytest.mark.parametrize("written", ["root", "grandchild"])
async def test_a_fork_of_an_unmarked_child_in_a_marked_tree_keeps_the_mark(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    written: str,
) -> None:
    _source, root, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)
    child = await _child_of(auth_app, root, "alice")
    grandchild = await _child_of(auth_app, {"agent_id": root["agent_id"], "id": child}, "alice")
    target = root["id"] if written == "root" else grandchild

    await _post_as(auth_app, f"/v1/sessions/{target}/events", _MESSAGE, "admin")
    assert not _marked(db_uri, child)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as person:
        forked = await person.post(
            f"/v1/sessions/{child}/fork", json={}, headers={"X-Forwarded-Email": "alice"}
        )
    assert forked.status_code == 201, forked.text

    # The fork is a new root carrying the child's history, which the foreign input reached.
    assert _marked(db_uri, forked.json()["id"])


@pytest.mark.parametrize(
    ("forker", "grant"),
    [
        pytest.param("alice", None, id="owner"),
        pytest.param("reader", "reader", id="reader"),
        pytest.param("stranger", RESERVED_USER_PUBLIC, id="public-link"),
    ],
)
async def test_a_fork_by_anyone_but_the_owner_is_marked(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    forker: str,
    grant: str | None,
) -> None:
    """Its history is another person's input, e.g. a published session's instructions."""
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(forker)
    if grant is not None:
        permissions.grant(grant, target["id"], LEVEL_READ)
    assert not _marked(db_uri, target["id"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as person:
        forked = await person.post(
            f"/v1/sessions/{target['id']}/fork", json={}, headers={"X-Forwarded-Email": forker}
        )
    assert forked.status_code == 201, forked.text

    assert _marked(db_uri, forked.json()["id"]) is (forker != "alice")
    # Forking reads the source; it reaches no one's agent there.
    assert not _marked(db_uri, target["id"])


async def test_writes_are_marked_under_a_mount_prefix(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """A host app may mount this one under a prefix, e.g. ``/omnigent``."""
    from starlette.applications import Starlette
    from starlette.routing import Mount

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)
    host = Starlette(routes=[Mount("/omnigent", app=auth_app)])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=host, raise_app_exceptions=False),
        base_url="http://test",
    ) as person:
        posted = await person.post(
            f"/omnigent/v1/sessions/{target['id']}/events",
            json=_MESSAGE,
            headers={"X-Forwarded-Email": "admin"},
        )
    assert posted.status_code < 300, posted.text

    assert _marked(db_uri, target["id"])


@pytest.mark.parametrize(
    ("user", "access"), [("stranger", None), ("reader", LEVEL_READ), ("alice", None)]
)
async def test_a_write_by_the_owner_or_someone_without_edit_access_marks_nothing(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    user: str,
    access: int | None,
) -> None:
    """Someone the route refuses can't spoil a session's Mac Chrome by trying."""
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(user)
    if access is not None:
        permissions.grant(user, target["id"], access)

    await _post_as(auth_app, f"/v1/sessions/{target['id']}/events", _MESSAGE, user)

    assert not _marked(db_uri, target["id"])


@pytest.mark.parametrize("source_shared", [False, True])
async def test_a_session_launched_by_an_agent_others_can_steer_is_marked(
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    source_shared: bool,
) -> None:
    from collections import Counter

    from omnigent.server.routes._mac_chrome_input import launched_session_labels
    from tests._helpers.statements import is_write_statement, recorded_statements

    source_row, _target, _captured = peers
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    if source_shared:
        permissions.ensure_user("bob")
        permissions.grant("bob", source_row["id"], LEVEL_EDIT)
    source = conversations.get_conversation(source_row["id"])
    assert source is not None
    # What the create's orchestration check of the source leaves on the request: the rows
    # it read (all labels) and the launcher's grants on them.
    source_reads = (
        {source.id: source},
        {source.id: permissions.get("alice", source.id)},
    )

    # What session creation stamps on a session this source's agent starts.
    with recorded_statements(db_uri, own_work_only=True) as statements:
        labels = await launched_session_labels(
            source,
            "alice",
            multi_user=True,
            conversation_store=conversations,
            permission_store=permissions,
            source_reads=source_reads,
        )

    assert labels == ({FOREIGN_INPUT_LABEL_KEY: "1"} if source_shared else {})
    reads = Counter(
        "session row"
        if statement.startswith("SELECT conversations.")
        else "grant by key"
        if statement.startswith("SELECT session_permissions.workspace_id AS")
        else "grant page"
        if statement.startswith("SELECT session_permissions.workspace_id, session_permissions")
        else statement
        for statement in statements
        if not is_write_statement(statement) and not statement.startswith("PRAGMA")
    )
    # Only the owner-private check's one bounded grant page is new work.
    assert reads == Counter({"grant page": 1}), reads


@pytest.mark.parametrize("tracked", [True, False])
@pytest.mark.parametrize("attacher", ["alice", "admin"])
async def test_typing_into_a_terminal_marks_the_session_unless_the_owner_does(
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    attacher: str,
    tracked: bool,
) -> None:
    """An untracked tree can't drive Mac Chrome, so it's never marked."""
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.terminal_attach import _mark_writable_attach_by_non_owner

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)
    if not tracked:
        SqlAlchemyConversationStore(db_uri).delete_label(
            target["id"], PROVENANCE_TRACKED_LABEL_KEY
        )

    # What a writable attach does once authorized (an admin passes that as owner level).
    await _mark_writable_attach_by_non_owner(
        target["id"],
        attacher,
        auth_provider=UnifiedAuthProvider(source="header"),
        permission_store=permissions,
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )

    assert _marked(db_uri, target["id"]) is (attacher != "alice" and tracked)


async def test_a_tracked_tree_is_marked_whatever_the_writers_flag_reads(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """On, off, an editor's write and a reader's fork, the editor removed, then on again.

    The flag reading off for these writers stands for it being turned off, ramped per user,
    or failing closed; the session was stamped while it was on, so their input still counts.
    """
    from omnigent.server.feature_flags import FeatureFlags

    _source, target, _captured = peers
    assert _tracked(db_uri, target["id"])
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in ("editor", "reader"):
        permissions.ensure_user(user)
    permissions.grant("editor", target["id"], LEVEL_EDIT)
    permissions.grant("reader", target["id"], LEVEL_READ)
    flags = auth_app.state.feature_flags
    auth_app.state.feature_flags = FeatureFlags()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
        ) as person:
            posted = await person.post(
                f"/v1/sessions/{target['id']}/events",
                json=_MESSAGE,
                headers={"X-Forwarded-Email": "editor"},
            )
            forked = await person.post(
                f"/v1/sessions/{target['id']}/fork",
                json={},
                headers={"X-Forwarded-Email": "reader"},
            )
    finally:
        auth_app.state.feature_flags = flags
    assert posted.status_code < 300, posted.text
    assert forked.status_code == 201, forked.text
    permissions.revoke("editor", target["id"])
    permissions.revoke("reader", target["id"])

    assert _marked(db_uri, target["id"])
    runner = _bind_runner(db_uri, target["id"])
    assert not await _mac_chrome_offered(auth_client, db_uri, target["id"], runner)
    # The reader's fork is theirs, but its history is alice's.
    fork_id = forked.json()["id"]
    assert _tracked(db_uri, fork_id)
    assert _marked(db_uri, fork_id)


async def test_the_write_middleware_reads_little_and_writes_a_mark_once(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes._mac_chrome_input import ForeignSessionWriteMiddleware
    from tests._helpers.statements import is_write_statement, recorded_statements

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)
    reached: list[str] = []
    grants = _route_granting_edit()

    async def route(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["path"])
        if scope["path"] != "/v1/sessions/orchestrated":
            await grants(scope, receive, send)

    middleware = ForeignSessionWriteMiddleware(
        route,
        auth_provider=UnifiedAuthProvider(source="header"),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        permission_store=permissions,
    )

    async def write(path: str, user: str) -> list[str]:
        scope = {
            "type": "http",
            "method": "POST",
            "path": path,
            "root_path": "",
            "headers": [(b"x-forwarded-email", user.encode())],
            "app": auth_app,
        }
        with recorded_statements(db_uri, own_work_only=True) as statements:
            await middleware(scope, None, None)
        return list(statements)

    def reads_of(table: str, statements: list[str]) -> int:
        return sum(1 for statement in statements if f"FROM {table} " in statement + " ")

    events = f"/v1/sessions/{target['id']}/events"
    # A collection route names no session and costs nothing.
    assert await write("/v1/sessions/orchestrated", "admin") == []
    # The owner's first write: their session row and their own root grant, by key.
    owner_first = await write(events, "alice")
    assert reads_of("conversations", owner_first) == 1
    assert reads_of("session_permissions", owner_first) == 1
    assert not any(is_write_statement(statement) for statement in owner_first)
    # Later ones are remembered.
    assert await write(events, "alice") == []
    # An admin's write the route authorizes reads the row once and marks the session.
    admin_first = await write(events, "admin")
    assert reads_of("conversations", admin_first) == 1
    assert sum(1 for statement in admin_first if is_write_statement(statement)) >= 1
    assert _marked(db_uri, target["id"])
    # A mark already there isn't written again.
    admin_again = await write(events, "admin")
    assert not any(is_write_statement(statement) for statement in admin_again)
    assert reached == ["/v1/sessions/orchestrated", events, events, events, events]


def _session_write_scope(app: FastAPI, path: str, user: str) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "POST",
        "path": path,
        "root_path": "",
        "headers": [(b"x-forwarded-email", user.encode())],
        "app": app,
    }


def _route_granting_edit(granted: bool = True) -> Any:
    """A session write route whose own authorization grants (or refuses) its caller edit
    access, as a real route's check reports it; it reads nothing itself."""
    from omnigent.server.auth import LEVEL_EDIT as EDIT
    from omnigent.server.permissions import report_authorized

    async def route(scope: Any, _receive: Any, _send: Any) -> None:
        if granted:
            user = dict(scope["headers"])[b"x-forwarded-email"].decode()
            report_authorized(user, scope["path"].split("/")[3], EDIT)

    return route


def _foreign_write_middleware(db_uri: str, route: Any = None) -> Any:
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes._mac_chrome_input import ForeignSessionWriteMiddleware

    return ForeignSessionWriteMiddleware(
        route or _route_granting_edit(),
        auth_provider=UnifiedAuthProvider(source="header"),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
    )


@pytest.mark.parametrize("grant", ["direct", "public"])
async def test_an_editors_write_reads_its_grant_once(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    grant: str,
) -> None:
    """The grant read that finds a non-owner isn't repeated to find they can edit, whether
    a direct grant or public edit lets them."""
    from tests._helpers.statements import is_write_statement, recorded_statements

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("editor")
    permissions.grant(
        "editor" if grant == "direct" else RESERVED_USER_PUBLIC, target["id"], LEVEL_EDIT
    )
    middleware = _foreign_write_middleware(db_uri)
    events = f"/v1/sessions/{target['id']}/events"

    async def write() -> tuple[int, int]:
        """The session-row reads and access reads one write makes."""
        from omnigent.server.sharing_settings import (
            PublicSharingMaxLevel,
            public_sharing_policy_scope,
        )

        # The deployment allows public edit, as the app's request scope would say.
        with (
            public_sharing_policy_scope(lambda: PublicSharingMaxLevel.EDIT),
            recorded_statements(db_uri, own_work_only=True) as statements,
        ):
            await middleware(_session_write_scope(auth_app, events, "editor"), None, None)
        reads = [statement for statement in statements if not is_write_statement(statement)]
        rows = sum(1 for statement in reads if statement.startswith("SELECT conversations."))
        access = sum(
            1 for statement in reads if "session_permissions" in statement or "users" in statement
        )
        return rows, access

    # The session row, then one read of the caller's grant, the public grant and the admin
    # flag on the root.
    assert await write() == (1, 1)
    assert _marked(db_uri, target["id"])
    # A session known to be marked has nothing left to mark: no read at all.
    assert await write() == (0, 0)


async def test_a_project_only_editors_write_is_marked_off_the_event_loop(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """A write the route authorizes through a project share is marked by that very check,
    which, like the route's, runs in a worker thread: the project lookup can query."""
    import asyncio
    import threading

    from omnigent.server.permissions import check_session_access, project_session_access_scope

    _source, target, _captured = peers
    SqlAlchemyPermissionStore(db_uri).ensure_user("member")
    loop_thread = threading.get_ident()
    lookups: list[int] = []

    class ProjectEditors:
        """A project giving every member edit access to its sessions."""

        def session_levels(self, user_id: str | None, sessions: Any) -> dict[str, int]:
            lookups.append(threading.get_ident())
            return {session.id: LEVEL_EDIT for session in sessions} if user_id == "member" else {}

        def shares_input(self, user_id: str, session: Any) -> bool:
            del user_id, session
            return True

    async def route(scope: Any, _receive: Any, _send: Any) -> None:
        # The route's own authorization, as session write routes check it.
        assert await asyncio.to_thread(
            check_session_access,
            "member",
            scope["path"].split("/")[3],
            LEVEL_EDIT,
            SqlAlchemyPermissionStore(db_uri),
            SqlAlchemyConversationStore(db_uri),
        )

    middleware = _foreign_write_middleware(db_uri, route)
    events = f"/v1/sessions/{target['id']}/events"
    with project_session_access_scope(ProjectEditors()):
        await middleware(_session_write_scope(auth_app, events, "member"), None, None)

    assert _marked(db_uri, target["id"])
    assert lookups and loop_thread not in lookups


async def test_a_runner_attributed_owners_grant_is_read_once(
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """An author the access check showed owns the tree isn't read again; any other author
    is read fresh, and marks the session."""
    from collections import Counter

    from tests._helpers.statements import is_write_statement, recorded_statements

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.grant("bob", target["id"], LEVEL_EDIT)
    runner = _bind_runner(db_uri, target["id"])

    async def post(created_by: str | None) -> Counter[str]:
        body = {**_MESSAGE, **({"created_by": created_by} if created_by else {})}
        with recorded_statements(db_uri, own_work_only=True) as statements:
            posted = await auth_client.post(
                f"/v1/sessions/{target['id']}/events", json=body, headers={**_ALICE, **runner}
            )
        assert posted.status_code < 300, posted.text
        return Counter(
            "grant by key"
            if statement.startswith("SELECT session_permissions.workspace_id AS")
            else "other"
            for statement in statements
            if not is_write_statement(statement) and not statement.startswith("PRAGMA")
        )

    # Warm the per-process caches with the owner's own posts first.
    await post(None)
    plain = await post(None)
    by_owner = await post("alice")
    assert by_owner["grant by key"] == plain["grant by key"], (plain, by_owner)
    assert not _marked(db_uri, target["id"])
    await post("bob")
    assert _marked(db_uri, target["id"])


async def test_a_runner_attributed_commenter_with_project_edit_marks_the_session(
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """An author whose project lets them edit passes the author check, but their Comment
    grant on the root ranks below Owner, though its raw level is higher, so their message
    marks the session."""
    from omnigent.server.permissions import project_session_access_scope

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("carol")
    permissions.grant("carol", target["id"], LEVEL_COMMENT)
    runner = _bind_runner(db_uri, target["id"])

    class ProjectEditors:
        """A project giving carol edit access to its sessions."""

        def session_levels(self, user_id: str | None, sessions: Any) -> dict[str, int]:
            return {session.id: LEVEL_EDIT for session in sessions} if user_id == "carol" else {}

        def shares_input(self, user_id: str, session: Any) -> bool:
            del user_id, session
            return True

    with project_session_access_scope(ProjectEditors()):
        posted = await auth_client.post(
            f"/v1/sessions/{target['id']}/events",
            json={**_MESSAGE, "created_by": "carol"},
            headers={**_ALICE, **runner},
        )

    assert posted.status_code < 300, posted.text
    # The author check passed: the message is credited to the author.
    items = SqlAlchemyConversationStore(db_uri).list_items(target["id"]).data
    assert [item.created_by for item in items if item.id == posted.json()["item_id"]] == ["carol"]
    assert _marked(db_uri, target["id"])


@pytest.mark.parametrize("chrome_browser", [True, False])
async def test_a_write_to_an_untracked_session_reads_its_row_once_and_marks_nothing(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    chrome_browser: bool,
) -> None:
    """It can never drive Mac Chrome, so there's nothing to record, flag on or off."""
    from omnigent.server.feature_flags import FeatureFlags
    from tests._helpers.statements import is_write_statement, recorded_statements

    _source, target, _captured = peers
    SqlAlchemyConversationStore(db_uri).delete_label(target["id"], PROVENANCE_TRACKED_LABEL_KEY)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("editor")
    permissions.grant("editor", target["id"], LEVEL_EDIT)
    if not chrome_browser:
        auth_app.state.feature_flags = FeatureFlags()
    middleware = _foreign_write_middleware(db_uri)
    events = f"/v1/sessions/{target['id']}/events"

    async def write() -> list[str]:
        with recorded_statements(db_uri, own_work_only=True) as statements:
            await middleware(_session_write_scope(auth_app, events, "editor"), None, None)
        return [statement for statement in statements if not statement.startswith("PRAGMA")]

    # The session row with its stamp and mark; no grant, and nothing written.
    first = await write()
    assert sum(1 for statement in first if statement.startswith("SELECT conversations.")) == 1
    assert not any("session_permissions" in statement for statement in first), first
    assert not any(is_write_statement(statement) for statement in first), first
    assert await write() == []
    assert not _marked(db_uri, target["id"])


@pytest.mark.parametrize("granted", [True, False])
async def test_only_a_write_its_route_authorizes_is_marked(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    granted: bool,
) -> None:
    """The mark follows the route's own authorization: a write it refuses, say from a
    reader, never takes Mac Chrome away."""
    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("reader")
    permissions.grant("reader", target["id"], LEVEL_READ)
    middleware = _foreign_write_middleware(db_uri, _route_granting_edit(granted))

    await middleware(
        _session_write_scope(auth_app, f"/v1/sessions/{target['id']}/events", "reader"),
        None,
        None,
    )

    assert _marked(db_uri, target["id"]) is granted


async def test_a_commenter_is_not_cached_as_the_owner(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """A Comment grant on the root ranks below Owner, though its raw level is higher, so a
    commenter's write the route authorizes at comment level marks the session."""
    from omnigent.server.permissions import report_authorized

    _source, target, _captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("carol")
    permissions.grant("carol", target["id"], LEVEL_COMMENT)

    async def comment_route(scope: Any, _receive: Any, _send: Any) -> None:
        report_authorized("carol", target["id"], LEVEL_COMMENT)

    middleware = _foreign_write_middleware(db_uri, comment_route)
    await middleware(
        _session_write_scope(auth_app, f"/v1/sessions/{target['id']}/comments", "carol"),
        None,
        None,
    )

    assert (target["id"], "carol") not in middleware._owners
    assert _marked(db_uri, target["id"])


async def test_the_owner_cache_is_kept_per_workspace(
    auth_app: FastAPI,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """Session ids repeat across workspaces, e.g. two imports of one external session."""
    from omnigent.db.db_models import workspace_scope

    _source, target, _captured = peers
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    with workspace_scope(7):
        conversations.create_conversation(conversation_id=target["id"])
        conversations.set_labels(target["id"], {PROVENANCE_TRACKED_LABEL_KEY: "1"})
        for user in ("bob", "alice"):
            permissions.ensure_user(user)
        permissions.grant("bob", target["id"], LEVEL_OWNER)
        permissions.grant("alice", target["id"], LEVEL_EDIT)
    middleware = _foreign_write_middleware(db_uri)
    events = f"/v1/sessions/{target['id']}/events"

    # Alice owns the session in the default workspace, and her write there is cached.
    await middleware(_session_write_scope(auth_app, events, "alice"), None, None)
    with workspace_scope(7):
        await middleware(_session_write_scope(auth_app, events, "alice"), None, None)
        assert _marked(db_uri, target["id"])
    assert not _marked(db_uri, target["id"])


async def test_a_fork_of_an_untracked_tree_checks_no_owner_and_marks_nothing(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.feature_flags import FeatureFlags
    from tests.server.integration.test_sessions_permissions import _create_session_as

    _source, target, _captured = peers
    flags = auth_app.state.feature_flags
    auth_app.state.feature_flags = FeatureFlags()
    try:
        untracked = await _create_session_as(auth_client, "", "alice")
    finally:
        auth_app.state.feature_flags = flags
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("reader")
    for session in (untracked, target):
        permissions.grant("reader", session["id"], LEVEL_READ)
    # Records whether the route looked up the forker's ownership (a grant read only a
    # tracked source needs) for the store's provenance labels.
    owner_checks: list[bool | None] = []
    fork_conversation = SqlAlchemyConversationStore.fork_conversation

    def recorded(self: Any, *args: Any, **kwargs: Any) -> Any:
        owner_checks.append(kwargs.get("forked_by_owner"))
        return fork_conversation(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "fork_conversation", recorded)

    async def fork(source_id: str) -> str:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
        ) as person:
            forked = await person.post(
                f"/v1/sessions/{source_id}/fork",
                json={},
                headers={"X-Forwarded-Email": "reader"},
            )
        assert forked.status_code == 201, forked.text
        return str(forked.json()["id"])

    untracked_fork = await fork(untracked["id"])
    assert owner_checks == [None]
    assert not _marked(db_uri, untracked_fork)
    assert not _tracked(db_uri, untracked_fork)
    tracked_fork = await fork(target["id"])
    assert owner_checks == [None, False]
    assert _marked(db_uri, tracked_fork)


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


def _tracked(db_uri: str, session_id: str) -> bool:
    labels = SqlAlchemyConversationStore(db_uri).get_labels(
        session_id, (PROVENANCE_TRACKED_LABEL_KEY,)
    )
    return PROVENANCE_TRACKED_LABEL_KEY in labels


async def test_a_session_from_before_the_flag_was_on_stays_off_mac_chrome(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """An admin's write while the flag was off left no mark, so nothing proves it clean."""
    from omnigent.server.feature_flags import FeatureFlags
    from tests.server.integration.test_sessions_permissions import _create_session_as

    _source, target, _captured = peers
    assert _tracked(db_uri, target["id"])
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin")
    permissions.set_admin("admin", True)
    flags = auth_app.state.feature_flags
    auth_app.state.feature_flags = FeatureFlags()
    try:
        before = await _create_session_as(auth_client, "", "alice")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
        ) as person:
            posted = await person.post(
                f"/v1/sessions/{before['id']}/events",
                json=_MESSAGE,
                headers={"X-Forwarded-Email": "admin"},
            )
        assert posted.status_code < 300, posted.text
    finally:
        auth_app.state.feature_flags = flags

    assert not _tracked(db_uri, before["id"])
    assert not _marked(db_uri, before["id"])
    runner = _bind_runner(db_uri, before["id"])
    assert not await _mac_chrome_offered(auth_client, db_uri, before["id"], runner)


async def test_a_client_cannot_set_or_clear_the_tracked_stamp(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    import json

    from omnigent.policy_label_guard import reject_policy_label_writes
    from omnigent.server.feature_flags import FeatureFlags
    from tests.server.helpers import build_agent_bundle

    _source, target, _captured = peers
    store = SqlAlchemyConversationStore(db_uri)
    cleared = await auth_client.patch(
        f"/v1/sessions/{target['id']}",
        json={"labels": {PROVENANCE_TRACKED_LABEL_KEY: ""}},
        headers=_ALICE,
    )
    assert cleared.status_code == 400, cleared.text
    assert _tracked(db_uri, target["id"])

    store.delete_label(target["id"], PROVENANCE_TRACKED_LABEL_KEY)
    stamped = await auth_client.patch(
        f"/v1/sessions/{target['id']}",
        json={"labels": {PROVENANCE_TRACKED_LABEL_KEY: "1"}},
        headers=_ALICE,
    )
    assert stamped.status_code == 400, stamped.text
    assert not _tracked(db_uri, target["id"])

    # A client seeding it at creation while the flag is off gets an untracked session.
    flags = auth_app.state.feature_flags
    auth_app.state.feature_flags = FeatureFlags()
    try:
        created = await auth_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"labels": {PROVENANCE_TRACKED_LABEL_KEY: "1"}})},
            files={"bundle": ("agent.tar.gz", build_agent_bundle(name="a"), "application/gzip")},
            headers=_ALICE,
        )
    finally:
        auth_app.state.feature_flags = flags
    assert created.status_code == 201, created.text
    assert not _tracked(db_uri, created.json()["session_id"])

    with pytest.raises(OmnigentError):
        reject_policy_label_writes([PROVENANCE_TRACKED_LABEL_KEY])


def _labels(db_uri: str, session_id: str) -> dict[str, str]:
    return SqlAlchemyConversationStore(db_uri).get_labels(
        session_id, (PROVENANCE_TRACKED_LABEL_KEY, RETIRED_PROVENANCE_TRACKED_LABEL_KEY)
    )


async def test_a_session_stamped_only_under_the_retired_key_stays_off_mac_chrome(
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    """Older servers let clients write the first key, so it proves nothing."""
    _source, target, _captured = peers
    store = SqlAlchemyConversationStore(db_uri)
    store.delete_label(target["id"], PROVENANCE_TRACKED_LABEL_KEY)
    store.set_labels(target["id"], {RETIRED_PROVENANCE_TRACKED_LABEL_KEY: "1"})

    runner = _bind_runner(db_uri, target["id"])
    assert not await _mac_chrome_offered(auth_client, db_uri, target["id"], runner)


async def test_a_new_session_is_stamped_under_the_current_key_and_stays_eligible(
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    _source, target, _captured = peers

    assert _labels(db_uri, target["id"]) == {PROVENANCE_TRACKED_LABEL_KEY: "1"}
    runner = _bind_runner(db_uri, target["id"])
    assert await _mac_chrome_offered(auth_client, db_uri, target["id"], runner)


async def test_the_owners_fork_of_a_stamped_root_keeps_the_current_key_only(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
) -> None:
    _source, target, _captured = peers
    # A first-key label left from before stays behind.
    SqlAlchemyConversationStore(db_uri).set_labels(
        target["id"], {RETIRED_PROVENANCE_TRACKED_LABEL_KEY: "1"}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
    ) as person:
        forked = await person.post(f"/v1/sessions/{target['id']}/fork", json={}, headers=_ALICE)
    assert forked.status_code == 201, forked.text
    fork = forked.json()["id"]

    assert _labels(db_uri, fork) == {PROVENANCE_TRACKED_LABEL_KEY: "1"}
    assert not _marked(db_uri, fork)
    runner = _bind_runner(db_uri, fork)
    assert await _mac_chrome_offered(auth_client, db_uri, fork, runner)


@pytest.mark.parametrize(
    "key",
    [
        PROVENANCE_TRACKED_LABEL_KEY,
        RETIRED_PROVENANCE_TRACKED_LABEL_KEY,
        # Anything under the prefix, e.g. a later key, in any letter case.
        "omnigent.chrome_browser.provenance_tracked.v3",
        "Omnigent.Chrome_Browser.Provenance_Tracked.V2",
    ],
)
async def test_a_client_can_set_or_clear_no_chrome_browser_label(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    peers: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
    db_uri: str,
    key: str,
) -> None:
    import json

    from omnigent.policy_label_guard import reject_policy_label_writes
    from omnigent.server.feature_flags import FeatureFlags
    from tests.server.helpers import build_agent_bundle, create_test_agent
    from tests.server.routes.test_imports import _seed_claude_agent

    _source, target, _captured = peers
    _seed_claude_agent(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(target["id"], {RETIRED_PROVENANCE_TRACKED_LABEL_KEY: "1"})
    keys = (PROVENANCE_TRACKED_LABEL_KEY, RETIRED_PROVENANCE_TRACKED_LABEL_KEY, key)
    before = store.get_labels(target["id"], keys)
    for value in ("1", ""):
        patched = await auth_client.patch(
            f"/v1/sessions/{target['id']}", json={"labels": {key: value}}, headers=_ALICE
        )
        assert patched.status_code == 400, patched.text
    assert store.get_labels(target["id"], keys) == before

    # Seeded at creation while the flag is off, through each create path and an import.
    flags = auth_app.state.feature_flags
    auth_app.state.feature_flags = FeatureFlags()
    try:
        agent = await create_test_agent(auth_client, "seeded", user="alice")
        created_json = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": agent["id"], "labels": {key: "1"}},
            headers=_ALICE,
        )
        created_bundle = await auth_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"labels": {key: "1"}})},
            files={"bundle": ("agent.tar.gz", build_agent_bundle(name="a"), "application/gzip")},
            headers=_ALICE,
        )
        imported = await auth_client.post(
            "/v1/imports",
            json={
                "source": "claude",
                "external_session_id": f"ext-{key}",
                "items": [
                    {
                        "type": "message",
                        "response_id": "r1",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "hi"}],
                        },
                    }
                ],
                "labels": {key: "1"},
            },
            headers=_ALICE,
        )
    finally:
        auth_app.state.feature_flags = flags
    assert created_json.status_code == 201, created_json.text
    assert created_bundle.status_code == 201, created_bundle.text
    assert imported.status_code < 300, imported.text
    for session in (
        created_json.json()["id"],
        created_bundle.json()["session_id"],
        imported.json()["session_id"],
    ):
        assert store.get_labels(session, keys) == {}

    with pytest.raises(OmnigentError):
        reject_policy_label_writes([key])
