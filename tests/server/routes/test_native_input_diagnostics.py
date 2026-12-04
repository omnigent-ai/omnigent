"""Durable native-message decisions can be joined to their original web input."""

import json
import logging
from unittest.mock import Mock

import pytest

from omnigent.debug_logging import record_to_row
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.runtime import pending_inputs, session_stream
from omnigent.server.routes._sessions.orchestration import (
    _persist_external_conversation_item,
    _record_native_input_lifecycle,
    _settle_undelivered_native_input,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.mark.asyncio
async def test_rejected_durable_input_restores_by_client_id_after_server_restart(
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    content = [{"type": "input_text", "text": "saved message"}]
    stable_id = "a" * 32
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                data=MessageData(role="user", content=content, user_authored=True),
                stable_id=stable_id,
                status="incomplete",
                created_by="alice@example.com",
            )
        ],
    )
    original_pending = pending_inputs.record(conv.id, content, stable_id=stable_id)
    original = pending_inputs.delivery_attributes_for(conv.id, original_pending)
    pending_inputs.reset_for_tests()
    newer = pending_inputs.record(conv.id, [{"type": "input_text", "text": "later message"}])

    for _ in range(2):
        await _settle_undelivered_native_input(
            store,
            conv.id,
            "resp_rejected",
            stable_id,
            pending_id=original_pending,
            delivery_attempt_id=str(original["delivery_attempt_id"]),
        )

    [saved] = store.list_items(conv.id).data
    assert saved.id == stable_id
    assert saved.response_id == "resp_rejected"
    assert saved.data.content == content
    assert saved.created_by == "alice@example.com"
    assert store.list_pending_inputs(conv.id) == []
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(conv.id)] == [newer]
    pending_inputs.resolve(conv.id, newer)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_append", [False, True])
async def test_skipped_message_logs_committed_ids_once_and_keeps_enqueue_identity(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failed_append: bool,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "claude-native-ui"})
    private = "private text from the missing message"
    first = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": private}],
        stable_id="a" * 32,
        background_titles_enabled=False,
    )
    pending_inputs.mark_delivery_stage(conv.id, first, "forward_accepted")
    before = pending_inputs.delivery_attributes_for(conv.id, first)
    second = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "later message"}],
        stable_id="b" * 32,
        background_titles_enabled=False,
    )
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "later message"}],
            },
            "response_id": "resp_native",
            "source_id": "native:later-record:0",
        },
    )
    published = Mock()
    monkeypatch.setattr(session_stream, "publish", published)
    caplog.set_level(logging.INFO)
    original_append = store.append
    if failed_append:
        monkeypatch.setattr(store, "append", Mock(side_effect=RuntimeError("store unavailable")))
        with pytest.raises(RuntimeError, match="store unavailable"):
            await _persist_external_conversation_item(conv.id, conv, body, store)
        assert not [
            r for r in caplog.records if getattr(r, "event_name", None) == "native_input_settled"
        ]
        assert [p["pending_id"] for p in pending_inputs.snapshot_for(conv.id)] == [first, second]
        monkeypatch.setattr(store, "append", original_append)

    matched_id = await _persist_external_conversation_item(conv.id, conv, body, store)
    rows = [
        record_to_row(r, "server")
        for r in caplog.records
        if getattr(r, "event_name", None) == "native_input_settled"
    ]
    assert len(rows) == 2
    lost, matched = [row["attributes"] for row in rows]
    saved = {item.id: item for item in store.list_items(conv.id).data}
    assert lost["outcome"] == "skipped_without_native_record"
    assert lost["pending_id"] == first
    assert lost["input_stable_id"] == "a" * 32
    assert lost["delivery_attempt_id"] == before["delivery_attempt_id"]
    assert lost["input_enqueued_at_ms"] == str(before["input_enqueued_at_ms"])
    assert lost["last_delivery_stage"] == "forward_accepted"
    assert lost["cause_class"] == "unknown"
    assert lost["reason_code"] == "no_identity_linked_lifecycle"
    assert int(lost["pending_age_ms"]) >= 0
    assert saved[lost["error_item_id"]].data.code == "native_prompt_not_recorded"
    assert saved[lost["error_item_id"]].response_id == lost["response_id"]
    assert lost["matched_item_id"] == matched_id
    assert lost["matched_response_id"] == saved[matched_id].response_id == "resp_native"
    assert lost["matched_pending_id"] == second
    assert lost["match_method"] == "normalized_text"
    assert matched["pending_id"] == second
    assert matched["input_stable_id"] == "b" * 32
    assert matched["outcome"] == "native_transcript_matched"
    assert matched["item_id"] == matched_id
    assert private not in json.dumps(rows)
    receipts = [
        session_stream._sse_safe_attributes(call.args[1]) for call in published.call_args_list
    ]
    assert {
        r["item_id"]: r["cleared_pending_id"] for r in receipts if "cleared_pending_id" in r
    } == {
        lost["item_id"]: first,
        matched_id: second,
    }
    assert any(
        r.get("item_id") == lost["error_item_id"] and r.get("response_id") == lost["response_id"]
        for r in receipts
    )

    newer = pending_inputs.record(conv.id, [{"type": "input_text", "text": "later message"}])
    assert await _persist_external_conversation_item(conv.id, conv, body, store) == matched_id
    assert (
        len(
            [r for r in caplog.records if getattr(r, "event_name", None) == "native_input_settled"]
        )
        == 2
    )
    assert [p["pending_id"] for p in pending_inputs.snapshot_for(conv.id)] == [newer]
    pending_inputs.resolve(conv.id, newer)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_client_id", [False, True])
