"""Confirmed Stop generations and admission safety across gate views."""

import asyncio
import threading
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from omnigent.server import session_live_state
from omnigent.server.runner_stop_fences import RunnerStopFences
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_RUNNER = "runner-original"
_EPOCH = "00000000-0000-4000-8000-000000000001"
_NEXT_EPOCH = "00000000-0000-4000-8000-000000000002"


@pytest.fixture
def bound_store(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    store.set_runner_id(session.id, _RUNNER)
    store.set_session_live_status(session.id, "running")
    return store, session.id


async def test_pending_stop_never_authorizes_failure_suppression(bound_store) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)

    pending = await fences.arm(session_id, _RUNNER)

    assert pending is not None and not pending.confirmed
    assert not await fences.consume(session_id, _RUNNER)
    assert store.get_conversation(session_id).live_status == "running"


async def test_acknowledgement_metadata_failure_is_not_a_best_effort_display_write(
    bound_store, monkeypatch
) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    pending = await fences.arm(session_id, _RUNNER)
    assert pending is not None
    monkeypatch.setattr(
        store,
        "replace_runner_stop_fence",
        Mock(side_effect=RuntimeError("acknowledgement failed")),
    )

    with pytest.raises(RuntimeError, match="acknowledgement failed"):
        await fences.acknowledge(session_id, pending)

    assert store.get_runner_stop_fence(session_id) == pending
    assert store.get_conversation(session_id).live_status == "running"


@pytest.mark.parametrize("after_cancellation", ["confirm", "new_input", "metadata_error"])
async def test_positive_ack_confirmation_outlives_its_cancelled_caller(
    bound_store, monkeypatch, caplog, after_cancellation
) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    pending = await fences.arm(session_id, _RUNNER)
    assert pending is not None
    entered, release = threading.Event(), threading.Event()
    queued = asyncio.Event()
    submit_required = session_live_state.submit_required

    def hold_writer() -> None:
        entered.set()
        release.wait()

    held = submit_required("hold_before_ack", hold_writer)

    def observe_ack_queue(description, callback, *args):
        future = submit_required(description, callback, *args)
        if description == "acknowledge_runner_stop" and args[0] == session_id:
            queued.set()
        return future

    monkeypatch.setattr(session_live_state, "submit_required", observe_ack_queue)
    caller = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        # This API is reached only after the protocol layer validates a stopped ACK.
        caller = asyncio.create_task(fences.acknowledge(session_id, pending))
        await asyncio.wait_for(queued.wait(), timeout=5)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        if after_cancellation == "new_input":
            assert await fences.invalidate_accepted_input(session_id)
        elif after_cancellation == "metadata_error":
            monkeypatch.setattr(
                store,
                "replace_runner_stop_fence",
                Mock(side_effect=RuntimeError("sensitive store error")),
            )
        release.set()
        await asyncio.wrap_future(held)
        await asyncio.wrap_future(submit_required("drain_cancelled_ack", lambda: None))
        proof = store.get_runner_stop_fence(session_id)
        if after_cancellation == "confirm":
            assert proof is not None and proof.confirmed
            assert store.get_conversation(session_id).live_status == "idle"
        elif after_cancellation == "new_input":
            assert proof is None
            assert store.get_conversation(session_id).live_status == "running"
        else:
            assert proof == pending
            assert store.get_conversation(session_id).live_status == "running"
            unavailable = [
                record
                for record in caplog.records
                if getattr(record, "event_name", None) == "runner_stop_fence"
                and record.attributes.get("operation") == "acknowledge_after_cancellation"
            ]
            assert len(unavailable) == 1
            assert unavailable[0].attributes["error_type"] == "RuntimeError"
            assert "sensitive store error" not in caplog.text
    finally:
        release.set()
        if caller is not None:
            await asyncio.gather(caller, return_exceptions=True)
        await asyncio.wrap_future(held)
        await asyncio.wrap_future(submit_required("drain_ack_test", lambda: None))


async def test_positive_ack_fences_only_the_original_stopped_generation(bound_store) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    pending = await fences.arm(session_id, _RUNNER)
    assert pending is not None

    assert await fences.acknowledge(session_id, pending)
    store.set_session_live_status(
        session_id, "running"
    )  # A stale status write, not new admission.
    assert await fences.consume(session_id, _RUNNER)
    assert store.get_conversation(session_id).live_status == "idle"

    await fences.invalidate_accepted_input(session_id)
    store.set_session_live_status(session_id, "running")
    assert not await fences.consume(session_id, _RUNNER)
    assert not await fences.acknowledge(session_id, pending)
    assert store.get_conversation(session_id).live_status == "running"


