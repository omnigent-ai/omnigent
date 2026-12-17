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
from omnigent.server.startup_inputs import STARTUP_LABEL
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements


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
    # The saved error carries the same bounded classification as the log row.
    error = saved[lost["error_item_id"]].data
    assert error.cause == "The delivery evidence does not show why the agent did not record it."
    assert error.message.endswith(
        "(cause=unknown reason=no_identity_linked_lifecycle stage=forward_accepted)"
    )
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
@pytest.mark.parametrize("saved_delivery", [True, False], ids=["saved_delivery", "flag_off"])
async def test_follower_echo_classifies_held_inputs_from_the_rows_already_loaded(
    db_uri: str, saved_delivery: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Test",
        labels={"omnigent.wrapper": "claude-native-ui", STARTUP_LABEL: "ready"},
    )
    awaiting_id = "a" * 32
    later_id = "b" * 32
    for stable_id, text in ((awaiting_id, "awaiting echo"), (later_id, "later message")):
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": text}],
                        user_authored=True,
                    ),
                    stable_id=stable_id,
                    status="incomplete",
                )
            ],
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

    with recorded_statements(db_uri) as statements:
        assert await _persist_external_conversation_item(
            conv.id, conv, body, store, saved_echo_waits=saved_delivery
        )

    reads = statements[: statements.index("BEGIN IMMEDIATE")]
    item_reads = [sql for sql in reads if sql.lstrip().startswith("SELECT conversation_items.")]
    # The retry lookup, the pending list, and restore's recheck of each row it recorded;
    # classifying the held input reuses those rows.
    assert len(item_reads) == 4
    items = store.list_items(conv.id).data
    echoed = [item for item in items if item.response_id == "resp_native"]
    assert [item.status for item in echoed] == ["completed"]
    errors = [item for item in items if item.type == "error"]
    if not saved_delivery:
        # As before saved-message delivery: the jumped-over input is reported undelivered now.
        assert len(errors) == 1
        assert pending_inputs.snapshot_for(conv.id) == []
        assert store.list_pending_inputs(conv.id) == []
        return
    assert errors == []
    # The input still awaiting its own echo stays queued.
    [awaiting] = pending_inputs.snapshot_for(conv.id)
    assert [item.id for item in store.list_pending_inputs(conv.id)] == [awaiting_id]
    pending_inputs.resolve(conv.id, awaiting["pending_id"])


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


def test_running_turn_heartbeats_keep_queued_input_alive_until_they_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(pending_inputs, "_now", lambda: clock[0])
    text = [{"type": "input_text", "text": "queued"}]
    pending_inputs.record("conv", text)
    clock[0] += pending_inputs._TTL_S + 1
    queued = pending_inputs.record("conv", text)
    pending_inputs.resolve("conv", pending_inputs.record("conv", text))
    pending_inputs.mark_interrupted("conv", [pending_inputs.record("conv", text)])

    def live_ids() -> list[str]:
        return [entry["pending_id"] for entry in pending_inputs.snapshot_for("conv")]

    heartbeat = {"type": "response.heartbeat"}
    for _ in range(44):  # 660 s of heartbeats, past the TTL
        clock[0] += 15
        _record_native_input_lifecycle("conv", heartbeat)
    assert live_ids() == [queued]
    clock[0] += pending_inputs._TTL_S
    assert live_ids() == [queued]
    clock[0] += 1
    _record_native_input_lifecycle("conv", heartbeat)
    assert live_ids() == []


