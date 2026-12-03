"""Tests for :class:`A2uiActionStore` against a migrated database."""

from __future__ import annotations

import asyncio
import random
import string
import threading
from typing import Any

import pytest

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent_a2ui import service as service_module
from omnigent_a2ui.actions import A2uiActionError, Submission
from omnigent_a2ui.protocol import CATALOG_ID
from omnigent_a2ui.service import A2uiService, Producer, WaiterHook
from omnigent_a2ui.stores.action_store import (
    ACCEPT_CLAIM_TTL_S,
    COLLECTED_CLAIM_TTL_S,
    DELIVERY_RETRY_S,
    MESSAGE_LEASE_S,
    A2uiActionStore,
    IndexOutdatedError,
)
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
TOOL = Producer(kind="tool", name="my-agent")
FORM = [
    {"id": "root", "component": "Column", "children": ["go", "other"]},
    {"id": "go", "component": "Button", "child": "go_label", "action": {"event": {"name": "go"}}},
    {"id": "go_label", "component": "Text", "text": "Go"},
    {
        "id": "other",
        "component": "Button",
        "child": "other_label",
        "action": {"event": {"name": "other"}},
    },
    {"id": "other_label", "component": "Text", "text": "Other"},
]


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    now = [1_000]
    monkeypatch.setattr("omnigent_a2ui.stores.surface_store.now_epoch", lambda: now[0])
    monkeypatch.setattr("omnigent_a2ui.stores.action_store.now_epoch", lambda: now[0])
    return now


@pytest.fixture()
def service(db_uri: str, clock: list[int], monkeypatch: pytest.MonkeyPatch) -> A2uiService:
    del clock
    monkeypatch.setattr(service_module.session_stream, "publish", lambda *_: None)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    return A2uiService(surface_store=A2uiSurfaceStore(db_uri), conversation_store=conversations)


@pytest.fixture()
def actions(db_uri: str, clock: list[int]) -> A2uiActionStore:
    del clock
    return A2uiActionStore(db_uri)


def _render(
    service: A2uiService,
    messages: list[dict[str, Any]],
    *,
    op_id: str,
    waiter_hook: WaiterHook | None = None,
) -> tuple[str, str | None]:
    accepted, waiter_id = asyncio.run(
        service.accept_render(
            session_id=SESSION,
            messages=messages,
            op_id=op_id,
            producer=TOOL,
            owner_invocation_id="inv_1",
            waiter_hook=waiter_hook,
        )
    )
    return accepted[0].instance_id, waiter_id


def _create_form(
    service: A2uiService, waiter_hook: WaiterHook | None = None
) -> tuple[str, str | None]:
    return _render(
        service,
        [
            {"version": "1.0", "createSurface": {"surfaceId": "booking", "catalogId": CATALOG_ID}},
            {"version": "1.0", "updateComponents": {"surfaceId": "booking", "components": FORM}},
        ],
        op_id="call_create",
        waiter_hook=waiter_hook,
    )


def _update_form(service: A2uiService, op_id: str = "call_update") -> None:
    _render(
        service,
        [
            {
                "version": "1.0",
                "updateDataModel": {"surfaceId": "booking", "path": "/v", "value": op_id},
            }
        ],
        op_id=op_id,
    )


def _submission(
    action_id: str = "a" * 32, *, revision: int = 1, component: str = "go"
) -> Submission:
    return Submission(
        action_id=action_id,
        revision=revision,
        component_id=component,
        name=component,
        context={},
    )


def _accept(
    actions: A2uiActionStore, instance_id: str, sub: Submission, *, index_revision: int = 1
):
    return actions.accept(
        SESSION, instance_id, sub, "alice@example.com", index_revision=index_revision
    )


def _rejection(call: Any) -> A2uiActionError:
    with pytest.raises(A2uiActionError) as caught:
        call()
    return caught.value