@pytest.mark.parametrize(
    ("outcome", "cause_class", "reason_code"),
    [
        ("completed", "accepted_missing_native_record", "completed_without_native_record"),
        ("cancelled", "interrupted_or_lifecycle", "response_cancelled"),
        ("incomplete", "interrupted_or_lifecycle", "response_incomplete"),
    ],
)
async def test_lifecycle_without_a_native_record_has_a_stable_cause_class(
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    cause_class: str,
    reason_code: str,
    with_client_id: bool,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "codex-native"})
    first = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "missing"}],
        stable_id="a" * 32 if with_client_id else None,
        background_titles_enabled=False,
    )
    second = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "later"}],
        stable_id="b" * 32,
        background_titles_enabled=False,
    )
    identity = {
        key: value
        for key, value in pending_inputs.delivery_attributes_for(conv.id, first).items()
        if key in {"pending_id", "delivery_attempt_id", "input_stable_id"}
    }
    _record_native_input_lifecycle(
        conv.id,
        {
            "type": "response.in_progress",
            **identity,
            "response": {"id": "resp_missing"},
        },
    )
    _record_native_input_lifecycle(
        conv.id,
        {
            "type": f"response.{outcome}",
            **identity,
            "response": {"id": "resp_missing"},
        },
    )
    assert pending_inputs.has_pending(conv.id)
    assert [entry["pending_id"] for entry in pending_inputs.snapshot_for(conv.id)] == [
        first,
        second,
    ]
    caplog.set_level(logging.INFO)

    await _persist_external_conversation_item(
        conv.id,
        conv,
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "later"}],
                },
                "response_id": "resp_later",
                "source_id": "codex:later-record:0",
            },
        ),
        store,
    )

    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "native_input_settled"
        and record.attributes.get("pending_id") == first
    ]
    assert record.attributes["outcome"] == "skipped_without_native_record"
    assert record.attributes["cause_class"] == cause_class
    assert record.attributes["reason_code"] == reason_code
    assert record.attributes["lifecycle_response_id"] == "resp_missing"
    saved = {item.id: item for item in store.list_items(conv.id).data}
    assert saved[record.attributes["item_id"]].data.content[0]["text"] == "missing"
    assert saved[record.attributes["error_item_id"]].data.code == "native_prompt_not_recorded"


