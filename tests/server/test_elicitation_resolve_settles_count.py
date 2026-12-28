"""An answer returns once its pending-count drop is stored for the session and its ancestors."""

from __future__ import annotations

import threading
import time

import httpx
import pytest

from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state

_ELICITATION_ID = "elicit_settle_0123456789abcdef0123456789abcdef"
_REQUEST_EVENT = {
    "type": "response.elicitation_request",
    "elicitation_id": _ELICITATION_ID,
    "params": {"message": "Allow?", "mode": "form", "requestedSchema": {"type": "object"}},
}


@pytest.fixture()
def parked_child(monkeypatch: pytest.MonkeyPatch):
    """A child session with one parked prompt, mirrored into its parent, with the count stored."""
    store = session_live_state.conversation_store()
    assert store is not None, "the app fixture configures the live-state store"
    parent_id = store.create_conversation().id
    child_id = store.create_conversation(parent_conversation_id=parent_id).id
    pending_elicitations.record_publish(child_id, _REQUEST_EVENT)
    pending_elicitations.record_publish(parent_id, _REQUEST_EVENT)
    session_live_state.submit("test barrier", lambda: None).result(timeout=10)
    yield store, parent_id, child_id
    pending_elicitations.reset_for_tests()


def _stored_count(store, conversation_id: str) -> int | None:
    return store.get_session_activity([conversation_id])[conversation_id].pending_elicitation_count


def _slow_count_writes(monkeypatch: pytest.MonkeyPatch, store, delay_s: float) -> None:
    original = store.set_pending_elicitation_count

    def slow(conversation_id: str, count: int) -> None:
        time.sleep(delay_s)
        original(conversation_id, count)

    monkeypatch.setattr(store, "set_pending_elicitation_count", slow)


async def test_resolve_returns_after_the_count_drop_is_stored(
    client: httpx.AsyncClient, parked_child, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, parent_id, child_id = parked_child
    assert _stored_count(store, child_id) == 1
    assert _stored_count(store, parent_id) == 1
    _slow_count_writes(monkeypatch, store, delay_s=0.5)

    response = await client.post(
        f"/v1/sessions/{child_id}/elicitations/{_ELICITATION_ID}/resolve",
        json={"action": "accept"},
    )

    assert response.status_code == 202
    assert _stored_count(store, child_id) == 0
    assert _stored_count(store, parent_id) == 0


async def test_approval_event_returns_after_the_count_drop_is_stored(
    client: httpx.AsyncClient, parked_child, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, parent_id, child_id = parked_child
    _slow_count_writes(monkeypatch, store, delay_s=0.5)

    response = await client.post(
        f"/v1/sessions/{child_id}/events",
        json={
            "type": "approval",
            "data": {"elicitation_id": _ELICITATION_ID, "action": "accept"},
        },
    )

    assert response.status_code == 202
    assert _stored_count(store, child_id) == 0
    assert _stored_count(store, parent_id) == 0


async def test_answer_is_not_held_past_the_settle_timeout(
    client: httpx.AsyncClient, parked_child, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer returns while its count write is still blocked, so no timing bound is needed."""
    store, _parent_id, child_id = parked_child
    monkeypatch.setattr(session_live_state, "_PENDING_COUNT_SETTLE_TIMEOUT_S", 0.05)
    release = threading.Event()
    written = threading.Event()
    original = store.set_pending_elicitation_count

    def blocked(conversation_id: str, count: int) -> None:
        release.wait(timeout=10)
        original(conversation_id, count)
        written.set()

    monkeypatch.setattr(store, "set_pending_elicitation_count", blocked)

    response = await client.post(
        f"/v1/sessions/{child_id}/elicitations/{_ELICITATION_ID}/resolve",
        json={"action": "accept"},
    )

    assert response.status_code == 202
    assert not written.is_set(), "the answer waited for a count write past the settle timeout"
    release.set()
    session_live_state.submit("test barrier", lambda: None).result(timeout=30)
    assert _stored_count(store, child_id) == 0
