"""The server attaches a running native session's changed instructions to its next message.

With no provider registered, nothing is read or attached. With one, a change rides the
next forwarded message once, recorded only after the runner accepts it.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import HTTPException

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.runtime.instructions_notice import (
    CAP_INSTRUCTIONS_REFRESH,
    INSTRUCTIONS_FIELD,
    UPDATED_NOTICE,
)
from omnigent.server import session_instructions
from omnigent.server.routes._sessions.helpers import _reject_server_reserved_label_seed
from omnigent.server.routes._sessions.orchestration import (
    _forward_native_terminal_message,
    _labels_for_viewer,
    _persist_external_conversation_item,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_RUNNER_ID = "runner-1"


class _Provider:
    """A provider whose text the test changes, counting its calls."""

    def __init__(self, text: str | None) -> None:
        self.text = text
        self.calls = 0

    def current_instructions(self, conversation: Conversation) -> str | None:
        del conversation
        self.calls += 1
        return self.text


class _Router:
    def __init__(self, supported: bool) -> None:
        self.supported = supported

    def runner_has_capability(self, runner_id: str, capability: str) -> bool:
        return (
            self.supported and runner_id == _RUNNER_ID and capability == CAP_INSTRUCTIONS_REFRESH
        )


@pytest.fixture
def provider() -> Iterator[_Provider]:
    registered = _Provider("Follow the new rules.")
    unregister = session_instructions.register_session_instructions_provider(registered)
    try:
        yield registered
    finally:
        unregister()


def _message() -> SessionEventInput:
    return SessionEventInput(
        type="message", data={"role": "user", "content": [{"type": "input_text", "text": "Hi."}]}
    )


def _native_session(store: SqlAlchemyConversationStore) -> Conversation:
    created = store.create_conversation(
        agent_id="d5de5cef9504e12d06e729f3071d4f48", labels={"omnigent.wrapper": "codex-native-ui"}
    )
    return _fresh(store, created.id)


def _fresh(store: SqlAlchemyConversationStore, session_id: str) -> Conversation:
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    return dataclasses.replace(conversation, runner_id=_RUNNER_ID)


async def _forward(
    conversation: Conversation,
    store: Any,
    *,
    supported: bool = True,
    status: int = 202,
) -> dict[str, Any]:
    """Forward one message and return the body the runner received."""
    sent: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(status, json={"status": "accepted"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner.test"
    ) as client:
        await _forward_native_terminal_message(
            client,
            conversation.id,
            conversation,
            _message(),
            conversation_store=store,
            runner_router=_Router(supported),
        )
    return sent[-1]


async def test_with_no_provider_nothing_is_read_and_the_message_is_unchanged() -> None:
    assert not session_instructions.has_session_instructions_providers()
    conversation = Conversation(
        id="e1f7c651c9f97fac088ea70ef633409d",
        created_at=0,
        updated_at=0,
        root_conversation_id="e1f7c651c9f97fac088ea70ef633409d",
        agent_id="d5de5cef9504e12d06e729f3071d4f48",
        labels={"omnigent.wrapper": "codex-native-ui"},
        runner_id=_RUNNER_ID,
    )
    untouchable = MagicMock(side_effect=AssertionError("store used"))
    untouchable.set_labels.side_effect = AssertionError("store written")
    router = MagicMock()

    sent: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(202, json={"status": "accepted"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner.test"
    ) as client:
        await _forward_native_terminal_message(
            client,
            conversation.id,
            conversation,
            _message(),
            conversation_store=untouchable,
            runner_router=router,
        )
    assert INSTRUCTIONS_FIELD not in sent[-1]
    assert sent[-1]["content"] == [{"type": "input_text", "text": "Hi."}]
    assert untouchable.mock_calls == [] and router.mock_calls == []


async def test_a_change_rides_the_next_message_once(provider: _Provider, db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = _native_session(store)

    first = (await _forward(conversation, store))[INSTRUCTIONS_FIELD]
    nonce = first["nonce"]
    assert len(nonce) == 32 and first["update"] == UPDATED_NOTICE + "Follow the new rules."

    # Unchanged: the nonce rides along (so the runner keeps defusing typed tags), the text doesn't.
    again = (await _forward(_fresh(store, conversation.id), store))[INSTRUCTIONS_FIELD]
    assert again == {"nonce": nonce, "update": None}

    provider.text = "Follow the newer rules."
    changed = (await _forward(_fresh(store, conversation.id), store))[INSTRUCTIONS_FIELD]
    assert changed == {"nonce": nonce, "update": UPDATED_NOTICE + "Follow the newer rules."}


async def test_a_rejected_forward_records_nothing_so_the_next_one_retries(
    provider: _Provider, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = _native_session(store)

    with pytest.raises(HTTPException):
        await _forward(conversation, store, status=500)
    retried = (await _forward(_fresh(store, conversation.id), store))[INSTRUCTIONS_FIELD]
    assert retried["update"] == UPDATED_NOTICE + "Follow the new rules."


async def test_a_runner_that_cant_deliver_gets_nothing_and_no_provider_runs(
    provider: _Provider, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    sent = await _forward(_native_session(store), store, supported=False)
    assert INSTRUCTIONS_FIELD not in sent and provider.calls == 0


async def test_text_recorded_at_launch_isnt_sent_again(provider: _Provider, db_uri: str) -> None:
    """A launch or resume that already included the text records it, so the first turn
    after it carries only the nonce."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = _native_session(store)
    nonce = session_instructions.session_instructions_nonce(store, conversation)
    session_instructions.record_session_instructions_delivered(
        store, conversation.id, "Follow the new rules."
    )

    sent = await _forward(_fresh(store, conversation.id), store)
    assert sent[INSTRUCTIONS_FIELD] == {"nonce": nonce, "update": None}