@pytest.mark.parametrize("invalid_key", ["input_stable_id", "pending_id", "delivery_attempt_id"])
def test_malformed_lifecycle_identity_does_not_fall_back_to_another_identifier(
    invalid_key: str,
) -> None:
    session_id = "conv_malformed_lifecycle_identity"
    pending_id = pending_inputs.record(session_id, [], stable_id="a" * 32)
    original = pending_inputs.delivery_attributes_for(session_id, pending_id)
    try:
        _record_native_input_lifecycle(
            session_id,
            {**original, "type": "response.completed", invalid_key: "invalid identity"},
        )
        assert (
            pending_inputs.delivery_attributes_for(session_id, pending_id)["last_delivery_stage"]
            == "server_queued"
        )
    finally:
        pending_inputs.resolve(session_id, pending_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_uncertain_or_interrupted_input_does_not_report_missing_message(
    db_uri: str, caplog: pytest.LogCaptureFixture, interrupted: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "claude-native-ui"})
    first = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "original"}],
        stable_id="a" * 32,
        background_titles_enabled=False,
    )
    uncertain = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "uncertain"}],
        stable_id="b" * 32,
        background_titles_enabled=False,
    )
    last = pending_inputs.record(
        conv.id,
        [{"type": "input_text", "text": "last"}],
        stable_id="c" * 32,
        background_titles_enabled=False,
    )
    original = pending_inputs.delivery_attributes_for(conv.id, uncertain)
    if interrupted:
        _record_native_input_lifecycle(
            conv.id,
            {"type": "response.cancelled", "input_stable_id": "b" * 32},
        )
        pending_inputs.mark_interrupted(conv.id, [uncertain])
    caplog.set_level(logging.INFO)
    await _persist_external_conversation_item(
        conv.id,
        conv,
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "original" if interrupted else "reformatted",
                        }
                    ],
                },
                "source_id": "native:reformatted:0",
            },
        ),
        store,
    )
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "native_input_settled"
    ]
    assert record.attributes["outcome"] == (
        "native_transcript_matched" if interrupted else "native_transcript_fifo_attributed"
    )
    assert record.attributes["pending_id"] == first
    assert record.attributes["match_method"] == (
        "normalized_text" if interrupted else "fifo_fallback"
    )
    assert "error_item_id" not in record.attributes
    later_id = await _persist_external_conversation_item(
        conv.id,
        conv,
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": "last"}]},
                "source_id": "native:last:0",
                "response_id": "resp_later",
            },
        ),
        store,
    )
    expected_outcome = "user_interrupted" if interrupted else "prior_fifo_match_uncertain"
    [uncertain_record] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "native_input_settled"
        and r.attributes["outcome"] == expected_outcome
    ]
    attrs = uncertain_record.attributes
    assert attrs["pending_id"] == uncertain
    assert attrs["input_stable_id"] == "b" * 32
    assert attrs["delivery_attempt_id"] == original["delivery_attempt_id"]
    assert attrs["input_enqueued_at_ms"] == original["input_enqueued_at_ms"]
    assert attrs["matched_item_id"] == later_id
    assert attrs["matched_pending_id"] == last
    assert attrs["matched_response_id"] == "resp_later"
    assert attrs["match_method"] == "normalized_text"
    assert attrs["cause_class"] == (
        "interrupted_or_lifecycle" if interrupted else "reconciliation_ambiguity"
    )
    assert attrs["reason_code"] == (
        "response_cancelled" if interrupted else "prior_fifo_attribution"
    )
    saved = {item.id: item for item in store.list_items(conv.id).data}
    assert len(saved) == 2
    assert saved[later_id].response_id == attrs["matched_response_id"]
    assert all(item.type != "error" for item in saved.values())
    assert "item_id" not in attrs and "error_item_id" not in attrs
    assert pending_inputs.snapshot_for(conv.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_receipt_expiry_publishes_its_persisted_error_without_failing_a_later_turn(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    record_property,
    cancelled: bool,
) -> None:
    import asyncio

    from omnigent.entities.conversation import ErrorData
    from omnigent.server import startup_inputs
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs, restore_pending_inputs
    from tests._helpers.polling import poll_until_async

    assert startup_inputs._RECEIPT_TIMEOUT_S == 600.0
    real_asyncio = asyncio
    fire_expiry = asyncio.Event()
    registered_delays: list[float] = []

    class ReceiptClock:
        def __getattr__(self, name):
            return getattr(real_asyncio, name)

        async def sleep(self, delay):
            registered_delays.append(delay)
            await fire_expiry.wait()

    monkeypatch.setattr(startup_inputs, "asyncio", ReceiptClock())
    logger = logging.getLogger("owned-expiry-sse")
    monkeypatch.setattr(logger, "level", logging.INFO)
    monkeypatch.setattr(logger, "propagate", False)
    logger.addHandler(caplog.handler)
    monkeypatch.setattr(session_stream, "sse_logging_enabled", lambda: True)
    monkeypatch.setattr(session_stream, "sse_event_logger", lambda: logger)
    published: list[dict] = []
    original_publish = session_stream.publish

    def observe_publish(session_id, event):
        published.append(event)
        return original_publish(session_id, event)

    monkeypatch.setattr(session_stream, "publish", observe_publish)
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Receipt deadline", labels={"omnigent.wrapper": "codex-native"}
    )
    [queued] = store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "owned receipt"}]
                ),
                stable_id="a" * 32,
            )
        ],
    )
    service = ManagedStartupInputs(store, HostRegistry())
    submissions: list[str] = []

    async def dispatch(context, session_id, event):
        assert await context.claim(store, session_id)
        await restore_pending_inputs(store, session_id)
        pending = pending_inputs.pending_id_for_stable_id(session_id, queued.id)
        assert pending is not None
        submissions.append(queued.id)
        return {"queued": True, "pending_id": pending}

    service.dispatch = dispatch
    from omnigent.server.routes._sessions.helpers import (
        _publish_status,
        _session_active_response_cache,
        _session_status_cache,
    )

    _publish_status(conv.id, "running", response_id="codex_later_turn", persist_live_status=False)
    stream = session_stream.subscribe(conv.id)
    next_event = asyncio.create_task(anext(stream))
    try:
        await poll_until_async(lambda: session_stream.has_subscribers(conv.id), timeout_s=2)
        await service._deliver_scoped(Mock(), conv.id, queued)
        await poll_until_async(lambda: bool(registered_delays), timeout_s=2)
        assert registered_delays == [600.0]
        if cancelled:
            store.set_labels(conv.id, {startup_inputs.STARTUP_LABEL: "cancelled"})
        watches = list(service._receipt_watches.values())
        assert len(watches) == 1
        fire_expiry.set()
        await asyncio.gather(*watches)
        if not cancelled:
            await service._report_failure(
                conv.id,
                f"unconfirmed_{queued.id}",
                startup_inputs._UNCONFIRMED_INPUT_NOTE,
                publish_status=False,
            )
        errors = [
            item for item in store.list_items(conv.id).data if isinstance(item.data, ErrorData)
        ]
        if cancelled:
            assert errors == []
            assert not [e for e in published if e.get("type") == "response.output_item.done"]
        else:
            [failure] = errors
            assert failure.data.code == "startup_input_failed" and failure.data.level in {
                None,
                "error",
            }
            [frame] = [
                e
                for e in published
                if e.get("type") == "response.output_item.done"
                and e.get("item", {}).get("id") == failure.id
            ]
            assert frame == await asyncio.wait_for(next_event, timeout=2)
            [row] = [
                record_to_row(r, "server")
                for r in caplog.records
                if getattr(r, "event_name", None) == "response.output_item.done"
                and getattr(r, "attributes", {}).get("item_id") == failure.id
            ]
            attrs = row["attributes"]
            assert attrs["item_type"] == "error" and attrs.get("item_level") != "info"
            assert (
                attrs["item_code"] == "startup_input_failed"
                and attrs["item_source"] == "execution"
            )
            record_property(
                "expiry_error_shape",
                json.dumps({"event_name": row["event_name"], "attributes": attrs}),
            )
        assert not [
            e
            for e in published
            if e.get("type") == "session.status" and e.get("status") == "failed"
        ]
        assert _session_status_cache.get(conv.id) == "running"
        assert _session_active_response_cache.get(conv.id) == "codex_later_turn"
        assert submissions == [queued.id]
    finally:
        next_event.cancel()
        await asyncio.gather(next_event, return_exceptions=True)
        await stream.aclose()
        await service.shutdown()
        logger.removeHandler(caplog.handler)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_arrives", "committed_reply_lost"), [(False, False), (True, False), (True, True)]
)
@pytest.mark.parametrize("cache_rebuilt", [False, True])
async def test_later_text_receipt_preserves_an_older_owned_deadline(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    first_arrives: bool,
    cache_rebuilt: bool,
    committed_reply_lost: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio

    from omnigent.entities.conversation import ErrorData
    from omnigent.server import startup_inputs
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs, restore_pending_inputs
    from tests._helpers.polling import poll_until_async

    assert startup_inputs._RECEIPT_TIMEOUT_S == 600.0
    caplog.set_level(logging.INFO)
    real_asyncio = asyncio
    fire_expiry = asyncio.Event()
    registered_delays: list[float] = []

    class ReceiptClock:
        def __getattr__(self, name):
            return getattr(real_asyncio, name)

        async def sleep(self, delay):
            registered_delays.append(delay)
            await fire_expiry.wait()

    monkeypatch.setattr(startup_inputs, "asyncio", ReceiptClock())
    published: list[dict] = []
    original_publish = session_stream.publish

    def observe_publish(session_id, event):
        published.append(event)
        return original_publish(session_id, event)

    monkeypatch.setattr(session_stream, "publish", observe_publish)
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Reordered text receipts", labels={"omnigent.wrapper": "codex-native"}
    )
    texts = ["older", "later"]
    queued = store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                data=MessageData(
                    role="user",
                    origin="loop" if index == 0 else None,
                    content=[
                        {"type": "input_text", "text": text},
                        {
                            "type": "input_file",
                            "filename": f"attachment-{index}.txt",
                            "file_data": "data:text/plain;base64,YQ==",
                        },
                    ],
                ),
                created_by=f"author-{index}@example.test",
                stable_id=str(index + 1) * 32,
            )
            for index, text in enumerate(texts)
        ],
    )
    service = ManagedStartupInputs(store, HostRegistry())
    try:
        await restore_pending_inputs(store, conv.id)
        for item in queued:
            service._watch_receipt(conv.id, item.id)
        await poll_until_async(lambda: len(registered_delays) == 2, timeout_s=2)
        assert registered_delays == [600.0, 600.0]
        if cache_rebuilt:
            pending_inputs.reset_for_tests()
            await restore_pending_inputs(store, conv.id)

        async def receipt(index: int) -> None:
            await _persist_external_conversation_item(
                conv.id,
                conv,
                SessionEventInput(
                    type="external_conversation_item",
                    data={
                        "item_type": "message",
                        "item_data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": texts[index]}],
                        },
                        "source_id": f"native:receipt:{index}",
                        "response_id": f"codex_turn_{index}",
                    },
                ),
                store,
            )

        if committed_reply_lost:
            original_append = store.append

            def commit_then_lose_reply(*args, **kwargs):
                original_append(*args, **kwargs)
                raise RuntimeError("committed append reply lost")

            with monkeypatch.context() as patch:
                patch.setattr(store, "append", commit_then_lose_reply)
                with pytest.raises(RuntimeError, match="committed append reply lost"):
                    await receipt(0)
            assert store.get_item(conv.id, queued[0].id) is None
            assert pending_inputs.pending_id_for_stable_id(conv.id, queued[0].id) is not None

        await receipt(1)
        await receipt(1)
        [retained] = [
            record_to_row(record, "server")
            for record in caplog.records
            if getattr(record, "event_name", None) == "native_input_receipt_wait_preserved"
        ]
        assert retained["session_id"] == conv.id
        assert retained["attributes"] == {
            "retained_input_count": "1",
            "retained_input_ids": json.dumps([queued[0].id], separators=(",", ":")),
            "retained_input_ids_truncated": "False",
        }
        assert not [item for item in store.list_items(conv.id).data if item.type == "error"]
        if not committed_reply_lost:
            assert store.get_item(conv.id, queued[0].id).status == "incomplete"
        if first_arrives:
            await receipt(0)
            await receipt(0)
            messages = [
                item
                for item in store.list_items(conv.id, order="asc").data
                if isinstance(item.data, MessageData)
            ]
            assert len(messages) == 2
            assert [item.response_id for item in messages] == ["codex_turn_0", "codex_turn_1"]
            assert [item.created_by for item in messages] == [
                "author-0@example.test",
                "author-1@example.test",
            ]
            assert [item.data.origin for item in messages] == ["loop", None]
            assert [
                [b["filename"] for b in item.data.content if b.get("type") == "input_file"]
                for item in messages
            ] == [["attachment-0.txt"], ["attachment-1.txt"]]
            if committed_reply_lost:
                watches = list(service._receipt_watches.values())
                fire_expiry.set()
                await asyncio.gather(*watches)
                assert not [
                    item for item in store.list_items(conv.id).data if item.type == "error"
                ]
        else:
            watches = list(service._receipt_watches.values())
            fire_expiry.set()
            await asyncio.gather(*watches)
            assert store.get_item(conv.id, queued[0].id).status == "failed"
            [failure] = [
                item for item in store.list_items(conv.id).data if isinstance(item.data, ErrorData)
            ]
            assert failure.data.code == "startup_input_failed"
            [event] = [
                event
                for event in published
                if event.get("type") == "response.output_item.done"
                and event.get("item", {}).get("id") == failure.id
            ]
            attrs = session_stream._sse_safe_attributes(event)
            assert attrs["item_type"] == "error" and attrs.get("item_level") != "info"
            assert attrs["item_code"] == "startup_input_failed"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining_owner", [False, True])
