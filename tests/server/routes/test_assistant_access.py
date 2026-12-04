"""Otto's session is its owner's alone, from every source of access: no one else reaches it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI

from omnigent.server.assistant_sessions import ASSISTANT_AGENT_ID
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER
from omnigent.server.permissions import check_session_access
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.assistant_support import build_app, fake_session_create, person

_ALICE = "alice@example.com"
_BOB = "bob@example.com"
_CAROL = "carol@example.com"
_MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "approve it"}]},
}
_PROJECT_ID = "a" * 32


async def _open_otto(app: FastAPI) -> str:
    async with person(app, _ALICE) as client:
        response = await client.get("/v1/assistant")
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]
    assert session_id is not None
    return session_id


def _grant_directly(db_uri: str, session_id: str, user: str, level: int) -> None:
    """A grant that bypasses the share routes, as a database write would."""
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(user)
    permissions.grant(user, session_id, level)


def _project_with_member(db_uri: str, member: str) -> str:
    """Alice's project, shared with *member*."""
    projects = SqlAlchemyProjectStore(db_uri)
    projects.create(_PROJECT_ID, "shared", _ALICE)
    projects.add_share(_PROJECT_ID, member, user_id=_ALICE)
    return _PROJECT_ID


async def test_otto_cannot_be_shared_with_another_person(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)

    async with person(app, _ALICE) as alice:
        response = await alice.put(
            f"/v1/sessions/{session_id}/permissions", json={"user_id": _BOB, "level": LEVEL_EDIT}
        )

    assert response.status_code == 403, response.text
    assert SqlAlchemyPermissionStore(db_uri).get(_BOB, session_id) is None


async def test_otto_cannot_be_made_public(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)

    async with person(app, _ALICE) as alice:
        response = await alice.put(
            f"/v1/sessions/{session_id}/permissions",
            json={"user_id": "__public__", "level": 1},
        )

    assert response.status_code == 403, response.text
    assert SqlAlchemyPermissionStore(db_uri).get("__public__", session_id) is None


async def test_a_direct_grant_reaches_nothing_on_otto(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)
    _grant_directly(db_uri, session_id, _BOB, LEVEL_EDIT)

    async with person(app, _BOB) as bob:
        responses = {
            "message": await bob.post(f"/v1/sessions/{session_id}/events", json=_MESSAGE),
            "verdict": await bob.post(
                f"/v1/sessions/{session_id}/elicitations/elicit_missing/resolve",
                json={"action": "accept"},
            ),
            "snapshot": await bob.get(f"/v1/sessions/{session_id}"),
            "items": await bob.get(f"/v1/sessions/{session_id}/items"),
            "rename": await bob.patch(f"/v1/sessions/{session_id}", json={"title": "mine"}),
            "labels": await bob.get(f"/v1/sessions/{session_id}/labels"),
            "stream": await bob.get(f"/v1/sessions/{session_id}/stream"),
            "resources": await bob.get(f"/v1/sessions/{session_id}/resources"),
            "revoke": await bob.delete(f"/v1/sessions/{session_id}/permissions/{_BOB}"),
        }

    for action, response in responses.items():
        assert response.status_code == 404, (action, response.text)


async def test_a_project_member_reaches_nothing_on_otto_even_when_filed_there(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)
    project_id = _project_with_member(db_uri, _BOB)
    # Filing is refused at the routes, so the membership is written past them.
    assert app.state.test_conversations.set_conversation_project(session_id, project_id)
    permission_store = app.state.permission_store
    conversation_store = app.state.test_conversations

    assert not check_session_access(_BOB, session_id, 1, permission_store, conversation_store), (
        "a project member gets no level on Otto"
    )
    async with person(app, _BOB) as bob:
        snapshot = await bob.get(f"/v1/sessions/{session_id}")
        rename = await bob.patch(f"/v1/sessions/{session_id}", json={"title": "mine"})
        labels = await bob.get(f"/v1/sessions/{session_id}/labels")
        stream = await bob.get(f"/v1/sessions/{session_id}/stream")
        resources = await bob.get(f"/v1/sessions/{session_id}/resources")

    for action, response in {
        "snapshot": snapshot,
        "rename": rename,
        "labels": labels,
        "stream": stream,
        "resources": resources,
    }.items():
        assert response.status_code == 404, (action, response.text)


