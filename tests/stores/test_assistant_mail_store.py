"""Tests for :class:`AssistantMailStore` against a migrated SQLite database."""

from __future__ import annotations

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.entities.assistant_mail import (
    LOOP_GUARD_SENDS,
    SENDER_MESSAGES_PER_HOUR,
    LoopGuardError,
    MailSender,
    UnknownThreadError,
)
from omnigent.stores.assistant_mail_store import MESSAGE_DEBOUNCE_SECONDS, AssistantMailStore

_OWNER = "alice@example.com"
_LEAD = "1" * 32
_ROLE = "2" * 32


class _Clock:
    def __init__(self, now: int = 1_000_000) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


@pytest.fixture()
def clock() -> _Clock:
    return _Clock()


@pytest.fixture()
def store(db_uri: str, clock: _Clock) -> AssistantMailStore:
    return AssistantMailStore(db_uri, clock=clock)


def _from(session_id: str = _LEAD, name: str = "Lead") -> MailSender:
    return MailSender(session_id=session_id, name=name, project_id="p" * 32)


def test_reads_return_rows_in_seq_order_and_stamp_them_read(
    store: AssistantMailStore, clock: _Clock
) -> None:
    first = store.append_inbound(_OWNER, _from(), "one")
    store.append_inbound(_OWNER, _from(_ROLE, "Reviewer"), "two")
    store.append_notice(_OWNER, reason="refused", text="three", dedupe_key="refused:1")

    clock.now += 5
    read = store.read(_OWNER)

    assert [row.text for row in read.mail] == ["one", "two", "three"]
    assert [row.seq for row in read.mail] == [first.seq, first.seq + 1, first.seq + 2]
    assert all(row.read_at == clock.now for row in read.mail)
    assert read.next_since == first.seq + 2 and not read.more
    # Unread mail was all taken; a re-read from a cursor still returns it.
    assert store.read(_OWNER).mail == []
    assert [row.text for row in store.read(_OWNER, since=first.seq).mail] == ["two", "three"]


def test_owners_and_workspaces_have_separate_mailboxes(store: AssistantMailStore) -> None:
    store.append_inbound(_OWNER, _from(), "for alice")
    store.append_inbound("bob@example.com", _from(), "for bob")
    with workspace_scope(7):
        store.append_inbound(_OWNER, _from(), "for alice elsewhere")
        assert [row.text for row in store.read(_OWNER).mail] == ["for alice elsewhere"]
    assert [row.text for row in store.read(_OWNER).mail] == ["for alice"]
    # Owner ids compare exactly.
    assert store.read(_OWNER.upper()).mail == []


def test_a_notice_is_written_once_per_dedupe_key(store: AssistantMailStore) -> None:
    first = store.append_notice(_OWNER, reason="undelivered", text="a", dedupe_key="k")
    again = store.append_notice(_OWNER, reason="undelivered", text="b", dedupe_key="k")

    assert again.deduplicated and again.seq == first.seq
    assert [row.text for row in store.read(_OWNER).mail] == ["a"]


def test_a_burst_from_one_sender_is_held_past_the_hourly_limit(
    store: AssistantMailStore, clock: _Clock
) -> None:
    results = [
        store.append_inbound(_OWNER, _from(), f"m{i}") for i in range(SENDER_MESSAGES_PER_HOUR + 2)
    ]
    other = store.append_inbound(_OWNER, _from(_ROLE), "from someone else")

    assert [result.held for result in results[-3:]] == [False, True, True]
    assert not other.held
    read = store.read(_OWNER)
    assert len(read.mail) == SENDER_MESSAGES_PER_HOUR + 1
    assert len(read.held) == 1
    summary = read.held[0]
    assert (summary.sender.session_id, summary.count) == (_LEAD, 2)
    assert (summary.first_seq, summary.last_seq) == (results[-2].seq, results[-1].seq)

    # An hour later the sender's window has emptied.
    clock.now += 3601
    assert not store.append_inbound(_OWNER, _from(), "later").held


def test_a_reply_joins_the_send_thread_and_closes_its_deadline(
    store: AssistantMailStore, clock: _Clock
) -> None:
    send = store.record_send(
        _OWNER,
        target_session_id=_LEAD,
        text="Can you check the build?",
        person_spoke_at=None,
        expects_reply=True,
        reply_within=3600,
    )
    assert send.kind == "sent" and send.reply_by == clock.now + 3600
    assert store.overdue_replies(clock.now + 3600)

    clock.now += 10
    reply = store.append_inbound(_OWNER, _from(), "It's green.")

    assert reply.thread_id == send.thread_id
    assert store.get(_OWNER, send.seq).replied_at == clock.now  # type: ignore[union-attr]
    assert store.overdue_replies(clock.now + 7200) == []
    assert [row.seq for row in store.thread(_OWNER, send.thread_id)] == [send.seq, reply.seq]
    # Another sender's message starts its own thread.
    assert store.append_inbound(_OWNER, _from(_ROLE), "hi").thread_id != send.thread_id


