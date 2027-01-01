"""Top-level channel and thread reply quotas use real storage and preserve legacy keys."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from omnigent.factory.beta import kinds, slack_reply
from omnigent.factory.beta.acceptance import forwarded_items_per_hour
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore
from tests.factory._beta_helpers import FakeClock

pytestmark = pytest.mark.usefixtures("_beta_registry")

CHANNEL, THREAD, DIGEST = "C0123ABC", "1700000000.000100", "a" * 64


def test_reopened_reply_is_fenced_against_legacy_outcome_writers(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    assert slack_reply.reserve_reply(
        store, project, "legacy-writer", DIGEST, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation("reserved")
    assert slack_reply.record_reply_outcome(
        store, project, "legacy-writer", "refused_before_send", retry_after=0
    )
    assert slack_reply.reserve_reply(
        store, project, "legacy-writer", DIGEST, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation("reserved", attempt=1)
    reopened = store.get_doc(project, "slack_msg", "r:legacy-writer")
    assert reopened is not None

    def legacy_outcome(payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("v") != 1 or payload.get("status") != "pending":
            return None
        return {**payload, "status": "posted", "slack_ts": "1700000001.000100"}

    assert not store.update_doc(project, "slack_msg", "r:legacy-writer", legacy_outcome)
    assert store.get_doc(project, "slack_msg", "r:legacy-writer") == reopened
    assert reopened.payload["v"] == 2


@pytest.mark.parametrize("thread_ts", [None, THREAD], ids=["top-level", "thread"])
def test_reply_destinations_have_independent_hourly_limits_and_stable_keys(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    thread_ts: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quota boundaries and persisted fingerprints catch drift hidden by valid new reservations."""
    # The server's limits: a project holds two full destinations in one hour.
    per_thread, per_project = 2, 4
    monkeypatch.setenv("OMNIGENT_FACTORY_REPLIES_PER_THREAD_PER_HOUR", str(per_thread))
    monkeypatch.setenv("OMNIGENT_FACTORY_REPLIES_PER_HOUR", str(per_project))
    options = {} if thread_ts is None else {"thread_ts": thread_ts}
    reserved_at = int(clock.now)
    for number in range(per_thread):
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
    legacy_payload = {key: value for key, value in record.payload.items() if key != "attempt"}
    assert store.put_doc(project, "slack_msg", record.key, legacy_payload)
    assert slack_reply.reserve_reply(
        store, project, "reply-0", DIGEST, CHANNEL, thread_ts
    ) == slack_reply.ReplyReservation("in_progress", attempt=0)
    assert slack_reply.record_reply_outcome(store, project, "reply-0", "failed")
    assert slack_reply.reserve_reply(
        store, project, "over-thread", DIGEST, CHANNEL, thread_ts
    ) == slack_reply.ReplyReservation("rate_limited", retry_after=3600 - int(clock.now) % 3600)
    assert (
        len(
            store.list_docs(project, "slack_msg", prefix=f"{prefix}{CHANNEL}:{destination}:").items
        )
        == per_thread
    )
    # Filling one channel's destination cannot consume another channel's bucket.
    assert slack_reply.reserve_reply(
        store, project, "other-channel", DIGEST, "COTHER", thread_ts
    ) == slack_reply.ReplyReservation("reserved")
    other = THREAD if thread_ts is None else None
    for number in range(per_thread - 1):
        assert slack_reply.reserve_reply(
            store, project, f"other-{number}", DIGEST, CHANNEL, other
        ) == slack_reply.ReplyReservation("reserved")
        clock.now += 1
    assert len(store.list_docs(project, "slack_msg", prefix=prefix).items) == per_project
    assert slack_reply.reserve_reply(
        store, project, "project-full", DIGEST, "CTHIRD", THREAD
    ) == slack_reply.ReplyReservation("rate_limited", retry_after=3600 - int(clock.now) % 3600)
    clock.now += 3600
    assert slack_reply.reserve_reply(
        store, project, "new-hour", DIGEST, CHANNEL, thread_ts
    ) == slack_reply.ReplyReservation("reserved")