@pytest.mark.asyncio
async def test_resend_left_behind_by_its_twins_record_settles_without_an_error(
    db_uri: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resend whose text was recorded under the older copy settles quietly.

    The old copy is first in the queue, so the resend's transcript record
    settles it. When a later message is recorded, the left-behind resend is
    drained like other uncertain inputs: no undelivered record and no consumed
    receipt naming it, since an extra receipt can clear another queued bubble.
    """
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "claude-native-ui"})
    texts = ["run the tests", "run the tests", "later"]
    old_copy, resend, later = (
        pending_inputs.record(
            conv.id,
            [{"type": "input_text", "text": text}],
            stable_id=letter * 32,
            background_titles_enabled=False,
        )
        for text, letter in zip(texts, "abc", strict=True)
    )
    published = Mock()
    monkeypatch.setattr(session_stream, "publish", published)
    caplog.set_level(logging.INFO)

    for index, text in enumerate(["run the tests", "later"]):
        await _persist_external_conversation_item(
            conv.id,
            conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                    "source_id": f"native:record-{index}:0",
                },
            ),
            store,
        )

    saved = store.list_items(conv.id).data
    assert [item.type for item in saved] == ["message", "message"]
    settled = {
        r.attributes["pending_id"]: r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "native_input_settled"
    }
    assert settled[old_copy]["outcome"] == "native_transcript_matched"
    assert settled[later]["outcome"] == "native_transcript_matched"
    assert settled[resend]["outcome"] == "prior_fifo_match_uncertain"
    assert settled[resend]["reason_code"] == "same_text_recorded"
    cleared = [
        call.args[1]["data"]["cleared_pending_id"]
        for call in published.call_args_list
        if call.args[1].get("type") == "session.input.consumed"
    ]
    assert resend not in cleared
    assert pending_inputs.pending_ids(conv.id) == []


@pytest.mark.asyncio
async def test_a_replayed_record_does_not_excuse_same_text_inputs(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deduplicated replay is no evidence that a newer same-text copy was recorded.

    The replay slips past the existence check (as a concurrent retry can),
    matches a newer copy and is deduplicated by the append. Both newer copies
    stay eligible: a later different record reports each as not recorded.
    """
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="Test", labels={"omnigent.wrapper": "claude-native-ui"})

    def record(text: str, letter: str) -> str:
        return pending_inputs.record(
            conv.id,
            [{"type": "input_text", "text": text}],
            stable_id=letter * 32,
            background_titles_enabled=False,
        )

    async def mirror(text: str, source: str) -> None:
        await _persist_external_conversation_item(
            conv.id,
            conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                    "source_id": source,
                },
            ),
            store,
        )

    record("run the tests", "a")
    await mirror("run the tests", "native:first-record:0")
    record("run the tests", "b")
    record("run the tests", "c")
    record("later", "d")
    monkeypatch.setattr(store, "get_item", Mock(return_value=None))
    await mirror("run the tests", "native:first-record:0")
    await mirror("later", "native:later-record:0")

    errors = [item for item in store.list_items(conv.id).data if item.type == "error"]
    assert [error.data.code for error in errors] == ["native_prompt_not_recorded"] * 2
    assert pending_inputs.pending_ids(conv.id) == []


@pytest.mark.asyncio
async def test_a_saved_resend_left_behind_stays_queued_until_its_own_echo(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With saved-message delivery, a left-behind same-text copy keeps its saved hold.

    Its saved row still awaits its own echo, so it is neither acknowledged nor
    dropped: no error, no consumed receipt, and it stays queued in memory and
    in storage, so a restore cannot resurrect an input clients saw settle.
    """
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        title="Test",
        labels={"omnigent.wrapper": "claude-native-ui", STARTUP_LABEL: "ready"},
    )
    rows = [("a" * 32, "run the tests"), ("b" * 32, "run the tests"), ("c" * 32, "later")]
    for stable_id, text in rows:
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": text}],
                        user_authored=True,
                    ),
                    stable_id=stable_id,
                    status="incomplete",
                )
            ],
        )
    published = Mock()
    monkeypatch.setattr(session_stream, "publish", published)

    for index, text in enumerate(["run the tests", "later"]):
        await _persist_external_conversation_item(
            conv.id,
            conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                    "source_id": f"native:record-{index}:0",
                },
            ),
            store,
            saved_echo_waits=True,
        )

    items = store.list_items(conv.id).data
    assert [item for item in items if item.type == "error"] == []
    [left_behind] = pending_inputs.snapshot_for(conv.id)
    assert [item.id for item in store.list_pending_inputs(conv.id)] == ["b" * 32]
    cleared = [
        call.args[1]["data"]["cleared_pending_id"]
        for call in published.call_args_list
        if call.args[1].get("type") == "session.input.consumed"
    ]
    assert left_behind["pending_id"] not in cleared