async def test_retiring_receipt_watcher_releases_only_its_own_protection(
    db_uri: str, remaining_owner: bool, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs, restore_pending_inputs

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Receipt owner retires", labels={"omnigent.wrapper": "codex-native"}
    )
    caplog.set_level(logging.INFO)
    queued = store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                stable_id=str(index + 1) * 32,
                data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
            )
            for index, text in enumerate(("older", "later"))
        ],
    )
    await restore_pending_inputs(store, conv.id)
    first = ManagedStartupInputs(store, HostRegistry())
    second = ManagedStartupInputs(store, HostRegistry())
    try:
        first._watch_receipt(conv.id, queued[0].id)
        if remaining_owner:
            second._watch_receipt(conv.id, queued[0].id)
        await first.shutdown()
        await _persist_external_conversation_item(
            conv.id,
            conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "later"}],
                    },
                    "source_id": "native:later:user",
                    "response_id": "codex_later_turn",
                },
            ),
            store,
        )
        preserved_events = [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "native_input_receipt_wait_preserved"
        ]
        assert len(preserved_events) == (1 if remaining_owner else 0)
        errors = [item for item in store.list_items(conv.id).data if item.type == "error"]
        assert len(errors) == (0 if remaining_owner else 1)
        older = store.get_item(conv.id, queued[0].id)
        if remaining_owner:
            assert older is not None and older.status == "incomplete"
        else:
            assert older is None
            assert errors[0].data.code == "native_prompt_not_recorded"
    finally:
        await first.shutdown()
        await second.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining_owner", [False, True])
