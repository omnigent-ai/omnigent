"""``GET /v1/assistant`` and ``POST /v1/assistant/seen``: status, unread, seen and refusals."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server import assistant_provisioning
from omnigent.server.assistant_provisioning import OFFLINE_NO_RUNTIME
from omnigent.server.assistant_sessions import ASSISTANT_AGENT_ID, ASSISTANT_TELL_ORIGIN
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.routes.assistant import _state_for
from omnigent.server.routes.sessions import SessionLiveness
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.assistant_support import build_app, fake_session_create, person

_ALICE = "alice@example.com"
_HOST = "0123456789abcdef0123456789abcdef"
_BOB = "bob@example.com"


def _message(role: str, text: str, response_id: str) -> NewConversationItem:
    content: list[dict[str, Any]] = [{"type": "output_text", "text": text}]
    data = (
        MessageData(role="assistant", agent="assistant", content=content)
        if role == "assistant"
        else MessageData(role="user", content=[{"type": "input_text", "text": text}])
    )
    return NewConversationItem(type="message", response_id=response_id, data=data)


async def _open(app: FastAPI, email: str | None = _ALICE) -> dict[str, Any]:
    async with person(app, email) as client:
        response = await client.get("/v1/assistant")
    assert response.status_code == 200, response.text
    return response.json()


def _conversations(app: FastAPI) -> Any:
    return app.state.test_conversations


async def test_first_open_provisions_otto_and_reports_a_first_run(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)

    status = await _open(app)

    assert status["session_id"] is not None
    # The managed sandbox has not registered its host yet, so Otto is starting.
    assert status["state"] == "starting"
    assert status["offline_reason"] is None
    assert status["first_run"] is True
    assert (status["unread"], status["unread_preview"], status["needs_you_count"]) == (
        False,
        None,
        0,
    )
    assert created == [{"agent_id": ASSISTANT_AGENT_ID, "title": "Otto", "host_type": "managed"}]
    conversation = _conversations(app).get_conversation(status["session_id"])
    assert conversation is not None
    assert conversation.project_id is None
    assert conversation.agent_id == ASSISTANT_AGENT_ID


async def test_a_second_open_returns_the_same_session_without_creating_another(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)

    first = await _open(app)
    second = await _open(app)

    assert second["session_id"] == first["session_id"]
    assert len(created) == 1


async def test_a_status_read_that_does_not_provision_creates_nothing(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)

    async with person(app, _ALICE) as client:
        response = await client.get("/v1/assistant", params={"provision": "false"})

    assert response.status_code == 200, response.text
    status = response.json()
    assert (status["state"], status["session_id"]) == ("not_started", None)
    assert (status["unread"], status["first_run"]) == (False, True)
    assert created == []
    assert AssistantProfileStore(db_uri).get(_ALICE) is None


async def test_after_the_first_open_the_status_read_shows_ottos_session_and_unread(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)
    session_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    conversations.append(session_id, [_message("user", "What needs me?", "resp_1")])
    (reply,) = conversations.append(session_id, [_message("assistant", "Two things.", "resp_1")])

    async with person(app, _ALICE) as client:
        status = (await client.get("/v1/assistant", params={"provision": "false"})).json()

    assert status["session_id"] == session_id
    assert status["state"] != "not_started"
    assert (status["unread_item_id"], status["unread_preview"]) == (reply.id, "Two things.")
    assert status["first_run"] is False
    assert len(created) == 1


async def test_the_label_names_the_canonical_owner_and_survives_a_reopen(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])

    status = await _open(app, _ALICE)
    await _open(app, _ALICE)

    conversation = _conversations(app).get_conversation(status["session_id"])
    assert conversation is not None
    assert conversation.labels[ASSISTANT_LABEL_KEY] == _ALICE


async def test_without_sign_in_the_session_belongs_to_the_local_owner(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path, header_sign_in=False)
    fake_session_create(app, created=[])

    status = await _open(app, None)

    conversation = _conversations(app).get_conversation(status["session_id"])
    assert conversation is not None
    assert conversation.labels[ASSISTANT_LABEL_KEY] == RESERVED_USER_LOCAL
    assert app.state.assistant_sessions.owner_of(status["session_id"]) == RESERVED_USER_LOCAL


async def test_no_runtime_is_offline_and_creates_nothing(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path, managed=False)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)

    status = await _open(app)

    assert created == []
    assert status["session_id"] is None
    assert status["state"] == "offline"
    assert status["offline_reason"] == OFFLINE_NO_RUNTIME
    assert AssistantProfileStore(db_uri).get(_ALICE) is None


async def test_the_persons_default_host_runs_otto_when_there_is_no_sandbox(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = build_app(db_uri, tmp_path, managed=False)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)
    registry = SimpleNamespace(
        online_host_ids=lambda: [_HOST],
        get=lambda host_id: SimpleNamespace(owner=_ALICE, registered_with_managed_token=False),
    )
    app.state.host_registry = registry

    async def authorize(**kwargs: Any) -> None:
        del kwargs

    async def home(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"exists": True, "type": "directory", "canonical_path": "/home/alice"}

    monkeypatch.setattr(assistant_provisioning, "_authorize_host_for_workspace", authorize)
    monkeypatch.setattr(assistant_provisioning, "_ask_host_stat", home)

    status = await _open(app)

    assert created == [
        {
            "agent_id": ASSISTANT_AGENT_ID,
            "title": "Otto",
            "host_type": "external",
            "host_id": _HOST,
            "workspace": "/home/alice",
        }
    ]
    # The host is not connected in this test, so Otto reports its host as offline.
    assert status["session_id"] is not None
    assert status["state"] == "offline"
    assert status["offline_reason"] == (
        "Otto's host is offline. Connect it, or turn on managed sandboxes."
    )


async def test_unread_shows_the_newest_assistant_line_until_the_person_has_seen_it(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    conversations.append(session_id, [_message("user", "What needs me?", "resp_1")])
    (first_reply,) = conversations.append(
        session_id, [_message("assistant", "Nothing yet.", "resp_1")]
    )
    async with person(app, _ALICE) as client:
        await client.post("/v1/assistant/seen", json={"item_id": first_reply.id})

        status_after_seen = (await client.get("/v1/assistant")).json()
        (second_reply,) = conversations.append(
            session_id, [_message("assistant", "Choose a branch base.\nmore", "resp_2")]
        )
        unread = (await client.get("/v1/assistant")).json()
        await client.post("/v1/assistant/seen", json={"item_id": first_reply.id})
        still_unread = (await client.get("/v1/assistant")).json()
        await client.post("/v1/assistant/seen", json={"item_id": second_reply.id})
        read = (await client.get("/v1/assistant")).json()

    assert status_after_seen["unread"] is False
    assert status_after_seen["unread_item_id"] is None
    assert status_after_seen["unread_preview"] is None
    assert unread["unread"] is True
    # The id is the one POST /v1/assistant/seen takes, for the message the preview shows.
    assert unread["unread_item_id"] == second_reply.id
    assert unread["unread_preview"] == "Choose a branch base."
    assert still_unread["unread"] is True, "an older id must not move the seen position back"
    assert still_unread["unread_item_id"] == second_reply.id
    assert read["unread"] is False
    assert read["unread_item_id"] is None and read["unread_preview"] is None
    assert read["first_run"] is False


async def test_seen_is_404_for_an_item_outside_ottos_session_or_not_an_id(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    other = conversations.create_conversation(title="Not Otto")
    (stranger,) = conversations.append(other.id, [_message("user", "hi", "resp_x")])
    async with person(app, _ALICE) as client:
        outside = await client.post("/v1/assistant/seen", json={"item_id": stranger.id})
        malformed = await client.post("/v1/assistant/seen", json={"item_id": "not-an-id"})
        (inside,) = conversations.append(session_id, [_message("user", "hi", "resp_y")])
        accepted = await client.post("/v1/assistant/seen", json={"item_id": inside.id})

    assert outside.status_code == 404
    assert malformed.status_code == 404
    assert accepted.status_code == 204


async def test_seen_without_an_otto_session_is_404(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])

    async with person(app, _ALICE) as client:
        response = await client.post("/v1/assistant/seen", json={"item_id": "0" * 32})

    assert response.status_code == 404


async def test_agents_cannot_open_otto_or_mark_it_seen(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    created: list[dict[str, Any]] = []
    fake_session_create(app, created=created)
    agent_headers = {ORCHESTRATION_SOURCE_HEADER: "conv_agent_session"}

    async with person(app, _ALICE) as client:
        opened = await client.get("/v1/assistant", headers=agent_headers)
        seen = await client.post(
            "/v1/assistant/seen", json={"item_id": "0" * 32}, headers=agent_headers
        )

    assert opened.status_code == 403
    assert seen.status_code == 403
    assert created == []
    assert AssistantProfileStore(db_uri).get(_ALICE) is None


async def test_otto_is_hidden_from_the_session_list_and_the_agent_picker(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    otto_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    # The session list shows only sessions bound to an agent.
    plain = conversations.create_conversation(
        title="A normal session", agent_id=ASSISTANT_AGENT_ID
    )
    SqlAlchemyPermissionStore(db_uri).ensure_user(_ALICE)
    SqlAlchemyPermissionStore(db_uri).grant(_ALICE, plain.id, LEVEL_OWNER)

    async with person(app, _ALICE) as client:
        listed = (await client.get("/v1/sessions")).json()["data"]
        agents = (await client.get("/v1/agents", params={"limit": 1000})).json()["data"]

    listed_ids = {session["id"] for session in listed}
    assert plain.id in listed_ids
    assert otto_id not in listed_ids
    assert ASSISTANT_AGENT_ID not in {agent["id"] for agent in agents}


async def test_each_person_has_their_own_otto_and_cannot_mark_anothers_items(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    alice = (await _open(app, _ALICE))["session_id"]
    bob = (await _open(app, _BOB))["session_id"]
    (alice_item,) = _conversations(app).append(alice, [_message("user", "alice", "resp_a")])

    async with person(app, _BOB) as client:
        response = await client.post("/v1/assistant/seen", json={"item_id": alice_item.id})

    assert alice != bob
    assert response.status_code == 404


def test_the_state_follows_the_host_runner_and_turn() -> None:
    def conversation(host_id: str | None, live_status: str | None) -> Any:
        return SimpleNamespace(host_id=host_id, live_status=live_status)

    def liveness(runner_online: bool, host_online: bool | None) -> SessionLiveness:
        return SessionLiveness(runner_online=runner_online, host_online=host_online)

    assert _state_for(conversation(None, None), liveness(False, None)) == ("starting", None)
    assert _state_for(conversation("h", "idle"), liveness(True, False))[0] == "offline"
    assert _state_for(conversation("h", "idle"), liveness(False, True)) == ("starting", None)
    assert _state_for(conversation("h", "idle"), liveness(True, True)) == ("ready", None)
    assert _state_for(conversation("h", "running"), liveness(True, True)) == ("working", None)
    assert _state_for(conversation("h", "waiting"), liveness(True, True)) == ("working", None)
    assert _state_for(conversation("h", "running"), liveness(True, None))[0] == "working"


def _entry(
    role: str, text: str, *, meta: bool = False, origin: str | None = None
) -> NewConversationItem:
    """A chat message: a person's or a doorbell's turn, or Otto's reply, optionally a tell."""
    if role == "assistant":
        content: list[dict[str, Any]] = [{"type": "output_text", "text": text}]
        data = MessageData(role="assistant", agent="assistant", content=content, origin=origin)
    else:
        data = MessageData(
            role="user",
            content=[{"type": "input_text", "text": text}],
            is_meta=meta,
            origin=origin,
        )
    return NewConversationItem(type="message", response_id="resp_turn", data=data)