async def test_otto_cannot_be_filed_into_a_project_or_nested_under_another_session(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)
    project_id = _project_with_member(db_uri, _BOB)
    other = app.state.test_conversations.create_conversation(
        title="A normal session", agent_id=ASSISTANT_AGENT_ID
    )

    async with person(app, _ALICE) as alice:
        filed = await alice.patch(f"/v1/sessions/{session_id}", json={"project_id": project_id})
        nested = await alice.patch(f"/v1/sessions/{session_id}", json={"nest_source_id": other.id})
        created = await alice.post(
            "/v1/sessions", json={"agent_id": ASSISTANT_AGENT_ID, "project_id": project_id}
        )

    assert filed.status_code == 400, filed.text
    assert nested.status_code == 400, nested.text
    assert created.status_code == 400, created.text
    assert app.state.test_conversations.get_conversation(session_id).project_id is None


async def test_an_ancestor_path_gives_nothing_on_otto(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)
    conversations = app.state.test_conversations
    child = conversations.create_conversation(
        title="helper:child",
        agent_id=ASSISTANT_AGENT_ID,
        parent_conversation_id=session_id,
        kind="sub_agent",
    )
    permission_store = app.state.permission_store
    # Bob holds a grant on the parent, so only the owner rule stops the child path.
    _grant_directly(db_uri, session_id, _BOB, LEVEL_EDIT)

    assert not check_session_access(_BOB, child.id, 1, permission_store, conversations)
    assert check_session_access(_ALICE, child.id, LEVEL_OWNER, permission_store, conversations)
    async with person(app, _BOB) as bob:
        response = await bob.get(f"/v1/sessions/{child.id}")
    assert response.status_code == 404, response.text


async def test_an_admin_reaches_nothing_on_otto(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)
    SqlAlchemyPermissionStore(db_uri).ensure_user(_CAROL, is_admin=True)

    async with person(app, _CAROL) as carol:
        response = await carol.get(f"/v1/sessions/{session_id}")

    assert response.status_code == 404, response.text


async def test_the_owner_keeps_full_access_to_otto(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)

    async with person(app, _ALICE) as alice:
        snapshot = await alice.get(f"/v1/sessions/{session_id}")
        items = await alice.get(f"/v1/sessions/{session_id}/items")
        labels = await alice.get(f"/v1/sessions/{session_id}/labels")
        message = await alice.post(f"/v1/sessions/{session_id}/events", json=_MESSAGE)

    assert snapshot.status_code == 200, snapshot.text
    assert items.status_code == 200, items.text
    assert labels.status_code == 200, labels.text
    assert message.status_code != 403, message.text
    assert message.status_code != 404, message.text


async def test_ordinary_sessions_are_unaffected_including_project_members(
    db_uri: str, tmp_path: Path
) -> None:
    app: Any = build_app(db_uri, tmp_path)
    conversations = app.state.test_conversations
    plain = conversations.create_conversation(
        title="A normal session", agent_id=ASSISTANT_AGENT_ID
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(_ALICE)
    permissions.grant(_ALICE, plain.id, LEVEL_OWNER)
    project_id = _project_with_member(db_uri, _BOB)
    conversations.set_conversation_project(plain.id, project_id)

    async with person(app, _BOB) as bob:
        response = await bob.get(f"/v1/sessions/{plain.id}")

    assert response.status_code == 200, response.text


async def test_the_owner_rule_adds_no_session_query_to_an_ordinary_session(
    db_uri: str, tmp_path: Path
) -> None:
    app: Any = build_app(db_uri, tmp_path)
    conversations = app.state.test_conversations
    plain = conversations.create_conversation(
        title="A normal session", agent_id=ASSISTANT_AGENT_ID
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(_ALICE)
    permissions.grant(_ALICE, plain.id, LEVEL_OWNER)

    with recorded_statements(db_uri) as statements:
        assert check_session_access(_ALICE, plain.id, LEVEL_OWNER, permissions, conversations)

    session_reads = [sql for sql in statements if "FROM conversations" in sql]
    assert len(session_reads) == 1, session_reads