def _echo(text: str, index: int) -> SessionEventInput:
    return SessionEventInput(
        type="external_conversation_item",
        data={
            "source_id": f"echo-{index}",
            "response_id": "turn",
            "item_type": "message",
            "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
        },
    )


def _block(nonce: str) -> str:
    return (
        f'<omnigent-project-instructions nonce="{nonce}">\nNew rules.\n'
        "</omnigent-project-instructions>\n\nHi."
    )


async def _stored_text(
    store: SqlAlchemyConversationStore, conversation: Conversation, text: str, index: int
) -> str:
    item_id = await _persist_external_conversation_item(
        conversation.id, conversation, _echo(text, index), store
    )
    [item] = [item for item in store.list_items(conversation.id).data if item.id == item_id]
    return item.data.content[0]["text"]


async def test_the_transcript_echo_drops_only_this_sessions_block(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = _native_session(store)
    nonce = session_instructions.session_instructions_nonce(store, conversation)
    conversation = _fresh(store, conversation.id)

    assert await _stored_text(store, conversation, _block(nonce), 0) == "Hi."
    # Another nonce, or a block without one, is the person's text.
    other = _block("f" * 32)
    assert await _stored_text(store, conversation, other, 1) == other
    typed = "<omnigent-project-instructions>x</omnigent-project-instructions> Yo."
    assert await _stored_text(store, conversation, typed, 2) == typed


async def test_without_a_nonce_the_echo_is_never_changed(db_uri: str) -> None:
    """A session that never opened the channel stores its messages exactly as sent."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = _native_session(store)
    pasted = _block("b" * 32)
    assert await _stored_text(store, conversation, pasted, 0) == pasted


def test_the_nonce_is_never_shown_or_copied_to_a_fork(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conversation = _native_session(store)
    session_instructions.session_instructions_nonce(store, conversation)
    session_instructions.record_session_instructions_delivered(store, conversation.id, "Rules.")
    stored = _fresh(store, conversation.id).labels
    assert (
        session_instructions.NONCE_LABEL in stored
        and session_instructions.DELIVERED_LABEL in stored
    )

    shown = _labels_for_viewer(stored, None)
    assert not any(key.startswith(session_instructions.LABEL_PREFIX) for key in shown)
    assert shown["omnigent.wrapper"] == "codex-native-ui"
    fork = store.fork_conversation(conversation.id)
    assert not any(key.startswith(session_instructions.LABEL_PREFIX) for key in fork.labels)


async def test_an_opened_channel_keeps_defusing_after_the_text_goes_away(
    provider: _Provider, db_uri: str
) -> None:
    """Once a session has a nonce, its messages carry it even with no text to deliver."""
    store = SqlAlchemyConversationStore(db_uri)
    conversation = _native_session(store)
    nonce = (await _forward(conversation, store))[INSTRUCTIONS_FIELD]["nonce"]
    provider.text = None
    sent = await _forward(_fresh(store, conversation.id), store)
    assert sent[INSTRUCTIONS_FIELD] == {"nonce": nonce, "update": None}


def test_clients_cannot_set_the_instructions_labels() -> None:
    with pytest.raises(OmnigentError, match="server-owned"):
        _reject_server_reserved_label_seed({session_instructions.NONCE_LABEL: "0" * 32})