@pytest.mark.parametrize("terminal", ["posted", "unconfirmed", "failed", "replay"])
def test_only_refused_before_send_can_reopen_after_its_wait(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    terminal: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    per_thread = 3
    monkeypatch.setenv("OMNIGENT_FACTORY_REPLIES_PER_THREAD_PER_HOUR", str(per_thread))
    reply_id = "retryable"
    assert slack_reply.reserve_reply(
        store, project, reply_id, DIGEST, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation("reserved")
    original = store.get_doc(project, "slack_msg", f"r:{reply_id}")
    assert original is not None
    clock.now += 10
    assert slack_reply.record_reply_outcome(
        store, project, reply_id, "refused_before_send", retry_after=60
    )
    refused = store.get_doc(project, "slack_msg", f"r:{reply_id}")
    assert refused is not None and refused.expires_day == original.expires_day
    assert refused.payload == {
        **original.payload,
        "status": "refused_before_send",
        "slack_ts": None,
        "retry_at": int(clock.now) + 60,
    }
    assert not slack_reply.record_reply_outcome(
        store, project, reply_id, "refused_before_send", retry_after=3600
    )
    clock.now += 59
    assert slack_reply.reserve_reply(
        store, project, reply_id, DIGEST, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation("refused_before_send", retry_after=1)
    clock.now += 1
    assert slack_reply.reserve_reply(
        store, project, reply_id, "b" * 64, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation("conflict")
    for number in range(per_thread - 1):
        assert slack_reply.reserve_reply(
            store, project, f"same-hour-{number}", DIGEST, CHANNEL, THREAD
        ) == slack_reply.ReplyReservation("reserved")
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = list(
            executor.map(
                lambda _: slack_reply.reserve_reply(
                    store, project, reply_id, DIGEST, CHANNEL, THREAD
                ),
                range(2),
            )
        )
    assert sorted(result.status for result in attempts) == ["in_progress", "reserved"]
    assert all(result.attempt == 1 for result in attempts)
    if terminal == "replay":
        pending = store.get_doc(project, "slack_msg", f"r:{reply_id}")
        assert pending is not None and pending.payload["status"] == "pending"
        for outcome in ("posted", "refused_before_send"):
            assert not slack_reply.record_reply_outcome(
                store,
                project,
                reply_id,
                outcome,
                attempt=original.payload.get("attempt", 0),
                slack_ts="1700000001.000100" if outcome == "posted" else None,
                retry_after=0 if outcome == "refused_before_send" else None,
            )
            assert store.get_doc(project, "slack_msg", f"r:{reply_id}") == pending
        assert slack_reply.record_reply_outcome(
            store, project, reply_id, "posted", attempt=1, slack_ts="1700000001.000100"
        )
        recorded = store.get_doc(project, "slack_msg", f"r:{reply_id}")
        assert recorded is not None and recorded.payload["status"] == "posted"
        return
    assert slack_reply.record_reply_outcome(
        store, project, reply_id, "refused_before_send", retry_after=3601, attempt=1
    )
    clock.now += 3601
    for number in range(per_thread):
        assert slack_reply.reserve_reply(
            store, project, f"next-hour-{number}", DIGEST, CHANNEL, THREAD
        ) == slack_reply.ReplyReservation("reserved")
    assert slack_reply.reserve_reply(
        store, project, reply_id, DIGEST, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation("rate_limited", retry_after=3600 - int(clock.now) % 3600)
    clock.now += 86400
    assert slack_reply.reserve_reply(
        store, project, reply_id, DIGEST, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation("reserved", attempt=2)
    reopened = store.get_doc(project, "slack_msg", f"r:{reply_id}")
    assert reopened is not None and reopened.expires_day == original.expires_day
    assert reopened.payload == {
        **original.payload,
        "v": 2,
        "reserved_at": int(clock.now),
        "attempt": 2,
    }
    timestamp = "1700000001.000100" if terminal == "posted" else None
    assert slack_reply.record_reply_outcome(
        store, project, reply_id, terminal, slack_ts=timestamp, attempt=2
    )
    assert not slack_reply.record_reply_outcome(
        store, project, reply_id, "refused_before_send", retry_after=0, attempt=2
    )
    clock.now += 3600
    assert slack_reply.reserve_reply(
        store, project, reply_id, DIGEST, CHANNEL, THREAD
    ) == slack_reply.ReplyReservation(terminal, slack_ts=timestamp, attempt=2)


@pytest.mark.parametrize(
    ("setting", "name", "limit"),
    [
        (forwarded_items_per_hour, "OMNIGENT_FACTORY_FORWARDED_ITEMS_PER_HOUR", 60),
        (slack_reply.replies_per_hour, "OMNIGENT_FACTORY_REPLIES_PER_HOUR", 20),
        (
            slack_reply.replies_per_thread_per_hour,
            "OMNIGENT_FACTORY_REPLIES_PER_THREAD_PER_HOUR",
            20,
        ),
    ],
    ids=["forwarded-items", "replies", "replies-per-thread"],
)
def test_hourly_limits_are_server_environment_settings(
    setting: Callable[[], int], name: str, limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each limit's default is also its most: a server may only set it lower."""
    monkeypatch.delenv(name, raising=False)
    assert setting() == limit
    monkeypatch.setenv(name, " ")
    assert setting() == limit
    # A server may set any lower value.
    monkeypatch.setenv(name, " 7 ")
    assert setting() == 7
    monkeypatch.setenv(name, str(limit + 1))
    with pytest.raises(RuntimeError, match=f"{name} must be at most {limit}"):
        setting()
