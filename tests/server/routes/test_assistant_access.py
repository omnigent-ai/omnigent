"""Otto's session belongs to its owner: no one else shares, reads, writes or answers for it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI

from omnigent.server.assistant_sessions import ASSISTANT_AGENT_ID
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.assistant_support import build_app, fake_session_create, person

_ALICE = "alice@example.com"
_BOB = "bob@example.com"
_MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "approve it"}]},
}


async def _open_otto(app: FastAPI) -> str:
    async with person(app, _ALICE) as client:
        response = await client.get("/v1/assistant")
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]
    assert session_id is not None
    return session_id


def _grant_directly(app: FastAPI, db_uri: str, session_id: str, user: str, level: int) -> None:
    """A grant that bypasses the share routes, as a database write would."""
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(user)
    permissions.grant(user, session_id, level)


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


async def test_a_grant_made_directly_cannot_message_read_answer_or_revoke_otto(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)
    _grant_directly(app, db_uri, session_id, _BOB, LEVEL_EDIT)

    async with person(app, _BOB) as bob:
        message = await bob.post(f"/v1/sessions/{session_id}/events", json=_MESSAGE)
        verdict = await bob.post(
            f"/v1/sessions/{session_id}/elicitations/elicit_missing/resolve",
            json={"action": "accept"},
        )
        snapshot = await bob.get(f"/v1/sessions/{session_id}")
        items = await bob.get(f"/v1/sessions/{session_id}/items")
        revoke = await bob.delete(f"/v1/sessions/{session_id}/permissions/{_BOB}")

    assert message.status_code == 403, message.text
    assert verdict.status_code == 403, verdict.text
    assert snapshot.status_code == 403, snapshot.text
    assert items.status_code == 403, items.text
    assert revoke.status_code == 403, revoke.text


async def test_the_owner_keeps_full_access_to_otto(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = await _open_otto(app)

    async with person(app, _ALICE) as alice:
        snapshot = await alice.get(f"/v1/sessions/{session_id}")
        items = await alice.get(f"/v1/sessions/{session_id}/items")
        message = await alice.post(f"/v1/sessions/{session_id}/events", json=_MESSAGE)

    assert snapshot.status_code == 200, snapshot.text
    assert items.status_code == 200, items.text
    assert message.status_code != 403, message.text


async def test_sessions_that_are_not_otto_are_unaffected(db_uri: str, tmp_path: Path) -> None:
    app: Any = build_app(db_uri, tmp_path)
    conversations = app.state.test_conversations
    plain = conversations.create_conversation(
        title="A normal session", agent_id=ASSISTANT_AGENT_ID
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(_ALICE)
    permissions.grant(_ALICE, plain.id, LEVEL_EDIT)

    async with person(app, _ALICE) as alice:
        response = await alice.get(f"/v1/sessions/{plain.id}")

    assert response.status_code == 200, response.text
