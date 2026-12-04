"""Conditional private Stop fences on shared and split store databases."""

from dataclasses import replace

import pytest

from omnigent.db.utils import now_epoch
from omnigent.entities import (
    MessageData,
    NewConversationItem,
    SlashCommandData,
    TerminalCommandData,
)
from omnigent.errors import OmnigentError
from omnigent.runner_stop import RUNNER_STOP_FENCE_LABEL_KEY, RunnerStopFence
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
    _upsert_prepared_labels,
)

_RUNNER = "runner-original"
_EPOCH = "00000000-0000-4000-8000-000000000001"
_STOP_ID = "00000000000040008000000000000002"


@pytest.fixture(params=["conversation_store", "split_db_conversation_store"])
def stop_store(request: pytest.FixtureRequest) -> SqlAlchemyConversationStore:
    return request.getfixturevalue(request.param)


def test_stop_fence_requires_a_matching_pending_generation_before_idle_settlement(
    stop_store,
) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    stop_store.set_session_live_status(session.id, "running")
    pending = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    confirmed = replace(pending, confirmed=True)

    assert not stop_store.replace_runner_stop_fence(
        session.id, None, confirmed, expected_runner_id=_RUNNER, settle_idle=True
    )
    assert stop_store.replace_runner_stop_fence(
        session.id, None, pending, expected_runner_id=_RUNNER
    )
    assert stop_store.get_conversation(session.id).live_status == "running"
    assert stop_store.get_runner_stop_fence(session.id) == pending
    assert stop_store.replace_runner_stop_fence(
        session.id, pending, confirmed, expected_runner_id=_RUNNER, settle_idle=True
    )
    assert stop_store.get_conversation(session.id).live_status == "idle"
    assert stop_store.get_runner_stop_fence(session.id) == confirmed
    assert not stop_store.replace_runner_stop_fence(
        session.id, confirmed, pending, expected_runner_id=_RUNNER
    )


def test_accepted_work_invalidation_prevents_a_late_acknowledgement(stop_store) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    pending = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, pending, expected_runner_id=_RUNNER
    )

    assert stop_store.invalidate_runner_stop_fence(session.id)
    assert not stop_store.invalidate_runner_stop_fence(session.id)
    stop_store.set_session_live_status(session.id, "running")

    assert not stop_store.replace_runner_stop_fence(
        session.id,
        pending,
        replace(pending, confirmed=True),
        expected_runner_id=_RUNNER,
        settle_idle=True,
    )
    assert stop_store.get_runner_stop_fence(session.id) is None
    assert stop_store.get_conversation(session.id).live_status == "running"


def test_ack_can_discard_an_in_flight_generation_without_retaining_confirmation(
    stop_store,
) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    stop_store.set_session_live_status(session.id, "running")
    pending = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, pending, expected_runner_id=_RUNNER
    )

    assert stop_store.replace_runner_stop_fence(
        session.id, pending, None, expected_runner_id=_RUNNER, settle_idle=True
    )
    assert stop_store.get_runner_stop_fence(session.id) is None
    assert stop_store.get_conversation(session.id).live_status == "idle"


def test_stop_fence_cannot_settle_a_replacement_runner_or_a_real_failure(stop_store) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    pending = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, pending, expected_runner_id=_RUNNER
    )
    stop_store.set_session_live_status(session.id, "failed")
    assert not stop_store.replace_runner_stop_fence(
        session.id,
        pending,
        replace(pending, confirmed=True),
        expected_runner_id=_RUNNER,
        settle_idle=True,
    )
    assert stop_store.get_conversation(session.id).live_status == "failed"

    stop_store.replace_runner_id(session.id, "runner-new-work")
    stop_store.set_session_live_status(session.id, "running")
    assert not stop_store.replace_runner_stop_fence(
        session.id,
        pending,
        replace(pending, confirmed=True),
        expected_runner_id=_RUNNER,
        settle_idle=True,
    )
    assert stop_store.get_conversation(session.id).live_status == "running"


def test_stop_fence_is_private_and_unrelated_state_writes_preserve_it(stop_store) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    pending = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, pending, expected_runner_id=_RUNNER
    )

    with pytest.raises(OmnigentError, match="server-internal"):
        stop_store.set_labels(session.id, {RUNNER_STOP_FENCE_LABEL_KEY: pending.to_json()})
    stop_store.set_session_state(session.id, {"caller": "state"})

    assert RUNNER_STOP_FENCE_LABEL_KEY not in stop_store.get_conversation(session.id).labels
    assert stop_store.get_conversation(session.id).session_state == {"caller": "state"}
    assert stop_store.get_runner_stop_fence(session.id) == pending
    assert stop_store.get_session_recovery(session.id) is None


