"""Ordinary messages to owned or directly edit-shared sessions."""

from typing import Any

from pydantic import BaseModel, Field, field_validator

from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.tools.base import Tool

# Sized so an automation's worker can receive long owner instructions plus the matched item.
SESSION_MESSAGE_MAX_CHARS = 32_000
# Servers that don't advertise session_message_max_chars deliver at most this.
LEGACY_SESSION_MESSAGE_MAX_CHARS = 8_000
# How long a peer send waits for a waking managed host before a retryable 503. Well under the
# sender's first read timeout (its budget, or 60 s from an older runner), so the 503 arrives.
PEER_SEND_WAKE_WAIT_S = 30.0
# Sent by a sender that retries the short wait's 503. Senders without it keep the full wait.
PEER_WAKE_RETRY_HEADER = "x-omnigent-peer-wake-retry"
# A launch failure's error, which the host refused before the server saved the message.
LAUNCH_FAILED_MESSAGE_PREFIX = "The session's managed sandbox failed to launch"
SESSION_MESSAGE_ROUTER_ALIASES = frozenset({"lead", "orchestrator"})
INVALID_SESSION_MESSAGE_TARGET = "Provide a valid session_id (UUID or numeric managed ID)"


MAX_PEER_MESSAGE_HOPS = 8
PEER_MESSAGE_IDEMPOTENCY_CAPABILITY = "peer_message_idempotency"


class PeerMessageOptions(BaseModel):
    """Optional peer envelope; hop_count is supplied by relay callers."""

    idempotency_key: str | None = Field(default=None, strict=True, max_length=128)
    correlation_id: str | None = Field(default=None, strict=True, max_length=128)
    reply_to: str | None = Field(default=None, strict=True, max_length=128)
    hop_count: int = Field(default=0, strict=True, ge=0, le=MAX_PEER_MESSAGE_HOPS)

    @field_validator("idempotency_key", "correlation_id", "reply_to", mode="before")
    @classmethod
    def validate_identifier(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Expected a non-blank string")
        return value.strip()

    @field_validator("reply_to")
    @classmethod
    def validate_reply_session(cls, value: str | None) -> str | None:
        from omnigent.session_host import normalize_session_id

        return normalize_session_id(value) if value is not None else None


def peer_session_messaging_enabled() -> bool:
    """Whether this process's ``OMNIGENT_FEATURES`` leaves peer messaging enabled."""
    return resolve_feature_flags().enabled(Feature.PEER_SESSION_MESSAGING)


class SysSessionMessageTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_session_message"

    @classmethod
    def description(cls) -> str:
        return (
            "Send a message to another session the user owns or that was shared directly "
            "with them with edit access or higher. For your own subagents, "
            "use sys_session_send. The server delivers it as a user message labeled with "
            "your session ID, so make it self-contained. Replies are not forwarded (a turn "
            "it starts in your own sub-agent still reports to sys_read_inbox); read "
            "them with sys_session_get_history, or if you need an answer back, explicitly "
            "ask the receiver in the message to reply with sys_session_message (omit "
            "reply requests on FYIs, final replies, and one-way forwards to avoid "
            "ping-pong loops). A receiver's sys_session_message call may require "
            "native approval, so an unattended receiver without pre-approval may stop "
            "on a prompt. `queued` means accepted, not run. A `refused` delivery means nothing "
            "was queued, so resending is safe; an `unconfirmed` one may have been queued, so "
            "never resend it automatically. An associated Slack automation manager may use lead "
            "(or orchestrator) to message its project's live router."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "description": (
                                "Destination session ID; an associated Slack manager may use "
                                "lead or orchestrator."
                            ),
                        },
                        "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                        "correlation_id": {"type": "string", "minLength": 1, "maxLength": 128},
                        "reply_to": {"type": "string", "minLength": 1, "maxLength": 128},
                        "hop_count": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": MAX_PEER_MESSAGE_HOPS,
                            "description": "Relay hook: pass the inbound peer hop_count plus one.",
                        },
                        "message": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": SESSION_MESSAGE_MAX_CHARS,
                        },
                    },
                    "required": ["session_id", "message"],
                    "additionalProperties": False,
                },
            },
        }
