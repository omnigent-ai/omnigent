"""A later echo proves an earlier web input lost only if that input was handed over first."""

import logging

import pytest

from omnigent.entities.conversation import Conversation
from omnigent.runtime import pending_inputs
from omnigent.server.routes._sessions.orchestration import (
    _persist_external_conversation_item,
    _record_native_input_lifecycle,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _text(text: str) -> list[dict[str, str]]:
    return [{"type": "input_text", "text": text}]


def _handed_over(conv_id: str, pending_id: str, stage: str = "response.in_progress") -> None:
    identity = {
        key: value
        for key, value in pending_inputs.delivery_attributes_for(conv_id, pending_id).items()
        if key in {"pending_id", "delivery_attempt_id", "input_stable_id"}
    }
    _record_native_input_lifecycle(
        conv_id, {"type": stage, **identity, "response": {"id": f"resp_{pending_id}"}}
    )


async def _echo(
    store: SqlAlchemyConversationStore, conv: Conversation, text: str, source: str
) -> str:
    return await _persist_external_conversation_item(
        conv.id,
        conv,
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {"role": "user", "content": _text(text)},
                "response_id": f"resp_{source}",
                "source_id": f"native:{source}:0",
            },
        ),
        store,
    )


def _settled(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [
        (record.attributes["pending_id"], record.attributes["outcome"])
        for record in caplog.records
        if getattr(record, "event_name", None) == "native_input_settled"
    ]


def _errors(store: SqlAlchemyConversationStore, conv_id: str) -> list[str]:
    return [item.data.code for item in store.list_items(conv_id).data if item.type == "error"]


def _user_texts(store: SqlAlchemyConversationStore, conv_id: str) -> list[str]:
    return [
        item.data.content[0]["text"]
        for item in store.list_items(conv_id).data
        if item.type == "message" and item.data.role == "user"
    ]


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["codex-native", "claude-native-ui"])
async def test_input_handed_over_after_the_matched_one_waits_for_its_own_late_echo(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture, wrapper: str
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": wrapper})
    first = pending_inputs.record(conv.id, _text("first"), stable_id="a" * 32)
    second = pending_inputs.record(conv.id, _text("second"), stable_id="b" * 32)
    third = pending_inputs.record(conv.id, _text("third"), stable_id="c" * 32)
    # Two concurrent sends: the runner hands the second to the agent first.
    _handed_over(conv.id, second)
    _handed_over(conv.id, first)
    caplog.set_level(logging.INFO)

    await _echo(store, conv, "second", "second-record")

    assert _errors(store, conv.id) == []
    assert [p["pending_id"] for p in pending_inputs.snapshot_for(conv.id)] == [first, third]
    [deferred] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "native_input_settle_deferred"
    ]
    assert deferred.attributes["pending_id"] == first
    assert deferred.attributes["matched_pending_id"] == second

    # The first input's own echo arrives late and settles it, not the third input.
    await _echo(store, conv, "first", "first-record")
    await _echo(store, conv, "first", "first-record")  # forwarder retry

    assert _settled(caplog) == [
        (second, "native_transcript_matched"),
        (first, "native_transcript_matched"),
    ]
    assert _errors(store, conv.id) == []
    assert _user_texts(store, conv.id) == ["second", "first"]
    assert [p["pending_id"] for p in pending_inputs.snapshot_for(conv.id)] == [third]
    pending_inputs.resolve(conv.id, third)


