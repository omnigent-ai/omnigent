"""Counting what waits for a session, by class, across its saved queue and pending index."""

import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from omnigent.runtime import pending_inputs
from omnigent.server import session_queue_limits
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


def test_messages_a_runner_buffered_count_toward_the_caps(monkeypatch) -> None:
    from omnigent.server import session_queue_stats
    from omnigent.server.routes._sessions import orchestration

    session_id = uuid4().hex
    conv = SimpleNamespace(id=session_id, labels={}, title="Worker")

    class Buffered:
        def json(self) -> dict[str, str]:
            return {"status": "buffered"}

    monkeypatch.setattr(orchestration, "_native_coding_agent_for_session", lambda _conv: None)

    def note(input_class: str | None) -> None:
        token = session_queue_limits.sending_class.set(input_class)
        try:
            orchestration._note_runner_buffered(session_id, conv, Buffered(), "ann")  # type: ignore[arg-type]
        finally:
            session_queue_limits.sending_class.reset(token)

    try:
        # An automatic delivery runs outside the events route and sets no class.
        note(None)
        assert session_queue_stats.buffered(session_id) == []
        note("person")
        note("peer")
        waiting = count_waiting(conv, None)  # type: ignore[arg-type]
        assert (waiting.person_by_sender, waiting.peer) == ({"ann": 1}, 1)
        # A native session's waiting messages are counted through the pending index instead.
        monkeypatch.setattr(
            orchestration, "_native_coding_agent_for_session", lambda _conv: object()
        )
        note("person")
        assert len(session_queue_stats.buffered(session_id)) == 2
    finally:
        session_queue_stats.forget(session_id)


class _SavedQueue:
    """A conversation store holding only a session's saved inputs."""

    def __init__(self, saved: list[SimpleNamespace] | None = None) -> None:
        self.saved = saved
        self.reads = 0

    def list_pending_inputs(self, _session_id: str) -> list[SimpleNamespace]:
        self.reads += 1
        assert self.saved is not None, "a calm session's queue must not be read"
        return self.saved


def _saved(sender: str, age_s: float) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4().hex,
        status="incomplete",
        created_by=sender,
        created_at=time.time() - age_s,
        data=None,
    )


@pytest.fixture
def queued_session():
    from omnigent.server import session_queue_stats
    from omnigent.server.startup_inputs import STARTUP_LABEL

    conv = SimpleNamespace(id=uuid4().hex, labels={STARTUP_LABEL: "ready"}, title="Lead")
    yield conv
    session_queue_stats.forget(conv.id)
    pending_inputs.reset_for_tests()


async def test_a_calm_session_gets_no_line_and_its_queue_is_not_read(queued_session) -> None:
    from omnigent.server import session_queue_stats

    session_queue_stats.record_status(queued_session.id, "running", now=time.time() - 20)
    session_queue_stats.record_queue_depth(queued_session.id, 3)
    store = _SavedQueue()
    note = await session_queue_limits.delivery_note(store, queued_session, delivering=None)
    assert note is None
    assert store.reads == 0


async def test_a_busy_session_hears_what_waits_besides_the_message_it_takes(
    queued_session,
) -> None:
    from omnigent.server import session_queue_stats

    session_queue_stats.record_status(queued_session.id, "running", now=time.time() - 240)
    delivering, *others = [_saved("ann", 30), _saved("bo", 130), _saved("ann", 20)]
    store = _SavedQueue([delivering, *others])
    note = await session_queue_limits.delivery_note(
        store,
        queued_session,
        delivering=pending_inputs.make_pending_id(queued_session.id, delivering.id),
    )
    assert note == (
        "Queue: 2 waiting, the oldest for 2 min. You've been busy 80% of the last 5 minutes."
    )


async def test_an_overloaded_session_hears_it_is_behind_and_which_cap_it_hit(
    queued_session,
) -> None:
    from omnigent.server import session_queue_stats

    now = time.time()
    session_queue_stats.record_status(queued_session.id, "running", now=now - 280)
    session_queue_stats.record_queue_depth(queued_session.id, 11, now=now - 200)
    # Ann's tenth message, the cap, is the one being handed over: it still counts.
    saved = [_saved("ann", 250 - index) for index in range(10)]
    note = await session_queue_limits.delivery_note(
        _SavedQueue(saved),
        queued_session,
        delivering=pending_inputs.make_pending_id(queued_session.id, saved[0].id),
    )
    assert note == (
        "You're falling behind: 9 waiting, the oldest for 4 min, and messages have waited "
        'while you worked for 3 of the last 5 minutes. See "When you fall behind" in your '
        "instructions. One person's messages are at the limit (10 of 10). "
        "Their new ones are refused until you catch up."
    )


async def test_a_full_queue_is_named_even_before_the_session_counts_as_behind(
    queued_session,
) -> None:
    from omnigent.server import session_queue_stats

    session_queue_stats.record_status(queued_session.id, "running", now=time.time() - 5)
    session_queue_stats.record_queue_depth(queued_session.id, 20)
    saved = [_saved(f"person-{index % 4}", 4) for index in range(20)]
    note = await session_queue_limits.delivery_note(
        _SavedQueue(saved),
        queued_session,
        delivering=pending_inputs.make_pending_id(queued_session.id, saved[0].id),
    )
    assert note == (
        "Messages from people are at the limit (20 of 20). "
        "New ones are refused until you catch up."
    )