async def test_cancel_requested_receipt_watch_no_longer_owns_a_deadline(
    db_uri: str, remaining_owner: bool
) -> None:
    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs, has_active_receipt_watch

    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(title="Watch cancellation")
    first = ManagedStartupInputs(store, HostRegistry())
    second = ManagedStartupInputs(store, HostRegistry())
    try:
        first._watch_receipt(conversation.id, "a" * 32)
        if remaining_owner:
            second._watch_receipt(conversation.id, "a" * 32)
        assert has_active_receipt_watch(conversation.id, "a" * 32)
        assert not has_active_receipt_watch("another-session", "a" * 32)
        assert not has_active_receipt_watch(conversation.id, "b" * 32)
        with workspace_scope(current_workspace_id() + 1):
            assert not has_active_receipt_watch(conversation.id, "a" * 32)
        [watch] = first._receipt_watches.values()
        watch.cancel()
        assert not watch.done() and watch.cancelling()
        assert has_active_receipt_watch(conversation.id, "a" * 32) is remaining_owner
    finally:
        await first.shutdown()
        await second.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["no_match", "quiet", "ephemeral", "rollback"])
async def test_receipt_wait_exposure_requires_successful_real_protection(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
) -> None:
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs

    caplog.set_level(logging.INFO)
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(labels={"omnigent.wrapper": "codex-native"})
    texts = ["older", "later"]
    for index, text in enumerate(texts):
        stable_id = str(index + 1) * 32
        if scenario != "ephemeral" or index != 0:
            store.append(
                conversation.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="incomplete",
                        stable_id=stable_id,
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": text}]
                        ),
                    )
                ],
            )
        pending_inputs.record(
            conversation.id, [{"type": "input_text", "text": text}], stable_id=stable_id
        )
    service = ManagedStartupInputs(store, HostRegistry())
    try:
        if scenario != "ephemeral":
            service._watch_receipt(conversation.id, "1" * 32)
        if scenario == "quiet":
            pending_id = pending_inputs.pending_id_for_stable_id(conversation.id, "1" * 32)
            assert pending_id is not None
            pending_inputs.mark_interrupted(conversation.id, [pending_id])
        event = SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "message",
                "source_id": "native:later:user",
                "response_id": "native_later",
                "item_data": {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "unmatched" if scenario == "no_match" else "later",
                        }
                    ],
                },
            },
        )
        if scenario == "rollback":

            def fail_append(*args, **kwargs):
                raise RuntimeError("append unavailable")

            monkeypatch.setattr(store, "append", fail_append)
            with pytest.raises(RuntimeError, match="append unavailable"):
                await _persist_external_conversation_item(
                    conversation.id, conversation, event, store
                )
        else:
            await _persist_external_conversation_item(conversation.id, conversation, event, store)
        assert not [
            record
            for record in caplog.records
            if getattr(record, "event_name", None) == "native_input_receipt_wait_preserved"
        ]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_receipt_wait_exposure_bounds_exported_ids_and_counts_all_retained_inputs(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs, restore_pending_inputs

    caplog.set_level(logging.INFO)
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation(labels={"omnigent.wrapper": "codex-native"})
    queued = store.append(
        conversation.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                stable_id=f"{index + 1:032x}",
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": f"input {index}"}]
                ),
            )
            for index in range(10)
        ],
    )
    await restore_pending_inputs(store, conversation.id)
    service = ManagedStartupInputs(store, HostRegistry())
    try:
        for item in queued[:-1]:
            service._watch_receipt(conversation.id, item.id)
        await _persist_external_conversation_item(
            conversation.id,
            conversation,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "source_id": "native:later:user",
                    "response_id": "native_later",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "input 9"}],
                    },
                },
            ),
            store,
        )
        [row] = [
            record_to_row(record, "server")
            for record in caplog.records
            if getattr(record, "event_name", None) == "native_input_receipt_wait_preserved"
        ]
        attributes = row["attributes"]
        assert attributes == {
            "retained_input_count": "9",
            "retained_input_ids": json.dumps(
                [item.id for item in queued[:8]], separators=(",", ":")
            ),
            "retained_input_ids_truncated": "True",
        }
        assert row["level"] == "INFO" and row["source"] == "server"
    finally:
        await service.shutdown()
