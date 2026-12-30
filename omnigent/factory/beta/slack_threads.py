"""Resolve ticket thread links through live channel claims, never through their hostname."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.reply_settings import (
    REPLIES_OFF,
    ReplySettings,
    bot_reply_instructions,
    reply_settings,
)
from omnigent.factory.beta.slack_forwarding import project_router
from omnigent.factory.beta.slack_link import BINDING_KIND, CLAIM_KIND
from omnigent.factory.beta.slack_reply import record_reply_outcome, reserve_reply
from omnigent.factory.beta.store import CLAIM_HOLDER_KEY, WORKSPACE_SCOPE, BetaStoreError
from omnigent.factory.managed_tasks import SLACK
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.stages import project_stages
from omnigent.factory.team import FactoryTeam, factory_team
from omnigent.factory.ticket_store import parse_id

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime

THREAD_LABEL = "slack-thread"
#: The open ticket filed for a linked channel's thread, keyed by its link and root.
TICKET_KIND = "slack_thread"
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
    #: The project's verified team, read once with the link.
    team: FactoryTeam | None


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
    team = factory_team(factory, project)
    return SlackThread(
        binding_id,
        binding.payload["channel_id"],
        thread_ts,
        reply_settings(SLACK, binding.payload, team=team),
        team,
    )


def _thread_key(thread: SlackThread) -> str:
    return f"{thread.binding_id}:{thread.thread_ts}"


def open_thread_ticket(
    factory: FactoryRuntime, project: Project, thread: SlackThread
) -> str | None:
    """The open ticket filed for *thread*, from one key read and that ticket's own read.

    A ticket that has ended, or whose label now names another thread, no longer counts.
    """
    doc = factory.beta.get_doc_after_gate(project.id, TICKET_KIND, _thread_key(thread))
    ticket_id = doc.payload.get("ticket_id") if doc is not None else None
    ticket = (
        factory.tickets.get_ticket(project.id, ticket_id) if isinstance(ticket_id, str) else None
    )
    if ticket is None:
        return None
    value = next((label["value"] for label in ticket.labels if label["key"] == THREAD_LABEL), "")
    try:
        same = parse_permalink(value) == (thread.channel_id, thread.thread_ts)
    except OmnigentError:
        same = False
    ended = {stage.id for stage in project_stages(factory_settings(project.config)).end_stages}
    return ticket.id if same and ticket.stage_id not in ended else None


def record_thread_ticket(
    factory: FactoryRuntime, project: Project, thread: SlackThread, ticket_id: str
) -> None:
    """Note *ticket_id* as the ticket filed for *thread*."""
    factory.beta.put_doc(
        project.id, TICKET_KIND, _thread_key(thread), {"v": 1, "ticket_id": ticket_id}
    )


class ReplySlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=4000)
    #: Post at the top level of the ticket's linked channel instead of in its thread.
    top_level: StrictBool = False


class ReplyRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reservation: str = Field(pattern=r"^[0-9a-f]{64}$")
    attempt: int = Field(default=0, strict=True, ge=0)
    ok: StrictBool
    slack_ts: str | None = Field(default=None, max_length=32)
    refused_before_send: StrictBool = False
    retry_after: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def validate_refusal(self) -> ReplyRecord:
        if self.refused_before_send:
            if self.ok or self.slack_ts is not None or self.retry_after is None:
                raise ValueError(
                    "a refusal before send needs ok=false, retry_after and no slack_ts"
                )
        elif self.retry_after is not None:
            raise ValueError("retry_after requires refused_before_send=true")
        return self


def _require_router(call: BetaToolCall) -> None:
    router = project_router(call.runtime, call.project)
    if (
        router is None
        or call.runtime.session_identity(call.conversation.id, call.project.id) != router.id
    ):
        raise OmnigentError(
            "Only this project's current router session can reserve or record Slack replies",
            code=ErrorCode.FORBIDDEN,
        )
    call.runtime.require_coordination(call.conversation.id, "Reporting to Slack threads")


def slot_tool(call: BetaToolCall) -> str:
    """Reserve once for this exact text and destination, across tickets and Lead sessions."""
    _require_router(call)
    try:
        body = ReplySlot.model_validate(call.arguments)
    except ValidationError as exc:
        raise BetaStoreError("Give a ticket_id and reply text of 1–4000 characters") from exc
    ticket_id = parse_id(body.ticket_id)
    ticket = call.runtime.tickets.get_ticket(call.project.id, ticket_id) if ticket_id else None
    if ticket is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    value = next((label["value"] for label in ticket.labels if label["key"] == THREAD_LABEL), "")
    destination = resolve_thread(call.runtime, call.project, value)
    if not destination.reply.allow_lead_reply:
        raise BetaStoreError(REPLIES_OFF)
    # Before reserving, so a failing hook or a refusal can't strand the reservation.
    instructions = bot_reply_instructions(
        call.runtime,
        destination.team,
        call.conversation,
        destination.channel_id,
        destination.reply,
    )
    # The one post outside the request's thread: the link's own channel, at its top level.
    thread_ts = None if body.top_level else destination.thread_ts
    digest = hashlib.sha256(body.text.encode()).hexdigest()
    reservation = hashlib.sha256(
        json.dumps([destination.channel_id, thread_ts, digest]).encode()
    ).hexdigest()
    result = reserve_reply(
        call.runtime.beta, call.project.id, reservation, digest, destination.channel_id, thread_ts
    )
    if result is None:
        raise BetaStoreError("Factory is off; do not post")
    if result.status == "rate_limited":
        raise BetaStoreError(
            "Slack reply limit reached (10 per thread and 20 per project each hour); "
            f"do not post; try again after {result.retry_after}s"
        )
    if result.status == "refused_before_send":
        raise BetaStoreError(
            f"Slack post refused before send; do not post; try again after {result.retry_after}s"
        )
    if result.status != "reserved":
        raise BetaStoreError("Duplicate Slack reply or previously attempted post; do not post")
    output: dict[str, str | int] = {
        "channel_id": destination.channel_id,
        **({"thread_ts": thread_ts} if thread_ts is not None else {}),
        "reservation": reservation,
    }
    if result.attempt:
        output["attempt"] = result.attempt
    if instructions:
        output["reply_instructions"] = instructions
    return json.dumps(output)


def record_tool(call: BetaToolCall) -> str:
    """Record an outcome; only an explicit refusal before send permits a later retry."""
    _require_router(call)
    try:
        body = ReplyRecord.model_validate(call.arguments)
    except ValidationError as exc:
        raise BetaStoreError(
            "Give reservation, attempt only if the slot returned one, ok, and slack_ts for "
            "success; for a retryable refusal, give ok=false, refused_before_send=true and "
            "nonnegative retry_after seconds"
        ) from exc
    changed = record_reply_outcome(
        call.runtime.beta,
        call.project.id,
        body.reservation,
        "refused_before_send" if body.refused_before_send else "posted" if body.ok else "failed",
        slack_ts=body.slack_ts,
        retry_after=body.retry_after,
        attempt=body.attempt,
    )
    return json.dumps({"recorded": changed})