async def test_off_writer_invalidates_an_existing_on_epoch_fence(bound_store) -> None:
    store, session_id = bound_store
    on = RunnerStopFences(store, _EPOCH)
    pending = await on.arm(session_id, _RUNNER)
    assert pending is not None
    assert await on.acknowledge(session_id, pending)
    gate = Mock(return_value="")
    off = RunnerStopFences(store, gate)

    assert await off.arm(session_id, _RUNNER) is None
    assert not await off.consume(session_id, _RUNNER)
    gate.reset_mock()
    assert await off.invalidate_accepted_input(session_id)

    gate.assert_not_called()
    assert store.get_runner_stop_fence(session_id) is None
    assert not await on.consume(session_id, _RUNNER)


async def test_new_admission_before_ack_prevents_late_confirmation(bound_store) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    pending = await fences.arm(session_id, _RUNNER)
    assert pending is not None

    assert await fences.invalidate_accepted_input(session_id)

    assert not await fences.acknowledge(session_id, pending)
    assert not await fences.consume(session_id, _RUNNER)
    assert store.get_conversation(session_id).live_status == "running"


async def test_epoch_change_does_not_confirm_or_consume_old_metadata(bound_store) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    pending = await fences.arm(session_id, _RUNNER)
    assert pending is not None
    fences.set_epoch_provider(_NEXT_EPOCH)

    assert not await fences.consume(session_id, _RUNNER)
    assert await fences.acknowledge(session_id, pending)
    assert store.get_runner_stop_fence(session_id) is None
    newer = await fences.arm(session_id, _RUNNER)
    assert newer is not None and newer.epoch == _NEXT_EPOCH and newer.stop_id != pending.stop_id
    assert await fences.acknowledge(session_id, newer)
    fences.set_epoch_provider(_EPOCH)

    assert not await fences.consume(session_id, _RUNNER)
    assert store.get_runner_stop_fence(session_id).epoch == _NEXT_EPOCH


async def test_gate_disable_preserves_ack_settlement_without_confirmed_fence(bound_store) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    pending = await fences.arm(session_id, _RUNNER)
    assert pending is not None
    fences.set_epoch_provider(None)

    assert await fences.acknowledge(session_id, pending)

    assert store.get_runner_stop_fence(session_id) is None
    assert store.get_conversation(session_id).live_status == "idle"
    assert not await fences.consume(session_id, _RUNNER)


async def test_repeated_stops_share_confirmation_without_erasing_a_real_failure(
    bound_store,
) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    first = await fences.arm(session_id, _RUNNER)
    second = await fences.arm(session_id, _RUNNER)
    assert first is not None and first == second

    assert await fences.acknowledge(session_id, first)
    assert await fences.acknowledge(session_id, second)
    store.set_session_live_status(session_id, "failed")

    assert not await fences.consume(session_id, _RUNNER)
    assert not await fences.acknowledge(session_id, first)
    assert store.get_conversation(session_id).live_status == "failed"


async def test_old_adapters_do_not_call_unmapped_future_apis_or_gates() -> None:
    unavailable = Mock(side_effect=AssertionError("unmapped future API"))
    gate = Mock(side_effect=AssertionError("unsupported backend must stay off"))
    store = SimpleNamespace(
        supports_runner_stop_fences=False,
        get_runner_stop_fence=unavailable,
        replace_runner_stop_fence=unavailable,
        invalidate_runner_stop_fence=unavailable,
    )
    fences = RunnerStopFences(cast(ConversationStore, store), gate)

    assert await fences.arm("public-session", _RUNNER) is None
    assert not await fences.consume("public-session", _RUNNER)
    assert not await fences.invalidate_accepted_input("public-session")
    unavailable.assert_not_called()
    gate.assert_not_called()


async def test_metadata_failure_never_accepts_work_without_invalidation(
    bound_store, monkeypatch
) -> None:
    store, session_id = bound_store
    fences = RunnerStopFences(store, _EPOCH)
    monkeypatch.setattr(
        store, "get_runner_stop_fence", Mock(side_effect=RuntimeError("read failed"))
    )

    assert await fences.arm(session_id, _RUNNER) is None
    assert not await fences.consume(session_id, _RUNNER)

    monkeypatch.setattr(
        store, "invalidate_runner_stop_fence", Mock(side_effect=RuntimeError("clear failed"))
    )
    with pytest.raises(RuntimeError, match="clear failed"):
        await fences.invalidate_accepted_input(session_id)
