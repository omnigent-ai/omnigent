"""Resolve ticket thread links through live channel claims, never through their hostname.

The Lead's reply slot and record tools here also reply on a GitHub forward's issue.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_forwarding import (
    GITHUB_COMMENT_MAX_CHARS,
    GITHUB_RESERVATION_PREFIX,
    ReplyTarget,
    reply_target,
)
from omnigent.factory.beta.reply_settings import REPLIES_OFF, ReplySettings, reply_settings
from omnigent.factory.beta.slack_forwarding import project_router
from omnigent.factory.beta.slack_link import BINDING_KIND, CLAIM_KIND
from omnigent.factory.beta.slack_reply import (
    KIND,
    PROJECT_HOURLY_LIMIT,
    THREAD_HOURLY_LIMIT,
    ReplyReservation,
    record_reply_outcome,
    reserve_github_reply,
    reserve_reply,
)
from omnigent.factory.beta.store import CLAIM_HOLDER_KEY, WORKSPACE_SCOPE, BetaStoreError
from omnigent.factory.managed_tasks import SLACK
from omnigent.factory.ticket_store import parse_id

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime

THREAD_LABEL = "slack-thread"
#: The longest Slack reply text the slot reserves.
SLACK_REPLY_MAX_CHARS = 4000
_RESERVATION = rf"^(?:[0-9a-f]{{64}}|{GITHUB_RESERVATION_PREFIX}[0-9a-f]{{61}})$"
_PERMALINK = re.compile(
    r"https://(?:[a-z0-9-]+\.)*slack\.com"
    r"/archives/([CG][A-Z0-9]{2,30})/p([0-9]{16})(?:\?([^#\s]*))?"
)


@dataclass(frozen=True)
class SlackThread:
    binding_id: str
    channel_id: str
    thread_ts: str
    reply: ReplySettings


def _invalid() -> OmnigentError:
    return OmnigentError(
        "slack-thread must be a Slack message permalink in this project's linked channel",
        code=ErrorCode.INVALID_INPUT,
    )


def parse_permalink(value: str) -> tuple[str, str]:
    """Read the channel and root timestamp; the Slack hostname is informational only.

    Without thread_ts, even a reply permalink uses its own path timestamp as the
    per-thread quota bucket. The project-wide hourly cap still applies.
    """
    match = _PERMALINK.fullmatch(value)
    if match is None:
        raise _invalid()
    channel_id, timestamp, query = match.groups()
    parameters = parse_qs(query or "", keep_blank_values=True)
    for key in ("cid", "thread_ts"):
        if key in parameters and len(parameters[key]) != 1:
            raise _invalid()
    if "cid" in parameters and parameters["cid"] != [channel_id]:
        raise _invalid()
    thread_ts = parameters.get("thread_ts", [f"{timestamp[:10]}.{timestamp[10:]}"])[0]
    if re.fullmatch(r"[0-9]{10}\.[0-9]{6}", thread_ts) is None:
        raise _invalid()
    return channel_id, thread_ts


def resolve_thread(factory: FactoryRuntime, project: Project, value: str) -> SlackThread:
    """Resolve a permalink to this project's live binding, with two primary-key reads."""
    channel_id, thread_ts = parse_permalink(value)
    if not factory.beta_open(project.id):
        raise _invalid()
    store = factory.beta
    claim = store.get_doc_after_gate(WORKSPACE_SCOPE, CLAIM_KIND, channel_id)
    if claim is None or claim.payload.get("v") != 1:
        raise _invalid()
    binding_id = claim.payload.get(CLAIM_HOLDER_KEY)
    if (
        not isinstance(binding_id, str)
        or parse_id(binding_id) != binding_id
        or claim.payload != {"v": 1, "project_id": project.id, CLAIM_HOLDER_KEY: binding_id}
    ):
        raise _invalid()
    binding = store.get_doc_after_gate(project.id, BINDING_KIND, binding_id)
    if (
        binding is None
        or binding.payload.get("v") != 1
        or binding.payload.get("channel_id") != channel_id
    ):
        raise _invalid()
    return SlackThread(
        binding_id,
        binding.payload["channel_id"],
        thread_ts,
        reply_settings(SLACK, binding.payload),
    )