def test_admission_invalidation_removes_even_a_future_or_corrupt_private_record(
    stop_store,
) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    with stop_store._conv_session_immediate("seed_future_stop_fence") as db:
        _upsert_prepared_labels(
            db, session.id, {RUNNER_STOP_FENCE_LABEL_KEY: '{"schema":2}'}, now_epoch()
        )

    assert stop_store.get_runner_stop_fence(session.id) is None
    assert not stop_store.replace_runner_stop_fence(
        session.id, None, RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID), expected_runner_id=_RUNNER
    )
    assert stop_store.invalidate_runner_stop_fence(session.id)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID), expected_runner_id=_RUNNER
    )


def test_unmapped_sql_adapters_do_not_implicitly_opt_in(db_uri) -> None:
    class LegacyPublicIdAdapter(SqlAlchemyConversationStore):
        pass

    store = LegacyPublicIdAdapter(db_uri)
    assert not store.supports_runner_stop_fences


def test_fence_value_runner_and_database_guard_must_both_match_before_settlement(
    stop_store,
) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, "runner-new-work")
    stop_store.set_session_live_status(session.id, "running")
    stale = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID, confirmed=True)
    with stop_store._conv_session_immediate("seed_stale_stop_fence") as db:
        _upsert_prepared_labels(
            db, session.id, {RUNNER_STOP_FENCE_LABEL_KEY: stale.to_json()}, now_epoch()
        )

    assert not stop_store.replace_runner_stop_fence(
        session.id, stale, None, expected_runner_id="runner-new-work", settle_idle=True
    )
    assert stop_store.get_conversation(session.id).live_status == "running"
    assert stop_store.get_runner_stop_fence(session.id) == stale


@pytest.mark.parametrize("input_type", ["message", "slash_command", "terminal_command"])
def test_new_input_invalidates_a_stop_atomically_but_a_retry_does_not(
    stop_store, monkeypatch, input_type
) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    fence = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, fence, expected_runner_id=_RUNNER
    )
    data = {
        "message": MessageData(role="user", content=[{"type": "input_text", "text": "continue"}]),
        "slash_command": SlashCommandData(agent="test", kind="skill", name="check", arguments=""),
        "terminal_command": TerminalCommandData(kind="input", input="pwd"),
    }[input_type]
    item = NewConversationItem(
        type=input_type, response_id="new-response", data=data, stable_id="ab" * 16
    )
    original_fold = stop_store._fold_latest_activity_error

    def fail_after_insertion(*args, **kwargs):
        raise RuntimeError("append rejected")

    monkeypatch.setattr(stop_store, "_fold_latest_activity_error", fail_after_insertion)
    with pytest.raises(RuntimeError, match="append rejected"):
        stop_store.append(session.id, [item])
    assert stop_store.get_item(session.id, item.stable_id) is None
    assert stop_store.get_runner_stop_fence(session.id) == fence

    monkeypatch.setattr(stop_store, "_fold_latest_activity_error", original_fold)
    assert not stop_store.append(session.id, [item])[0].deduplicated
    assert stop_store.get_runner_stop_fence(session.id) is None
    assert stop_store.replace_runner_stop_fence(
        session.id, None, fence, expected_runner_id=_RUNNER
    )
    assert stop_store.append(session.id, [item])[0].deduplicated
    assert stop_store.get_runner_stop_fence(session.id) == fence


def test_only_server_generated_prior_input_records_can_preserve_a_fence(stop_store) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    fence = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, fence, expected_runner_id=_RUNNER
    )
    prior_input = NewConversationItem(
        type="message",
        response_id="prior-response",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "prior input"}]),
    )
    prior_input._preserves_runner_stop_fence = True
    assert "_preserves_runner_stop_fence" not in prior_input.model_dump()
    stop_store.append(session.id, [prior_input])
    assert stop_store.get_runner_stop_fence(session.id) == fence

    forged = NewConversationItem.model_validate(
        {**prior_input.model_dump(), "_preserves_runner_stop_fence": True}
    )
    assert forged._preserves_runner_stop_fence is False
    stop_store.append(session.id, [forged])
    assert stop_store.get_runner_stop_fence(session.id) is None


@pytest.mark.parametrize("operation", ["replace_same_runner", "clear_runner"])
def test_explicit_binding_admission_invalidates_the_old_generation(stop_store, operation) -> None:
    session = stop_store.create_conversation()
    stop_store.set_runner_id(session.id, _RUNNER)
    fence = RunnerStopFence(_EPOCH, _RUNNER, _STOP_ID)
    assert stop_store.replace_runner_stop_fence(
        session.id, None, fence, expected_runner_id=_RUNNER
    )

    if operation == "replace_same_runner":
        stop_store.replace_runner_id(session.id, _RUNNER)
    else:
        stop_store.clear_runner_id(session.id)

    assert stop_store.get_runner_stop_fence(session.id) is None
