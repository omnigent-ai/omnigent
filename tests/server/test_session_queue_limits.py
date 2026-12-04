"""Counting what waits for a session, by class, across its saved queue and pending index."""

from types import SimpleNamespace
from uuid import uuid4

from omnigent.runtime import pending_inputs
from omnigent.server.session_queue_limits import count_waiting


def _text(text: str) -> list[dict[str, str]]:
    return [{"type": "input_text", "text": text}]


def test_each_waiting_message_is_counted_once_by_class() -> None:
    session_id = uuid4().hex
    conv = SimpleNamespace(id=session_id, labels={}, title="Lead")
    saved_id = uuid4().hex
    saved = [
        SimpleNamespace(
            id=saved_id, status="incomplete", created_by="ann", created_at=100, data=None
        ),
        SimpleNamespace(
            id=uuid4().hex, status="failed", created_by="ann", created_at=90, data=None
        ),
    ]
    # The saved input was handed on and is in the pending index too: counted once.
    pending_inputs.record(session_id, _text("saved"), created_by="ann", stable_id=saved_id)
    pending_inputs.record(session_id, _text("typed"), created_by="bo")
    peer = pending_inputs.record(session_id, _text("from a peer"), created_by="ann")
    pending_inputs.note_sender(session_id, peer, uuid4().hex, "ann")
    try:
        waiting = count_waiting(conv, saved)  # type: ignore[arg-type]
    finally:
        pending_inputs.reset_for_tests()
    assert waiting.person_by_sender == {"ann": 1, "bo": 1}
    assert (waiting.person, waiting.peer, waiting.automatic) == (2, 1, 0)
    assert waiting.oldest_at["person"] == 100