class ReplySlot(BaseModel):
    """A Slack reply for a ticket's thread, or a GitHub reply for a forward's issue."""

    model_config = ConfigDict(extra="forbid")

    ticket_id: str | None = Field(default=None, min_length=1, max_length=64)
    record_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    text: str = Field(min_length=1, max_length=GITHUB_COMMENT_MAX_CHARS)

    @model_validator(mode="after")
    def validate_destination(self) -> ReplySlot:
        if (self.ticket_id is None) == (self.record_id is None):
            raise ValueError("give either a ticket_id or a record_id")
        if self.ticket_id is not None and len(self.text) > SLACK_REPLY_MAX_CHARS:
            raise ValueError(f"a Slack reply has at most {SLACK_REPLY_MAX_CHARS} characters")
        return self


class ReplyRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reservation: str = Field(pattern=_RESERVATION)
    attempt: int = Field(default=0, strict=True, ge=0)
    ok: StrictBool
    slack_ts: str | None = Field(default=None, max_length=32)
    refused_before_send: StrictBool = False
    retry_after: int | None = Field(default=None, strict=True, ge=0)
    comment_url: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def validate_refusal(self) -> ReplyRecord:
        if self.refused_before_send:
            if self.ok or self.slack_ts is not None or self.retry_after is None:
                raise ValueError(
                    "a refusal before send needs ok=false, retry_after and no slack_ts"
                )
        elif self.retry_after is not None:
            raise ValueError("retry_after requires refused_before_send=true")
        if self.reservation.startswith(GITHUB_RESERVATION_PREFIX):
            if self.slack_ts is not None or self.refused_before_send:
                raise ValueError("a GitHub reply has one outcome and no retry")
            if self.ok != (self.comment_url is not None):
                raise ValueError("a posted GitHub reply, and only one, gives its comment_url")
        elif self.comment_url is not None:
            raise ValueError("only a GitHub reply has a comment_url")
        return self


def _require_router(call: BetaToolCall) -> None:
    router = project_router(call.runtime, call.project)
    if (
        router is None
        or call.runtime.session_identity(call.conversation.id, call.project.id) != router.id
    ):
        raise OmnigentError(
            "Only this project's current router session can reserve or record connection replies",
            code=ErrorCode.FORBIDDEN,
        )
    call.runtime.require_coordination(call.conversation.id, "Replying through connections")


def _require_reserved(
    result: ReplyReservation | None, provider: str, bucket: str
) -> ReplyReservation:
    """A new reservation; refuse every other booking outcome, naming why and when to retry."""
    if result is None:
        raise BetaStoreError("Factory is off; do not post")
    if result.status == "rate_limited":
        raise BetaStoreError(
            f"{provider} reply limit reached ({THREAD_HOURLY_LIMIT} per {bucket} and "
            f"{PROJECT_HOURLY_LIMIT} per project each hour); "
            f"do not post; try again after {result.retry_after}s"
        )
    if result.status == "refused_before_send":
        raise BetaStoreError(
            f"{provider} post refused before send; do not post; "
            f"try again after {result.retry_after}s"
        )
    if result.status != "reserved":
        raise BetaStoreError(
            f"Duplicate {provider} reply or previously attempted post; do not post"
        )
    return result


