"""Ordinary messages between independent sessions owned by the same user."""

from typing import Any

from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.tools.base import Tool

# Sized so an automation's worker can receive long owner instructions plus the matched item.
SESSION_MESSAGE_MAX_CHARS = 32_000
# Servers that don't advertise session_message_max_chars deliver at most this.
LEGACY_SESSION_MESSAGE_MAX_CHARS = 8_000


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
            "Send a message to another session the user owns. Use it only when the user "
            "explicitly asks, directly or in their instructions. For your own subagents, "
            "use sys_session_send. The receiver sees it as a user message from your "
            "session ID, so make it self-contained. Replies are not forwarded; read them "
            "with sys_session_get_history. `queued` means accepted, not run. Never resend "
            "an uncertain delivery automatically. Messages to a project's former "
            "lead reach its current one."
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
                                "Destination session ID, or `lead` (also "
                                "`orchestrator`) for your project's lead or router."
                            ),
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


class SysSessionMessageStatusTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_session_message_status"

    @classmethod
    def description(cls) -> str:
        return (
            "Check whether a message you sent with sys_session_message reached the other "
            "session's agent. Pass the session_id it went to (the one in the send's result "
            "when it was redirected) and the pending_id the send returned. The status is "
            "queued, delivered, not_delivered or unknown; unknown means the server has no "
            "record of it, for example after a restart. Resend only a not_delivered message."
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
                            "description": "The session the message was sent to.",
                        },
                        "pending_id": {
                            "type": "string",
                            "description": "The pending_id sys_session_message returned.",
                        },
                    },
                    "required": ["session_id", "pending_id"],
                    "additionalProperties": False,
                },
            },
        }