def test_sends_are_never_unread_and_never_ring(store: AssistantMailStore) -> None:
    store.record_send(_OWNER, target_session_id=_LEAD, text="hello", person_spoke_at=None)
    assert store.read(_OWNER).mail == []
    assert store.doorbell(_OWNER).ring_due_at is None  # type: ignore[union-attr]


def test_the_loop_guard_counts_sends_since_the_person_last_spoke(
    store: AssistantMailStore, clock: _Clock
) -> None:
    for _ in range(LOOP_GUARD_SENDS):
        store.record_send(_OWNER, target_session_id=_LEAD, text="x", person_spoke_at=None)
        clock.now += 1
    with pytest.raises(LoopGuardError):
        store.record_send(_OWNER, target_session_id=_LEAD, text="x", person_spoke_at=None)
    # Other sessions are counted separately.
    store.record_send(_OWNER, target_session_id=_ROLE, text="x", person_spoke_at=None)
    # Once the person speaks, the count starts again.
    store.record_send(_OWNER, target_session_id=_LEAD, text="x", person_spoke_at=clock.now - 1)


def test_a_send_can_only_answer_a_thread_the_mailbox_has(store: AssistantMailStore) -> None:
    inbound = store.append_inbound(_OWNER, _from(), "question")
    send = store.record_send(
        _OWNER,
        target_session_id=_LEAD,
        text="answer",
        person_spoke_at=None,
        thread_id=inbound.thread_id,
    )
    assert send.thread_id == inbound.thread_id
    with pytest.raises(UnknownThreadError):
        store.record_send(
            _OWNER, target_session_id=_LEAD, text="x", person_spoke_at=None, thread_id="f" * 32
        )


def test_settling_a_refused_send_closes_its_deadline(store: AssistantMailStore) -> None:
    send = store.record_send(
        _OWNER,
        target_session_id=_LEAD,
        text="x",
        person_spoke_at=None,
        expects_reply=True,
        reply_within=60,
    )
    store.settle_send(_OWNER, send.seq, delivery="refused")
    assert store.get(_OWNER, send.seq).reply_by is not None  # type: ignore[union-attr]
    assert store.overdue_replies(10**10) == []


def test_an_undelivered_notice_joins_the_send_and_is_written_once(
    store: AssistantMailStore,
) -> None:
    send = store.record_send(
        _OWNER,
        target_session_id=_LEAD,
        text="x",
        person_spoke_at=None,
        expects_reply=True,
        reply_within=60,
    )
    store.settle_send(_OWNER, send.seq, delivery="queued", pending_id="pending_" + "a" * 32)

    notice = store.notice_undelivered(
        _OWNER, pending_id="pending_" + "a" * 32, target_session_id=_LEAD, text="lost"
    )
    again = store.notice_undelivered(
        _OWNER, pending_id="pending_" + "a" * 32, target_session_id=_LEAD, text="lost"
    )

    assert notice.thread_id == send.thread_id and again.deduplicated
    assert store.overdue_replies(10**10) == []
    (row,) = store.read(_OWNER).mail
    assert (row.kind, row.reason, row.pending_id) == (
        "notice",
        "undelivered",
        "pending_" + "a" * 32,
    )


def test_an_overdue_reply_gets_one_notice(store: AssistantMailStore, clock: _Clock) -> None:
    send = store.record_send(
        _OWNER,
        target_session_id=_LEAD,
        text="x",
        person_spoke_at=None,
        expects_reply=True,
        reply_within=60,
    )
    clock.now += 61
    (overdue,) = store.overdue_replies(clock.now)

    notice = store.notice_overdue(
        _OWNER,
        overdue.seq,
        observed_due_at=overdue.reply_due_at,
        text_for=lambda sent: f"no reply to {sent.seq}",
    )
    # A second replica that saw the same deadline finds nothing left to do.
    assert (
        store.notice_overdue(
            _OWNER, overdue.seq, observed_due_at=overdue.reply_due_at, text_for=str
        )
        is None
    )
    assert notice is not None and notice.thread_id == send.thread_id
    (row,) = store.read(_OWNER).mail
    assert (row.reason, row.text) == ("no_reply", f"no reply to {send.seq}")


