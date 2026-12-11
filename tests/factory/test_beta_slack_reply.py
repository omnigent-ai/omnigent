"""Top-level channel and thread reply quotas use real storage and preserve legacy keys."""

from __future__ import annotations

import pytest

from omnigent.factory.beta import kinds, slack_reply
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore
from tests.factory._beta_helpers import FakeClock

pytestmark = pytest.mark.usefixtures("_beta_registry")

CHANNEL, THREAD, DIGEST = "C0123ABC", "1700000000.000100", "a" * 64


@pytest.mark.parametrize("thread_ts", [None, THREAD], ids=["top-level", "thread"])
def test_reply_destinations_have_independent_hourly_limits_and_stable_keys(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, thread_ts: str | None
) -> None:
    """Quota boundaries and persisted fingerprints catch drift hidden by valid new reservations."""
    options = {} if thread_ts is None else {"thread_ts": thread_ts}
    reserved_at = int(clock.now)
    for number in range(10):
        assert slack_reply.reserve_reply(
            store, project, f"reply-{number}", DIGEST, CHANNEL, **options
        ) == slack_reply.ReplyReservation("reserved")
        clock.now += 1
    destination = kinds.SLACK_TOP_LEVEL if thread_ts is None else thread_ts
    prefix = f"h{int(clock.now) // 3600:07d}:"
    marker = f"{prefix}{CHANNEL}:{destination}:reply-0"
    marker_doc = store.get_doc(project, "slack_msg", marker)
    assert marker_doc is not None and marker_doc.key.encode() == marker.encode()
    record = store.get_doc(project, "slack_msg", "r:reply-0")
    assert record is not None and record.payload == {
        "v": 1,
        "digest": DIGEST,
        "channel_id": CHANNEL,
        "thread_ts": destination,
        "status": "pending",
        "reserved_at": reserved_at,
    }
    if thread_ts is not None:
        assert marker.encode() == b"h0500000:C0123ABC:1700000000.000100:reply-0"
    else:
        assert not kinds.key_format(kinds.SLACK_TS).matches(destination)
        assert not kinds.DOC_KINDS["slack_thread"].key.matches(f"{'a' * 32}:{destination}")
        with pytest.raises(BetaStoreError):
            slack_reply.reserve_reply(store, project, "invalid", DIGEST, CHANNEL, destination)
    assert slack_reply.reserve_reply(
        store, project, "reply-0", DIGEST, CHANNEL, thread_ts
    ) == slack_reply.ReplyReservation("in_progress")
    assert slack_reply.reserve_reply(
        store, project, "eleventh", DIGEST, CHANNEL, thread_ts
    ) == slack_reply.ReplyReservation("rate_limited", retry_after=3600 - int(clock.now) % 3600)
    assert (
        len(
            store.list_docs(project, "slack_msg", prefix=f"{prefix}{CHANNEL}:{destination}:").items
        )
        == 10
    )
    # Filling one channel's destination cannot consume another channel's bucket.
    assert slack_reply.reserve_reply(
        store, project, "other-channel", DIGEST, "COTHER", thread_ts
    ) == slack_reply.ReplyReservation("reserved")
    other = THREAD if thread_ts is None else None
    for number in range(9):
        assert slack_reply.reserve_reply(
            store, project, f"other-{number}", DIGEST, CHANNEL, other
        ) == slack_reply.ReplyReservation("reserved")
        clock.now += 1
    assert len(store.list_docs(project, "slack_msg", prefix=prefix).items) == 20
    assert slack_reply.reserve_reply(
        store, project, "project-full", DIGEST, "CTHIRD", THREAD
    ) == slack_reply.ReplyReservation("rate_limited", retry_after=3600 - int(clock.now) % 3600)
    clock.now += 3600
    assert slack_reply.reserve_reply(
        store, project, "new-hour", DIGEST, CHANNEL, thread_ts
    ) == slack_reply.ReplyReservation("reserved")
