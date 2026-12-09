"""Otto's ``tell_person`` and ``assistant_propose``: its chat messages and its cards."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
from omnigent.server.assistant_messages import TELL_REFS_MAX, TELL_TEXT_MAX_CHARS
from omnigent.server.assistant_sessions import ASSISTANT_TELL_ORIGIN
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.assistant_support import bind_runner, build_app, fake_session_create

ALICE = "alice@example.com"
BOB = "bob@example.com"
RUNNER_TOKEN = "otto-test-runner-token"
# The credential a capable runner holds for each session it was bound to. A source it
# never held a credential for sends none, as such a runner would.
_ISSUED_CREDENTIALS: dict[str, str] = {}
TELL = "/v1/assistant/agent/tell"
PROPOSE = "/v1/assistant/agent/propose"


class _Mailbox:
    """The mailbox seam 1.4 installs: ``mark_told`` is async and counts the rows it marked."""

    def __init__(self, marked: int) -> None:
        self.marked = marked
        self.calls: list[tuple[str, list[int]]] = []

    async def mark_told(self, owner: str, seqs: list[int]) -> int:
        self.calls.append((owner, list(seqs)))
        return self.marked


def _as(user: str, source: str | None = None) -> dict[str, str]:
    headers = {"X-Forwarded-Email": user}
    if source is not None:
        headers[ORCHESTRATION_SOURCE_HEADER] = source
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = RUNNER_TOKEN
        if source in _ISSUED_CREDENTIALS:
            headers[SESSION_CREDENTIAL_HEADER] = _ISSUED_CREDENTIALS[source]
    return headers


def _bind_runner(app: Any, session_id: str) -> None:
    _ISSUED_CREDENTIALS[session_id] = bind_runner(
        app.state.test_conversations, session_id, RUNNER_TOKEN
    )


@pytest_asyncio.fixture
async def otto_chat(db_uri: str, tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    app = build_app(db_uri, tmp_path)
    fake_session_create(app, created=[])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        opened = await client.get("/v1/assistant", headers=_as(ALICE))
        otto = opened.json()["session_id"]
        _bind_runner(app, otto)
        other = app.state.test_conversations.create_conversation(title="Alice's chat").id
        permissions = SqlAlchemyPermissionStore(db_uri)
        permissions.ensure_user(ALICE)
        permissions.grant(ALICE, other, LEVEL_OWNER)
        _bind_runner(app, other)
        yield SimpleNamespace(app=app, client=client, otto=otto, other=other)


def _messages(chat: SimpleNamespace, session_id: str) -> list[dict[str, Any]]:
    page = chat.app.state.test_conversations.list_items(session_id, limit=100, type="message")
    return [item.to_api_dict() for item in page.data]


# tell_person


async def test_tell_person_writes_otto_message_with_a_receipt_per_reference(
    otto_chat: SimpleNamespace,
) -> None:
    told = await otto_chat.client.post(
        TELL,
        json={
            "text": "The nightly sync is back.",
            "refs": [{"direction": "from", "label": "acme Lead", "at": 1_800_000_000}],
        },
        headers=_as(ALICE, otto_chat.otto),
    )

    assert told.status_code == 200, told.text
    assert told.json()["marked"] == 0
    (message,) = _messages(otto_chat, otto_chat.otto)
    assert message["id"] == told.json()["item_id"]
    assert message["role"] == "assistant"
    assert message["origin"] == ASSISTANT_TELL_ORIGIN
    assert message["content"][0] == {"type": "output_text", "text": "The nightly sync is back."}
    assert message["content"][1] == {
        "type": "receipt",
        "direction": "from",
        "label": "acme Lead",
        "at": 1_800_000_000,
    }


async def test_tell_person_writes_its_suggestions_with_ids_from_their_triggers(
    otto_chat: SimpleNamespace,
) -> None:
    told = await otto_chat.client.post(
        TELL,
        json={
            "text": "Two things.",
            "suggestions": [
                {
                    "text": "Answer the branch question on T-12.",
                    "why": "It has waited 26 hours.",
                    "sources": [{"label": "T-12", "href": "/projects/p1?ticket=T-12"}],
                    "trigger": {"kind": "ask_waiting", "subject": "T-12"},
                },
                {"text": "Archive 4 idle sessions.", "trigger": {"kind": "sessions_idle"}},
            ],
        },
        headers=_as(ALICE, otto_chat.otto),
    )

    assert told.status_code == 200, told.text
    (message,) = _messages(otto_chat, otto_chat.otto)
    first, second = message["content"][1:]
    assert first == {
        "type": "suggestion",
        "id": "ask_waiting:T-12",
        "text": "Answer the branch question on T-12.",
        "why": "It has waited 26 hours.",
        "sources": [{"label": "T-12", "href": "/projects/p1?ticket=T-12"}],
        "trigger": {"kind": "ask_waiting", "subject": "T-12"},
    }
    assert second["id"].startswith("sessions_idle:~")
    assert (second["why"], second["sources"]) == (None, [])


async def test_a_brief_suggestion_drops_a_subject_it_was_sent_with(
    otto_chat: SimpleNamespace,
) -> None:
    told = await otto_chat.client.post(
        TELL,
        json={
            "text": "2 things need you.",
            "suggestions": [
                {
                    "text": "Answer the two open decisions.",
                    "trigger": {"kind": "brief", "subject": "morning brief, 2 decisions"},
                }
            ],
        },
        headers=_as(ALICE, otto_chat.otto),
    )

    assert told.status_code == 200, told.text
    (message,) = _messages(otto_chat, otto_chat.otto)
    (suggestion,) = message["content"][1:]
    assert suggestion["trigger"] == {"kind": "brief", "subject": None}
    assert suggestion["id"].startswith("brief:~")


async def test_a_told_message_is_what_the_unread_dot_points_at(
    otto_chat: SimpleNamespace,
) -> None:
    told = await otto_chat.client.post(
        TELL, json={"text": "The nightly sync is back."}, headers=_as(ALICE, otto_chat.otto)
    )
    assert told.status_code == 200, told.text

    state = (await otto_chat.client.get("/v1/assistant", headers=_as(ALICE))).json()
    assert state["unread"] is True
    assert state["unread_item_id"] == told.json()["item_id"]
    assert state["unread_preview"] == "The nightly sync is back."


async def test_tell_person_marks_the_mail_it_answers_as_told_through_the_mailbox(
    otto_chat: SimpleNamespace,
) -> None:
    mailbox = _Mailbox(marked=2)
    otto_chat.app.state.assistant_mailbox = mailbox

    told = await otto_chat.client.post(
        TELL,
        json={
            "text": "Two replies are in.",
            "refs": [
                {"direction": "from", "label": "acme Lead", "mail_seq": 7},
                {"direction": "from", "label": "beta Lead", "mail_seq": 3},
                {"direction": "to", "label": "beta Lead"},
            ],
        },
        headers=_as(ALICE, otto_chat.otto),
    )

    assert told.status_code == 200, told.text
    assert told.json()["marked"] == 2
    assert mailbox.calls == [(ALICE, [3, 7])]


async def test_tell_person_with_mail_refs_and_no_mailbox_writes_the_message_and_marks_nothing(
    otto_chat: SimpleNamespace,
) -> None:
    told = await otto_chat.client.post(
        TELL,
        json={"text": "Noted.", "refs": [{"direction": "from", "label": "x", "mail_seq": 5}]},
        headers=_as(ALICE, otto_chat.otto),
    )

    assert told.status_code == 200, told.text
    assert told.json()["marked"] == 0
    assert len(_messages(otto_chat, otto_chat.otto)) == 1


async def test_tell_person_is_refused_from_any_session_that_is_not_otto(
    otto_chat: SimpleNamespace,
) -> None:
    from_other = await otto_chat.client.post(
        TELL, json={"text": "Not from Otto."}, headers=_as(ALICE, otto_chat.other)
    )
    unsourced = await otto_chat.client.post(TELL, json={"text": "No source."}, headers=_as(ALICE))

    assert from_other.status_code == 403
    assert unsourced.status_code == 403
    assert _messages(otto_chat, otto_chat.other) == []


@pytest.mark.parametrize(
    "body",
    [
        {"text": "   "},
        {"text": "x" * (TELL_TEXT_MAX_CHARS + 1)},
        {"text": "ok", "refs": [{"direction": "sideways", "label": "x"}]},
        {"text": "ok", "refs": [{"direction": "to", "label": ""}]},
        {"text": "ok", "refs": [{"direction": "to", "label": "x", "mail_seq": -1}]},
        {"text": "ok", "refs": [{"direction": "to", "label": "x", "mail_seq": True}]},
        {"text": "ok", "refs": [{"direction": "to", "label": "x", "extra": 1}]},
        {"text": "ok", "refs": [{"direction": "to", "label": "x"}] * (TELL_REFS_MAX + 1)},
        {"text": "ok", "unknown": True},
        {"text": "ok", "suggestions": [{"text": "x", "trigger": {"kind": "anything"}}]},
        {
            "text": "ok",
            "suggestions": [{"text": "x", "trigger": {"kind": "ask_waiting", "subject": "~1"}}],
        },
        {"text": "ok", "suggestions": [{"text": "", "trigger": {"kind": "brief"}}]},
        {"text": "ok", "suggestions": [{"text": "x"}]},
        {
            "text": "ok",
            "suggestions": [
                {
                    "text": "x",
                    "trigger": {"kind": "brief"},
                    "sources": [{"label": "out", "href": "https://example.com"}],
                }
            ],
        },
        {"text": "ok", "suggestions": [{"text": "x", "trigger": {"kind": "brief"}}] * 4},
        {},
    ],
)
async def test_a_bad_tell_is_a_400_and_writes_nothing(
    otto_chat: SimpleNamespace, body: dict[str, Any]
) -> None:
    refused = await otto_chat.client.post(TELL, json=body, headers=_as(ALICE, otto_chat.otto))

    assert refused.status_code == 400, refused.text
    assert _messages(otto_chat, otto_chat.otto) == []


# assistant_propose


async def test_a_proposed_card_keeps_in_app_links_and_drops_the_rest(
    otto_chat: SimpleNamespace,
) -> None:
    proposed = await otto_chat.client.post(
        PROPOSE,
        json={
            "kind": "ask_first",
            "title": "Create a ticket on the Board",
            "fields": [{"label": "Title", "value": "Fix the sync"}],
            "requested_by": "acme Lead",
            "actions": [
                {"label": "Open the board", "href": "/projects/abc?ticket=t1"},
                {"label": "Phish", "href": "https://example.com/login"},
                {"label": "Protocol-relative", "href": "//example.com/x"},
                {"label": "Script", "href": "javascript:alert(1)"},
            ],
        },
        headers=_as(ALICE, otto_chat.otto),
    )

    assert proposed.status_code == 200, proposed.text
    card = proposed.json()
    assert card["object"] == "assistant.card"
    assert card["kind"] == "ask_first"
    assert card["actions"] == [{"label": "Open the board", "href": "/projects/abc?ticket=t1"}]
    assert card["dropped_actions"] == 3
    assert card["fields"] == [{"label": "Title", "value": "Fix the sync"}]
    # A card changes nothing: Otto's chat is untouched.
    assert _messages(otto_chat, otto_chat.otto) == []


async def test_a_card_needs_a_known_kind_and_a_title(otto_chat: SimpleNamespace) -> None:
    for body in (
        {"kind": "just_do_it", "title": "Go"},
        {"kind": "you_do_it", "title": ""},
        {"kind": "you_do_it", "title": "Go", "fields": [{"label": "a"}]},
        {"kind": "you_do_it", "title": "Go", "actions": [{"label": "a", "href": 3}]},
    ):
        refused = await otto_chat.client.post(
            PROPOSE, json=body, headers=_as(ALICE, otto_chat.otto)
        )
        assert refused.status_code == 400, body


async def test_a_card_action_is_only_one_of_the_person_only_actions(
    otto_chat: SimpleNamespace,
) -> None:
    sign_off = {"action": "sign_off", "project": "p1", "ticket": "t1", "label": "risk-ok"}
    for body in (
        {"kind": "ask_first", "title": "Go", "do": sign_off},
        {"kind": "you_do_it", "title": "Go", "do": {**sign_off, "action": "merge"}},
        {"kind": "you_do_it", "title": "Go", "do": {**sign_off, "label": "approved"}},
        {"kind": "you_do_it", "title": "Go", "do": {**sign_off, "text": "extra"}},
        {"kind": "you_do_it", "title": "Go", "do": {"action": "post_comment", "project": "p1"}},
        {"kind": "you_do_it", "title": "Go", "do": {"action": "factory_on"}},
    ):
        refused = await otto_chat.client.post(
            PROPOSE, json=body, headers=_as(ALICE, otto_chat.otto)
        )
        assert refused.status_code == 400, body


async def test_a_card_action_needs_a_server_with_projects(otto_chat: SimpleNamespace) -> None:
    refused = await otto_chat.client.post(
        PROPOSE,
        json={"kind": "you_do_it", "title": "Go", "do": {"action": "factory_on", "project": "p"}},
        headers=_as(ALICE, otto_chat.otto),
    )

    assert refused.status_code == 409, refused.text


async def test_a_card_is_refused_from_a_session_that_is_not_otto(
    otto_chat: SimpleNamespace,
) -> None:
    refused = await otto_chat.client.post(
        PROPOSE,
        json={"kind": "you_do_it", "title": "Go"},
        headers=_as(ALICE, otto_chat.other),
    )

    assert refused.status_code == 403