@pytest.mark.asyncio
async def test_input_handed_over_first_is_still_reported_undelivered(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(conv.id, _text("first"), stable_id="a" * 32)
    second = pending_inputs.record(conv.id, _text("second"), stable_id="b" * 32)
    _handed_over(conv.id, first)
    _handed_over(conv.id, first, "response.completed")
    _handed_over(conv.id, second)
    caplog.set_level(logging.INFO)

    await _echo(store, conv, "second", "second-record")

    assert _settled(caplog) == [
        (first, "skipped_without_native_record"),
        (second, "native_transcript_matched"),
    ]
    assert _errors(store, conv.id) == ["native_prompt_not_recorded"]
    assert pending_inputs.snapshot_for(conv.id) == []


@pytest.mark.asyncio
async def test_deferred_input_without_an_echo_is_reported_at_the_next_match(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(conv.id, _text("first"), stable_id="a" * 32)
    second = pending_inputs.record(conv.id, _text("second"), stable_id="b" * 32)
    _handed_over(conv.id, second)
    _handed_over(conv.id, first)
    caplog.set_level(logging.INFO)
    await _echo(store, conv, "second", "second-record")
    assert _errors(store, conv.id) == []

    # The first input's echo never comes; a later input handed over after it is matched.
    third = pending_inputs.record(conv.id, _text("third"), stable_id="c" * 32)
    _handed_over(conv.id, third)
    await _echo(store, conv, "third", "third-record")

    assert _settled(caplog) == [
        (second, "native_transcript_matched"),
        (first, "skipped_without_native_record"),
        (third, "native_transcript_matched"),
    ]
    assert _errors(store, conv.id) == ["native_prompt_not_recorded"]
    assert pending_inputs.snapshot_for(conv.id) == []


@pytest.mark.asyncio
async def test_input_not_handed_over_yet_is_deferred_only_once(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(conv.id, _text("first"), stable_id="a" * 32)
    pending_inputs.mark_delivery_stage(conv.id, first, "forward_accepted")
    second = pending_inputs.record(conv.id, _text("second"), stable_id="b" * 32)
    _handed_over(conv.id, second)
    caplog.set_level(logging.INFO)

    await _echo(store, conv, "second", "second-record")
    assert _errors(store, conv.id) == []
    assert [p["pending_id"] for p in pending_inputs.snapshot_for(conv.id)] == [first]

    third = pending_inputs.record(conv.id, _text("third"), stable_id="c" * 32)
    _handed_over(conv.id, third)
    await _echo(store, conv, "third", "third-record")

    assert (first, "skipped_without_native_record") in _settled(caplog)
    assert _errors(store, conv.id) == ["native_prompt_not_recorded"]


@pytest.mark.asyncio
async def test_without_handover_reports_the_older_input_is_reported_as_before(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(conv.id, _text("first"), stable_id="a" * 32)
    second = pending_inputs.record(conv.id, _text("second"), stable_id="b" * 32)
    caplog.set_level(logging.INFO)

    await _echo(store, conv, "second", "second-record")

    assert _settled(caplog) == [
        (first, "skipped_without_native_record"),
        (second, "native_transcript_matched"),
    ]
    assert _errors(store, conv.id) == ["native_prompt_not_recorded"]


@pytest.mark.asyncio
async def test_identical_texts_handed_over_out_of_order_settle_in_queue_order(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(conv.id, _text("same"), stable_id="a" * 32)
    second = pending_inputs.record(conv.id, _text("same"), stable_id="b" * 32)
    _handed_over(conv.id, second)
    _handed_over(conv.id, first)
    caplog.set_level(logging.INFO)

    await _echo(store, conv, "same", "same-1")
    await _echo(store, conv, "same", "same-2")

    assert _settled(caplog) == [
        (first, "native_transcript_matched"),
        (second, "native_transcript_matched"),
    ]
    assert _errors(store, conv.id) == []


@pytest.mark.asyncio
async def test_interrupted_input_handed_over_late_keeps_its_quiet_settlement(
    store: SqlAlchemyConversationStore, caplog: pytest.LogCaptureFixture
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(conv.id, _text("first"), stable_id="a" * 32)
    pending_inputs.mark_interrupted(conv.id, pending_inputs.pending_ids(conv.id))
    second = pending_inputs.record(conv.id, _text("second"), stable_id="b" * 32)
    _handed_over(conv.id, second)
    _handed_over(conv.id, first)
    caplog.set_level(logging.INFO)

    await _echo(store, conv, "second", "second-record")

    assert _settled(caplog) == [
        (second, "native_transcript_matched"),
        (first, "user_interrupted"),
    ]
    assert _errors(store, conv.id) == []
    assert pending_inputs.snapshot_for(conv.id) == []


@pytest.mark.asyncio
async def test_failed_append_keeps_the_handover_order_for_the_retry(
    store: SqlAlchemyConversationStore,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(conv.id, _text("first"), stable_id="a" * 32)
    second = pending_inputs.record(conv.id, _text("second"), stable_id="b" * 32)
    _handed_over(conv.id, second)
    _handed_over(conv.id, first)
    original_append = store.append

    def failing_append(*args: object, **kwargs: object) -> object:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "append", failing_append)
    with pytest.raises(RuntimeError, match="store unavailable"):
        await _echo(store, conv, "second", "second-record")
    monkeypatch.setattr(store, "append", original_append)
    caplog.set_level(logging.INFO)

    await _echo(store, conv, "second", "second-record")
    await _echo(store, conv, "first", "first-record")

    assert _settled(caplog) == [
        (second, "native_transcript_matched"),
        (first, "native_transcript_matched"),
    ]
    assert _errors(store, conv.id) == []
