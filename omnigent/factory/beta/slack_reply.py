"""Reservations for a deployment's Slack reply tool; this module posts nothing.

A new reservation allows one posting attempt. Only an explicit refusal before
send can be reserved again after its wait. Failed and unconfirmed attempts still
consume their hourly slots. Records and hourly markers expire 30 days after
reservation. Callers use
an authorized project's runtime beta store, whose gate checks the owner's Factory
flag and the project's opt-in. Callers without a project are outside this API.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from omnigent.db.utils import env_int
from omnigent.factory.beta.kinds import SLACK_ID, SLACK_TOP_LEVEL, SLACK_TS, key_format
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore

KIND = "slack_msg"
#: The most replies one project may reserve in a clock hour.
REPLIES_PER_HOUR = 20
#: The most replies one thread, or a channel's top level, may reserve in a clock hour.
REPLIES_PER_THREAD_PER_HOUR = 20
POST_TIMEOUT_SECONDS = 60

ReplyStatus = Literal[
    "reserved",
    "in_progress",
    "posted",
    "failed",
    "unconfirmed",
    "conflict",
    "rate_limited",
    "refused_before_send",
]
ReplyOutcome = Literal["posted", "failed", "unconfirmed", "refused_before_send"]
_DIGEST = re.compile("[0-9a-f]{64}")


def replies_per_hour() -> int:
    """:data:`REPLIES_PER_HOUR`, or a lower limit the server sets in
    ``OMNIGENT_FACTORY_REPLIES_PER_HOUR``."""
    return env_int(
        "OMNIGENT_FACTORY_REPLIES_PER_HOUR",
        REPLIES_PER_HOUR,
        minimum=1,
        maximum=REPLIES_PER_HOUR,
    )


def replies_per_thread_per_hour() -> int:
    """:data:`REPLIES_PER_THREAD_PER_HOUR`, or a lower limit the server sets in
    ``OMNIGENT_FACTORY_REPLIES_PER_THREAD_PER_HOUR``."""
    return env_int(
        "OMNIGENT_FACTORY_REPLIES_PER_THREAD_PER_HOUR",
        REPLIES_PER_THREAD_PER_HOUR,
        minimum=1,
        maximum=REPLIES_PER_THREAD_PER_HOUR,
    )


@dataclass(frozen=True)
class ReplyReservation:
    """A reservation or recorded outcome; only ``reserved`` permits a posting attempt.

    ``retry_after`` is seconds until a refusal can be retried.
    ``None`` from reserve_reply means the project's beta gate is closed.
    """

    status: ReplyStatus
    slack_ts: str | None = None
    retry_after: int | None = None
    attempt: int = 0


def reserve_reply(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    reply_id: str,
    digest: str,
    channel_id: str,
    thread_ts: str | None = None,
) -> ReplyReservation | None:
    """Reserve one reply atomically, or return its previous outcome or a refusal.

    The digest is the lowercase SHA-256 hex digest of the reply content. Reusing
    an id with a different digest or destination returns ``conflict``. No content
    is stored. Only an expired refusal before send permits another attempt. Omitting
    *thread_ts* reserves a top-level post in the channel's own hourly bucket.
    """
    if not _DIGEST.fullmatch(digest):
        raise BetaStoreError("a reply digest is a lowercase SHA-256 hex digest")
    if not key_format(SLACK_ID).matches(channel_id) or (
        thread_ts is not None and not key_format(SLACK_TS).matches(thread_ts)
    ):
        raise BetaStoreError(
            "a reply destination needs a Slack channel id and optional thread timestamp"
        )
    destination = SLACK_TOP_LEVEL if thread_ts is None else thread_ts
    now = int(store.now())
    hour = now // 3600
    prefix = f"h{hour:07d}:"
    fingerprint = {"digest": digest, "channel_id": channel_id, "thread_ts": destination}
    payload = {"v": 1, **fingerprint, "status": "pending", "reserved_at": now}

    def reopen(current: dict[str, Any]) -> dict[str, Any] | None:
        if (
            current.get("v") in (1, 2)
            and current.get("status") == "refused_before_send"
            and type(current.get("retry_at")) is int
            and current["retry_at"] <= now
            and type(current.get("attempt", 0)) is int
            and all(current.get(key) == value for key, value in fingerprint.items())
        ):
            # Legacy outcome writers only accept v=1 pending records.
            return {**payload, "v": 2, "attempt": current.get("attempt", 0) + 1}
        return None

    reservation = store.reserve_doc(
        project_id,
        KIND,
        f"r:{reply_id}",
        payload,
        marker=f"{prefix}{channel_id}:{destination}:{reply_id}",
        limits=(
            (prefix, replies_per_hour()),
            (f"{prefix}{channel_id}:{destination}:", replies_per_thread_per_hour()),
        ),
        reopen=reopen,
    )
    if reservation is None:
        return None
    if reservation.created:
        assert reservation.payload is not None
        return ReplyReservation("reserved", attempt=reservation.payload.get("attempt", 0))
    if reservation.full is not None:
        return ReplyReservation("rate_limited", retry_after=(hour + 1) * 3600 - now)
    payload = reservation.existing or {}
    attempt = payload.get("attempt", 0)
    if any(payload.get(key) != value for key, value in fingerprint.items()):
        return ReplyReservation("conflict")
    if payload.get("v") not in (1, 2):
        return ReplyReservation("unconfirmed")
    status = payload.get("status")
    if status == "pending":
        reserved = payload.get("reserved_at")
        if type(reserved) is not int or now - reserved >= POST_TIMEOUT_SECONDS:
            return ReplyReservation("unconfirmed", attempt=attempt)
        return ReplyReservation("in_progress", attempt=attempt)
    if status == "posted":
        return ReplyReservation("posted", slack_ts=payload.get("slack_ts"), attempt=attempt)
    if status in ("failed", "unconfirmed"):
        return ReplyReservation(status, attempt=attempt)
    if status == "refused_before_send" and type(payload.get("retry_at")) is int:
        return ReplyReservation(
            "refused_before_send", retry_after=max(0, payload["retry_at"] - now), attempt=attempt
        )
    return ReplyReservation("unconfirmed")


def record_reply_outcome(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    reply_id: str,
    outcome: ReplyOutcome,
    *,
    slack_ts: str | None = None,
    retry_after: int | None = None,
    attempt: int = 0,
) -> bool:
    """Move a pending reply to its outcome once, without extending its retention.

    A posted outcome needs Slack's message timestamp. Returns whether it changed
    a pending record for this attempt; stale, terminal, missing, damaged and gated-off
    records stay as is. Missing attempts use generation 0 for legacy callers and records.
    """
    if type(attempt) is not int or attempt < 0:
        raise BetaStoreError("a reply attempt is a nonnegative integer")
    if outcome not in ("posted", "failed", "unconfirmed", "refused_before_send"):
        raise BetaStoreError(
            "a reply outcome is posted, failed, unconfirmed or refused_before_send"
        )
    if outcome == "refused_before_send":
        if type(retry_after) is not int or retry_after < 0:
            raise BetaStoreError("a refusal before send needs nonnegative retry_after seconds")
    elif retry_after is not None:
        raise BetaStoreError("only a refusal before send has retry_after seconds")
    if outcome == "posted":
        if slack_ts is None or not key_format(SLACK_TS).matches(slack_ts):
            raise BetaStoreError("a posted reply needs Slack's message timestamp")
    elif slack_ts is not None:
        raise BetaStoreError("only a posted reply has a Slack message timestamp")

    retry_at = int(store.now()) + retry_after if retry_after is not None else None

    def change(payload: dict[str, Any]) -> dict[str, Any] | None:
        result = {**payload, "status": outcome, "slack_ts": slack_ts}
        if retry_at is not None:
            result["retry_at"] = retry_at
        return result

    return store.update_doc(
        project_id,
        KIND,
        f"r:{reply_id}",
        change,
        matches=lambda payload: (
            payload.get("v") in (1, 2)
            and payload.get("status") == "pending"
            and payload.get("attempt", 0) == attempt
        ),
    )