async def test_a_background_turn_without_a_tell_leaves_the_unread_pointer_alone(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    conversations.append(session_id, [_entry("user", "What needs me?")])
    (reply,) = conversations.append(session_id, [_entry("assistant", "Choose a branch base.")])
    async with person(app, _ALICE) as client:
        before = (await client.get("/v1/assistant")).json()
        conversations.append(
            session_id,
            [
                _entry("user", "Doorbell", meta=True),
                _entry("assistant", "Nothing else to pass on."),
            ],
        )
        after = (await client.get("/v1/assistant")).json()

    assert before["unread_item_id"] == reply.id
    assert after["unread"] is True
    assert after["unread_item_id"] == before["unread_item_id"]
    assert after["unread_preview"] == "Choose a branch base."


async def test_a_background_tell_points_at_the_tell_not_at_the_text_after_it(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    conversations.append(session_id, [_entry("user", "Doorbell", meta=True)])
    (tell,) = conversations.append(
        session_id,
        [_entry("assistant", "Here is the update.", origin=ASSISTANT_TELL_ORIGIN)],
    )
    conversations.append(session_id, [_entry("assistant", "Nothing else to pass on.")])

    status = await _open_status(app)

    assert status["unread_item_id"] == tell.id
    assert status["unread_preview"] == "Here is the update."


async def test_a_person_turn_reply_still_counts_as_unread(db_uri: str, tmp_path: Path) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    conversations.append(session_id, [_entry("user", "What needs me?")])
    (reply,) = conversations.append(session_id, [_entry("assistant", "Choose a branch base.")])

    status = await _open_status(app)

    assert status["unread_item_id"] == reply.id
    assert status["unread_preview"] == "Choose a branch base."


async def test_a_doorbell_turn_after_an_unseen_person_reply_points_at_that_reply(
    db_uri: str, tmp_path: Path
) -> None:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    session_id = (await _open(app))["session_id"]
    conversations = _conversations(app)
    conversations.append(session_id, [_entry("user", "What needs me?")])
    (reply,) = conversations.append(session_id, [_entry("assistant", "Choose a branch base.")])
    conversations.append(
        session_id,
        [_entry("user", "Doorbell", meta=True), _entry("assistant", "Working on it.")],
    )

    status = await _open_status(app)

    assert status["unread_item_id"] == reply.id
    assert status["unread_preview"] == "Choose a branch base."


async def _open_status(app: FastAPI) -> dict[str, Any]:
    async with person(app, _ALICE) as client:
        response = await client.get("/v1/assistant")
    assert response.status_code == 200, response.text
    return response.json()