def test_ring_times_debounce_messages_and_ring_notices_at_once(
    store: AssistantMailStore, clock: _Clock
) -> None:
    start = clock.now
    store.append_inbound(_OWNER, _from(), "one")
    assert store.doorbell(_OWNER).ring_due_at == start + MESSAGE_DEBOUNCE_SECONDS  # type: ignore[union-attr]
    clock.now += 30
    # A later message in the burst doesn't push the ring out.
    store.append_inbound(_OWNER, _from(), "two")
    assert store.doorbell(_OWNER).ring_due_at == start + MESSAGE_DEBOUNCE_SECONDS  # type: ignore[union-attr]
    store.append_notice(_OWNER, reason="refused", text="n", dedupe_key="n")
    assert store.doorbell(_OWNER).ring_due_at == clock.now  # type: ignore[union-attr]


def test_scheduled_rows_are_unreadable_until_due(store: AssistantMailStore, clock: _Clock) -> None:
    store.append_scheduled(_OWNER, kind="reminder", text="review", deliver_at=clock.now + 600)
    assert store.doorbell(_OWNER).ring_due_at == clock.now + 600  # type: ignore[union-attr]
    assert store.read(_OWNER).mail == []
    # The early read left the reminder waiting and its ring scheduled.
    assert store.doorbell(_OWNER).ring_due_at == clock.now + 600  # type: ignore[union-attr]
    clock.now += 600
    assert [row.text for row in store.read(_OWNER).mail] == ["review"]


def test_one_claim_wins_and_a_read_resets_the_doorbell(
    store: AssistantMailStore, clock: _Clock
) -> None:
    store.append_notice(_OWNER, reason="refused", text="n", dedupe_key="n")
    (due,) = store.due_mailboxes(clock.now)

    claimed = store.claim_doorbell(_OWNER, observed_due_at=due.ring_due_at, lease_seconds=120)
    assert claimed is not None and claimed.has_due and claimed.claimed_at == clock.now
    # A second replica's claim on the same observation loses.
    assert store.claim_doorbell(_OWNER, observed_due_at=due.ring_due_at, lease_seconds=120) is None
    assert store.due_mailboxes(clock.now) == []

    # Mail arriving while the ring is in flight doesn't start a second ring.
    store.append_notice(_OWNER, reason="refused", text="m", dedupe_key="m")
    assert store.doorbell(_OWNER).ring_due_at == clock.now + 120  # type: ignore[union-attr]

    assert store.release_doorbell(
        _OWNER, claimed_at=clock.now, ring_due_at=clock.now + 600, ring_attempts=1, in_flight=True
    )
    state = store.doorbell(_OWNER)
    assert state is not None and (state.ring_attempts, state.ring_started_at) == (1, clock.now)

    clock.now += 5
    store.read(_OWNER)
    state = store.doorbell(_OWNER)
    assert state is not None
    assert (state.ring_attempts, state.ring_started_at, state.ring_due_at) == (0, None, None)
    # A release from before the read no longer applies.
    assert not store.release_doorbell(_OWNER, claimed_at=clock.now - 5, ring_due_at=1)


def test_unreachable_is_kept_until_a_read_and_new_mail_earns_fresh_rings(
    store: AssistantMailStore, clock: _Clock
) -> None:
    store.append_notice(_OWNER, reason="refused", text="n", dedupe_key="n")
    claimed = store.claim_doorbell(_OWNER, observed_due_at=clock.now, lease_seconds=120)
    assert claimed is not None
    store.release_doorbell(
        _OWNER,
        claimed_at=clock.now,
        ring_due_at=clock.now + 3600,
        ring_attempts=4,
        unreachable=True,
    )
    state = store.doorbell(_OWNER)
    assert state is not None and state.unreachable_at == clock.now

    clock.now += 10
    store.append_notice(_OWNER, reason="refused", text="m", dedupe_key="m")
    state = store.doorbell(_OWNER)
    assert state is not None
    assert (state.ring_attempts, state.ring_due_at) == (0, clock.now)
    assert state.unreachable_at is not None

    store.read(_OWNER)
    assert store.doorbell(_OWNER).unreachable_at is None  # type: ignore[union-attr]


def test_oversized_text_is_shortened_to_fit_its_column(store: AssistantMailStore) -> None:
    import os

    noise = os.urandom(20_000).hex()
    store.append_inbound(_OWNER, _from(), noise)
    (row,) = store.read(_OWNER).mail
    assert 0 < len(row.text) < len(noise) and noise.startswith(row.text)