def slot_tool(call: BetaToolCall) -> str:
    """Reserve once for this exact text and destination, across tickets and Lead sessions."""
    _require_router(call)
    try:
        body = ReplySlot.model_validate(call.arguments)
    except ValidationError as exc:
        if "record_id" in call.arguments:
            raise BetaStoreError(
                "Give a GitHub forward's record_id and reply text of 1–65,536 valid Unicode "
                "characters"
            ) from exc
        raise BetaStoreError("Give a ticket_id and reply text of 1–4000 characters") from exc
    if body.record_id is not None:
        return _github_slot(call, body.record_id, body.text)
    ticket_id = parse_id(body.ticket_id or "")
    ticket = call.runtime.tickets.get_ticket(call.project.id, ticket_id) if ticket_id else None
    if ticket is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    value = next((label["value"] for label in ticket.labels if label["key"] == THREAD_LABEL), "")
    destination = resolve_thread(call.runtime, call.project, value)
    if not destination.reply.allow_lead_reply:
        raise BetaStoreError(REPLIES_OFF)
    # Before reserving, so a failing hook can't strand the reservation for this text.
    instructions = (
        call.runtime.slack_reply_instructions(
            call.conversation, destination.channel_id, destination.reply.post_as_bot
        )
        if call.runtime.slack_reply_instructions is not None
        else None
    )
    digest = hashlib.sha256(body.text.encode()).hexdigest()
    reservation = hashlib.sha256(
        json.dumps([destination.channel_id, destination.thread_ts, digest]).encode()
    ).hexdigest()
    booked = reserve_reply(
        call.runtime.beta,
        call.project.id,
        reservation,
        digest,
        destination.channel_id,
        destination.thread_ts,
    )
    result = _require_reserved(booked, "Slack", "thread")
    output: dict[str, str | int] = {
        "channel_id": destination.channel_id,
        "thread_ts": destination.thread_ts,
        "reservation": reservation,
    }
    if result.attempt:
        output["attempt"] = result.attempt
    if instructions:
        output["reply_instructions"] = instructions
    return json.dumps(output)


def _github_slot(call: BetaToolCall, record_id: str, text: str) -> str:
    """Reserve one reply on a forward's issue, keyed by the issue and the text's digest."""
    target, reply = reply_target(call.runtime, call.project, record_id, text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    item = target.item
    reservation = (
        GITHUB_RESERVATION_PREFIX
        + hashlib.sha256(json.dumps([item, digest]).encode()).hexdigest()[:61]
    )
    result = reserve_github_reply(
        call.runtime.beta, call.project.id, reservation, digest, item, target.saved()
    )
    _require_reserved(result, "GitHub", "issue")
    output = {"target": target.name, "url": target.url, "body": reply, "reservation": reservation}
    # Unicode stays as written, so the body is posted exactly as returned.
    return json.dumps(output, ensure_ascii=False)


def record_tool(call: BetaToolCall) -> str:
    """Record an outcome; only an explicit refusal before send of a Slack reply permits a retry."""
    _require_router(call)
    try:
        body = ReplyRecord.model_validate(call.arguments)
    except ValidationError as exc:
        if str(call.arguments.get("reservation", "")).startswith(GITHUB_RESERVATION_PREFIX):
            raise BetaStoreError(
                "For a GitHub reply, give its reservation and ok, with the new comment's "
                "comment_url when it posted; it has one outcome and no retry"
            ) from exc
        raise BetaStoreError(
            "Give reservation, attempt only if the slot returned one, ok, and slack_ts for "
            "success; for a retryable refusal, give ok=false, refused_before_send=true and "
            "nonnegative retry_after seconds"
        ) from exc
    if body.comment_url is not None:
        pending = call.runtime.beta.get_doc_after_gate(
            call.project.id, KIND, f"r:{body.reservation}"
        )
        target = ReplyTarget.from_saved(pending.payload) if pending is not None else None
        if target is None:
            return json.dumps({"recorded": False})
        if not target.has_comment(body.comment_url):
            raise BetaStoreError(
                f"comment_url must be a comment on {target.url}, ending in #issuecomment-<id>"
            )
    changed = record_reply_outcome(
        call.runtime.beta,
        call.project.id,
        body.reservation,
        "refused_before_send" if body.refused_before_send else "posted" if body.ok else "failed",
        slack_ts=body.slack_ts,
        retry_after=body.retry_after,
        attempt=body.attempt,
        comment_url=body.comment_url,
    )
    return json.dumps({"recorded": changed})