def test_accept_without_a_waiter_delivers_as_a_message(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    result = _accept(actions, instance_id, _submission())
    assert result.receipt == {
        "action_id": "a" * 32,
        "status": "accepted",
        "delivery": "message",
        "action_cursor": 1,
    }
    assert result.retried is False
    assert result.action.delivery == "message"
    assert result.action.claim_expires_at == 1_000 + MESSAGE_LEASE_S
    assert result.action.submitted_by == "alice@example.com"


def test_waiter_is_registered_in_the_staging_transaction(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    assert actions.open_waiter_instance_ids(SESSION) == {instance_id}
    assert actions.claim_for_waiter(SESSION, waiter_id).status == "open"


def test_accept_with_an_open_waiter_claims_it_as_a_tool_result(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    result = _accept(actions, instance_id, _submission())
    assert result.receipt["delivery"] == "tool_result"
    assert result.action.status == "claimed"
    assert result.action.waiter_id == waiter_id
    assert result.action.claim_expires_at == 1_000 + ACCEPT_CLAIM_TTL_S
    assert actions.open_waiter_instance_ids(SESSION) == set()


def test_a_click_before_the_wait_is_collected_and_the_claim_refreshed(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    clock[0] = 1_010
    poll = actions.claim_for_waiter(SESSION, waiter_id)
    assert poll.status == "action" and poll.action is not None
    assert poll.action.action_id == "a" * 32
    assert poll.action.claim_expires_at == 1_010 + COLLECTED_CLAIM_TTL_S
    # A lost /wait response is retried; the same action comes back.
    again = actions.claim_for_waiter(SESSION, waiter_id)
    assert again.action is not None and again.action.action_id == "a" * 32


def test_an_expired_waiter_does_not_claim(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=30)
    instance_id, _ = _create_form(service, hook)
    clock[0] = 1_031
    assert _accept(actions, instance_id, _submission()).receipt["delivery"] == "message"
    assert actions.open_waiter_instance_ids(SESSION) == set()


def test_an_exact_retry_returns_the_original_receipt_after_the_revision_advanced(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    first = _accept(actions, instance_id, _submission())
    _update_form(service)
    again = _accept(actions, instance_id, _submission(), index_revision=2)
    assert again.retried is True
    assert again.receipt == first.receipt


def test_a_retry_runs_before_validation(service: A2uiService, actions: A2uiActionStore) -> None:
    instance_id, _ = _create_form(service)
    first = _accept(actions, instance_id, _submission())

    def reject() -> None:
        raise A2uiActionError(422, "UNDECLARED_ACTION", "gone")

    again = actions.accept(
        SESSION, instance_id, _submission(), "alice@example.com", index_revision=1, validate=reject
    )
    assert again.receipt == first.receipt


def test_a_rejected_validation_writes_nothing(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)

    def reject() -> None:
        raise A2uiActionError(422, "CONTEXT_MISMATCH", "extra key")

    error = _rejection(
        lambda: actions.accept(
            SESSION, instance_id, _submission(), "a@example.com", index_revision=1, validate=reject
        )
    )
    assert error.code == "CONTEXT_MISMATCH"
    assert actions.action_states(SESSION, {instance_id: 1}) == {instance_id: (0, [])}


def test_a_second_accept_on_the_same_button_is_consumed(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    _accept(actions, instance_id, _submission("a" * 32))
    error = _rejection(lambda: _accept(actions, instance_id, _submission("b" * 32)))
    assert (error.status, error.code) == (409, "CONSUMED")
    assert error.details == {"revision": 1, "action_cursor": 1}
    # Another button on the same revision is still live.
    assert (
        _accept(actions, instance_id, _submission("c" * 32, component="other")).receipt[
            "action_cursor"
        ]
        == 2
    )


def test_a_new_revision_enables_the_button_again(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    _accept(actions, instance_id, _submission("a" * 32))
    assert actions.action_states(SESSION, {instance_id: 1}) == {instance_id: (1, ["go"])}
    _update_form(service)
    assert actions.action_states(SESSION, {instance_id: 2}) == {instance_id: (1, [])}
    result = _accept(actions, instance_id, _submission("b" * 32, revision=2), index_revision=2)
    assert result.receipt["action_cursor"] == 2


def test_a_stale_revision_is_rejected(service: A2uiService, actions: A2uiActionStore) -> None:
    instance_id, _ = _create_form(service)
    _update_form(service)
    error = _rejection(lambda: _accept(actions, instance_id, _submission(), index_revision=2))
    assert (error.status, error.code) == (409, "STALE_REVISION")
    assert error.details == {"revision": 2, "action_cursor": 0}


def test_an_outdated_index_is_reported_for_the_caller_to_reload(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    _update_form(service)
    with pytest.raises(IndexOutdatedError):
        _accept(actions, instance_id, _submission(revision=2), index_revision=1)


def test_a_closed_surface_is_rejected(service: A2uiService, actions: A2uiActionStore) -> None:
    instance_id, _ = _create_form(service)
    asyncio.run(
        service.close_surface(session_id=SESSION, surface_id="booking", op_id="call_close")
    )
    error = _rejection(
        lambda: _accept(actions, instance_id, _submission(revision=2), index_revision=2)
    )
    assert (error.status, error.code) == (409, "CLOSED")


def test_an_unknown_instance_is_not_found(actions: A2uiActionStore, service: A2uiService) -> None:
    del service
    error = _rejection(lambda: _accept(actions, "f" * 32, _submission()))
    assert error.status == 404


def test_a_context_too_large_to_store_is_rejected(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    noise = "".join(random.Random(7).choices(string.ascii_letters + string.digits, k=30_000))
    sub = Submission(
        action_id="a" * 32, revision=1, component_id="go", name="go", context={"n": noise}
    )
    error = _rejection(lambda: _accept(actions, instance_id, sub))
    assert (error.status, error.code) == (413, "PAYLOAD_TOO_LARGE")


def test_close_waiter_on_an_open_waiter_closes_it(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    assert actions.close_waiter(SESSION, waiter_id) is None
    assert actions.claim_for_waiter(SESSION, waiter_id).status == "closed"
    assert _accept(actions, instance_id, _submission()).receipt["delivery"] == "message"


def test_close_waiter_after_a_claim_redelivers_the_action_as_a_message(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    action = actions.close_waiter(SESSION, waiter_id)
    assert action is not None
    assert (action.action_id, action.delivery, action.may_duplicate) == (
        "a" * 32,
        "message",
        False,
    )
    assert action.claim_expires_at == 1_000 + MESSAGE_LEASE_S
    assert actions.claim_for_waiter(SESSION, waiter_id).status == "closed"
    # The surface stays consumed on every client.
    assert actions.action_states(SESSION, {instance_id: 1}) == {instance_id: (1, ["go"])}
    assert actions.close_waiter(SESSION, waiter_id) is None


def test_close_waiter_keeping_the_claim_returns_the_tool_result(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    action = actions.close_waiter(SESSION, waiter_id, keep_claim=True)
    assert action is not None and action.delivery == "tool_result"
    assert actions.claim_for_waiter(SESSION, waiter_id).status == "action"


def test_only_the_collectors_acknowledgement_delivers_a_tool_result(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    accepted = _accept(actions, instance_id, _submission()).action
    collected = actions.claim_for_waiter(SESSION, waiter_id).action
    assert collected is not None

    # The accept's claim passed to the collector.
    assert actions.acknowledge(SESSION, waiter_id, lease=accepted.lease) is False
    assert actions.acknowledge(SESSION, waiter_id, lease=collected.lease) is True
    delivered = actions.get_action(SESSION, "a" * 32)
    assert delivered is not None
    assert (delivered.status, delivered.delivery) == ("delivered", "tool_result")
    assert actions.claim_due_actions(10_000) == []
    assert actions.acknowledge(SESSION, waiter_id, lease=collected.lease) is False


def test_a_release_takes_back_only_the_acknowledgement_it_names(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    collected = actions.claim_for_waiter(SESSION, waiter_id).action
    assert collected is not None
    assert actions.acknowledge(SESSION, waiter_id, lease=collected.lease)

    # A release that names no ack, or another lease, leaves the delivery.
    assert actions.close_waiter(SESSION, waiter_id) is None
    assert actions.close_waiter(SESSION, waiter_id, acknowledged_lease=collected.lease - 1) is None
    taken_back = actions.close_waiter(SESSION, waiter_id, acknowledged_lease=collected.lease)

    assert taken_back is not None
    assert (taken_back.status, taken_back.delivery, taken_back.may_duplicate) == (
        "claimed",
        "message",
        True,
    )
    assert taken_back.delivered_at is None and taken_back.lease > collected.lease
    # The message delivery that follows can't be taken back or acknowledged away.
    assert actions.mark_delivered(SESSION, "a" * 32, "message", lease=taken_back.lease)
    assert actions.close_waiter(SESSION, waiter_id, acknowledged_lease=collected.lease) is None
    assert actions.acknowledge(SESSION, waiter_id, lease=collected.lease) is False
    delivered = actions.get_action(SESSION, "a" * 32)
    assert delivered is not None
    assert (delivered.status, delivered.delivery) == ("delivered", "message")


def test_a_stopped_turn_closes_only_the_open_waiters(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    claimed_instance, claimed_waiter = _create_form(service, hook)
    _accept(actions, claimed_instance, _submission())
    _, open_waiter = _render(
        service,
        [
            {"version": "1.0", "createSurface": {"surfaceId": "other", "catalogId": CATALOG_ID}},
            {"version": "1.0", "updateComponents": {"surfaceId": "other", "components": FORM}},
        ],
        op_id="call_other",
        waiter_hook=hook,
    )
    assert claimed_waiter is not None and open_waiter is not None

    assert actions.close_open_waiters(SESSION) == [open_waiter]
    assert actions.waiter_status(SESSION, open_waiter) == "closed"
    # A claimed one stays with its delivery: its action may already be on the way.
    assert actions.waiter_status(SESSION, claimed_waiter) == "claimed"
    assert actions.close_open_waiters(SESSION) == []


def test_a_released_waiters_action_is_not_acknowledged_as_a_tool_result(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    released = actions.close_waiter(SESSION, waiter_id)
    assert released is not None and released.delivery == "message"

    assert actions.acknowledge(SESSION, waiter_id, lease=released.lease) is False
    held = actions.get_action(SESSION, "a" * 32)
    assert held is not None and held.status == "claimed"
    assert actions.acknowledge(SESSION, "f" * 32, lease=released.lease) is False


def test_due_actions_honor_claim_expiry_and_are_leased(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, _ = _create_form(service, hook)
    _accept(actions, instance_id, _submission("a" * 32))
    _accept(actions, instance_id, _submission("b" * 32, component="other"))
    tool_due = 1_000 + ACCEPT_CLAIM_TTL_S
    assert actions.claim_due_actions(tool_due - 1) == []
    [due] = actions.claim_due_actions(tool_due)
    assert (due.action_id, due.delivery, due.status) == ("a" * 32, "tool_result", "claimed")
    assert due.workspace_id == 0 and due.session_id == SESSION
    # A claimed row is leased, so a second sweep doesn't take it again at once.
    assert actions.claim_due_actions(tool_due) == []
    message_due = 1_000 + MESSAGE_LEASE_S
    assert {
        row.action_id for row in actions.claim_due_actions(max(tool_due, message_due) + 60)
    } == {
        "a" * 32,
        "b" * 32,
    }


def test_delivered_actions_are_never_due(service: A2uiService, actions: A2uiActionStore) -> None:
    instance_id, _ = _create_form(service)
    lease = _accept(actions, instance_id, _submission()).action.lease
    assert actions.mark_delivered(SESSION, "a" * 32, "message", lease=lease) is True
    assert actions.claim_due_actions(10_000) == []
    assert actions.mark_delivered(SESSION, "a" * 32, "message", lease=lease) is False


def test_redeliver_as_message_converts_an_expired_tool_claim(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    clock[0] = 1_100
    [leased] = actions.claim_due_actions(clock[0])
    action = actions.redeliver_as_message(
        SESSION, "a" * 32, may_duplicate=True, lease=leased.lease
    )
    assert action is not None
    assert (action.delivery, action.may_duplicate) == ("message", True)
    assert actions.claim_for_waiter(SESSION, waiter_id).status == "closed"
    actions.mark_delivered(SESSION, "a" * 32, "message", lease=action.lease)
    assert (
        actions.redeliver_as_message(SESSION, "a" * 32, may_duplicate=True, lease=action.lease)
        is None
    )


def test_actions_on_a_display_only_surface_are_forbidden(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    accepted, _ = asyncio.run(
        service.accept_render(
            session_id=SESSION,
            messages=[
                {
                    "version": "1.0",
                    "createSurface": {"surfaceId": "mcp:server:card", "catalogId": CATALOG_ID},
                },
                {
                    "version": "1.0",
                    "updateComponents": {"surfaceId": "mcp:server:card", "components": FORM},
                },
            ],
            op_id="call_mcp",
            producer=Producer(kind="mcp", name="server"),
            owner_invocation_id=None,
        )
    )
    error = _rejection(lambda: _accept(actions, accepted[0].instance_id, _submission()))
    assert error.status == 403


def test_concurrent_accepts_on_one_button_have_one_winner(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def submit(action_id: str) -> None:
        barrier.wait()
        try:
            _accept(actions, instance_id, _submission(action_id))
            outcomes.append("accepted")
        except A2uiActionError as error:
            outcomes.append(error.code)

    threads = [threading.Thread(target=submit, args=(letter * 32,)) for letter in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["CONSUMED", "accepted"]
    assert actions.action_states(SESSION, {instance_id: 1}) == {instance_id: (1, ["go"])}


def test_accept_keeps_the_field_labels_for_every_redelivery(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    result = actions.accept(
        SESSION,
        instance_id,
        _submission(),
        "alice@example.com",
        index_revision=1,
        field_labels={"name": "Name"},
    )
    assert result.action.field_labels == {"name": "Name"}
    stored = actions.get_action(SESSION, "a" * 32)
    assert stored is not None and stored.field_labels == {"name": "Name"}
    assert actions.get_action(SESSION, "b" * 32) is None


def test_field_labels_too_large_to_store_are_trimmed(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    rng = random.Random(3)
    labels = {
        f"field{index:02d}": "".join(rng.choices(string.ascii_letters, k=600))
        for index in range(40)
    }
    result = actions.accept(
        SESSION, instance_id, _submission(), None, index_revision=1, field_labels=labels
    )
    kept = result.action.field_labels
    assert 0 < len(kept) < len(labels)
    assert list(kept) == list(labels)[: len(kept)]


def test_redelivery_skips_an_action_another_deliverer_is_posting(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    accepted = _accept(actions, instance_id, _submission()).action
    # The interrupted runner's release hands the claim to message delivery first.
    assert actions.close_waiter(SESSION, waiter_id) is not None

    assert (
        actions.redeliver_as_message(SESSION, "a" * 32, may_duplicate=True, lease=accepted.lease)
        is None
    )
    held = actions.get_action(SESSION, "a" * 32)
    assert held is not None and held.may_duplicate is False


def test_a_failed_delivery_is_retried_soon(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    instance_id, _ = _create_form(service)
    lease = _accept(actions, instance_id, _submission()).action.lease
    clock[0] = 1_005

    actions.defer_delivery(SESSION, "a" * 32, lease=lease)

    deferred = actions.get_action(SESSION, "a" * 32)
    assert deferred is not None and deferred.claim_expires_at == 1_005 + DELIVERY_RETRY_S
    assert DELIVERY_RETRY_S < MESSAGE_LEASE_S
    actions.mark_delivered(SESSION, "a" * 32, "message", lease=deferred.lease)
    delivered = actions.get_action(SESSION, "a" * 32)
    assert delivered is not None and delivered.claim_expires_at is None
    # Not even the latest lease defers a delivered action.
    assert actions.defer_delivery(SESSION, "a" * 32, lease=delivered.lease) is None


def test_failed_deliveries_back_off_exponentially_per_action(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    instance_id, _ = _create_form(service)
    lease = _accept(actions, instance_id, _submission("a" * 32)).action.lease
    other_lease = _accept(
        actions, instance_id, _submission("b" * 32, component="other")
    ).action.lease

    delays = []
    for _ in range(9):
        assert actions.defer_delivery(SESSION, "a" * 32, lease=lease) == "accepted"
        row = actions.get_action(SESSION, "a" * 32)
        assert row is not None and row.claim_expires_at is not None
        lease = row.lease
        delays.append(row.claim_expires_at - 1_000)
    actions.defer_delivery(SESSION, "b" * 32, lease=other_lease)
    other = actions.get_action(SESSION, "b" * 32)

    assert delays == [30, 60, 120, 240, 480, 960, 1_800, 1_800, 1_800]
    # Each action backs off on its own failures.
    assert other is not None and other.claim_expires_at == 1_000 + DELIVERY_RETRY_S


def test_a_due_action_is_leased_from_the_clock_at_its_claim(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    instance_id, _ = _create_form(service)
    _accept(actions, instance_id, _submission())
    # The sweep that found it due started long before it claims it.
    clock[0] = 5_000

    [due] = actions.claim_due_actions(1_000 + MESSAGE_LEASE_S)

    stored = actions.get_action(SESSION, "a" * 32)
    assert due.claim_expires_at == 5_000 + MESSAGE_LEASE_S
    assert stored is not None and stored.claim_expires_at == due.claim_expires_at


def test_only_the_lease_holder_completes_a_delivery(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    instance_id, _ = _create_form(service)
    first = _accept(actions, instance_id, _submission()).action
    # The first deliverer stalls past its lease, and a sweep takes the action over.
    clock[0] = 1_000 + MESSAGE_LEASE_S
    [second] = actions.claim_due_actions(clock[0])

    assert actions.defer_delivery(SESSION, "a" * 32, lease=first.lease) is None
    assert actions.mark_delivered(SESSION, "a" * 32, "message", lease=first.lease) is False
    held = actions.get_action(SESSION, "a" * 32)
    assert held is not None and held.status != "delivered"
    assert held.claim_expires_at == second.claim_expires_at
    assert actions.mark_delivered(SESSION, "a" * 32, "message", lease=second.lease) is True
    delivered = actions.get_action(SESSION, "a" * 32)
    assert delivered is not None and delivered.status == "delivered"


@pytest.mark.parametrize(
    "change",
    [
        {"component_id": "other", "name": "other"},
        {"context": {"note": "changed"}},
        {"submitted_by": "bob@example.com"},
    ],
    ids=["another-button", "other-context", "another-user"],
)
def test_reusing_an_action_id_for_a_different_action_is_refused(
    service: A2uiService, actions: A2uiActionStore, change: dict[str, Any]
) -> None:
    instance_id, _ = _create_form(service)
    first = _accept(actions, instance_id, _submission())
    submitted_by = change.pop("submitted_by", "alice@example.com")
    reused = Submission(**{**vars(_submission()), **change})

    error = _rejection(
        lambda: actions.accept(SESSION, instance_id, reused, submitted_by, index_revision=1)
    )

    assert (error.status, error.code) == (409, "ACTION_ID_REUSED")
    assert error.to_dict()["action_cursor"] == 1
    # The exact retry still gets the original receipt.
    assert _accept(actions, instance_id, _submission()).receipt == first.receipt


def test_recovery_leaves_a_claim_the_runner_collected_after_the_sweep_leased_it(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    clock[0] = 1_000 + ACCEPT_CLAIM_TTL_S
    [leased] = actions.claim_due_actions(clock[0])
    # While the sweep scans the transcript, the runner collects the action.
    assert actions.claim_for_waiter(SESSION, waiter_id).status == "action"

    converted = actions.redeliver_as_message(
        SESSION, "a" * 32, may_duplicate=True, lease=leased.lease
    )

    assert converted is None
    held = actions.get_action(SESSION, "a" * 32)
    assert held is not None and held.delivery == "tool_result"
    assert actions.claim_for_waiter(SESSION, waiter_id).status == "action"


def test_the_oldest_covering_waiter_claims_an_action_ahead_of_newer_ones(
    service: A2uiService, actions: A2uiActionStore
) -> None:
    from omnigent.db.db_models import SqlA2uiWaiter
    from omnigent_a2ui.stores.action_store import _MAX_OPEN_WAITERS

    instance_id, _ = _create_form(service)

    def waiter(waiter_id: str, created_at: int) -> SqlA2uiWaiter:
        return SqlA2uiWaiter(
            workspace_id=0,
            conversation_id=SESSION,
            waiter_id=waiter_id,
            instance_ids=[instance_id],
            status=1,
            action_id=None,
            expires_at=10_000,
            created_at=created_at,
        )

    with actions._session_immediate("test_setup") as session:
        # A full session of covering waiters; the oldest sorts last by id.
        session.add(waiter("f" * 32, 900))
        session.add_all(waiter(f"{index:032x}", 950) for index in range(_MAX_OPEN_WAITERS - 1))

    accepted = _accept(actions, instance_id, _submission())

    assert (accepted.action.delivery, accepted.action.waiter_id) == ("tool_result", "f" * 32)


def test_a_release_in_the_sweeps_second_takes_the_lease_from_the_sweep(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)
    instance_id, waiter_id = _create_form(service, hook)
    assert waiter_id is not None
    _accept(actions, instance_id, _submission())
    clock[0] = 1_000 + ACCEPT_CLAIM_TTL_S
    [swept] = actions.claim_due_actions(clock[0])
    # In the same second, the interrupted runner's release hands it to message delivery.
    released = actions.close_waiter(SESSION, waiter_id)
    assert released is not None

    # Exactly one of them may post it: the release, which took it last.
    assert (
        actions.redeliver_as_message(SESSION, "a" * 32, may_duplicate=True, lease=swept.lease)
        is None
    )
    assert actions.mark_delivered(SESSION, "a" * 32, "message", lease=swept.lease) is False
    assert actions.mark_delivered(SESSION, "a" * 32, "message", lease=released.lease)


def test_a_wait_past_the_open_waiter_cap_is_refused_so_none_is_missed(
    service: A2uiService, actions: A2uiActionStore, clock: list[int]
) -> None:
    """Every open waiter stays inside the bounded lookup, so a click finds its own."""
    from omnigent.db.db_models import SqlA2uiWaiter
    from omnigent_a2ui.protocol import LIMIT_EXCEEDED, A2uiValidationError
    from omnigent_a2ui.stores.action_store import _MAX_OPEN_WAITERS

    with actions._session_immediate("test_setup") as session:
        session.add_all(
            SqlA2uiWaiter(
                workspace_id=0,
                conversation_id=SESSION,
                waiter_id=f"{index:032x}",
                instance_ids=["e" * 32],
                status=1,
                action_id=None,
                # The first expires now; the others stay open.
                expires_at=1_000 if index == 0 else 10_000,
                created_at=900,
            )
            for index in range(_MAX_OPEN_WAITERS + 1)
        )
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)

    with pytest.raises(A2uiValidationError) as refused:
        _create_form(service, hook)
    assert refused.value.code == LIMIT_EXCEEDED
    assert actions.open_waiter_instance_ids(SESSION) == {"e" * 32}
    # One more closes, and a wait=true render fits again.
    actions.close_waiter(SESSION, f"{1:032x}")
    instance_id, waiter_id = _create_form(service, hook)
    accepted = _accept(actions, instance_id, _submission())
    assert (accepted.action.delivery, accepted.action.waiter_id) == ("tool_result", waiter_id)


def test_an_accept_that_collides_with_a_concurrent_insert_answers_as_its_retry(
    service: A2uiService, actions: A2uiActionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accepts of one action_id on two surfaces lock different rows, so on PostgreSQL or
    MySQL both can miss each other's row and the second insert collides. (Accepts on one
    surface serialize on its row.)"""
    first_instance, _ = _create_form(service)
    second_instance, _ = _render(
        service,
        [
            {"version": "1.0", "createSurface": {"surfaceId": "other", "catalogId": CATALOG_ID}},
            {"version": "1.0", "updateComponents": {"surfaceId": "other", "components": FORM}},
        ],
        op_id="call_other",
    )
    _accept(actions, first_instance, _submission())
    lookup = A2uiActionStore._existing_action
    missed: list[str] = []

    def miss_once(session: Any, session_id: str, action_id: str) -> Any:
        # The concurrent accept commits after this one looked.
        if not missed:
            missed.append(action_id)
            return None
        return lookup(session, session_id, action_id)

    monkeypatch.setattr(A2uiActionStore, "_existing_action", staticmethod(miss_once))

    error = _rejection(lambda: _accept(actions, second_instance, _submission()))

    # The retried accept reads the winner's row and answers as any reuse does.
    assert (error.status, error.code) == (409, "ACTION_ID_REUSED")
    assert missed == ["a" * 32]


def test_a_wait_renders_reachability_check_runs_off_the_event_loop(
    service: A2uiService, actions: A2uiActionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building a batch's component index is linear but not free; it stays off the loop."""
    import threading

    built_on: list[threading.Thread] = []
    build = service_module.build_component_index

    def recording_build(state: Any) -> Any:
        built_on.append(threading.current_thread())
        return build(state)

    monkeypatch.setattr(service_module, "build_component_index", recording_build)
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300)

    _create_form(service, hook)

    assert built_on and threading.main_thread() not in built_on
