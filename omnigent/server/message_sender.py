"""Resolve model-only sender context without changing stored messages or authority."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.entities import Conversation
from omnigent.factory.mentions import person_display_name
from omnigent.harness_aliases import canonicalize_harness
from omnigent.inner.native_attachments import (
    SENDER_CONTEXT_METADATA_KEY,
    framework_notice_block,
    framework_text_notice_block,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime.prompt import names_sender, sender_context_enabled, sender_notice
from omnigent.server.routes._auth_helpers import attribution_user
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

# Harnesses whose executors read framework notices: OpenAI Agents as system
# context, the Claude SDK and Claude Code through their prompt-hook context.
# Others would drop the block or reject it, so they get the message as typed.
_NOTICE_HARNESSES = frozenset({"openai-agents", "claude-sdk", "claude-native", "codex-native"})


def _notice_harness(harness: str | None) -> str | None:
    """The harness name in the spelling the sets here use, e.g. ``claude_sdk`` → ``claude-sdk``."""
    canonical = canonicalize_harness(harness)
    return canonical.replace("_", "-") if canonical else None


def person_sender(user_id: str | None) -> str | None:
    """Use the board mention name alongside the authenticated sign-in."""
    actor = attribution_user(user_id)
    return f"{person_display_name(actor)} ({actor})" if actor else None


def session_sender(session_id: str, labels: Mapping[str, str], *, slack: bool = False) -> str:
    """Describe a verified source session without granting its authority."""
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL

    if slack:
        return f"Slack via manager session {session_id} (see forwarded sender facts)"
    role = labels.get(PROJECT_IDENTITY_LABEL_KEY) or "none"
    principal = person_sender(labels.get(_TURN_ACTOR_LABEL)) or "unknown"
    return f"session {session_id}, role {role}, acts for {principal}"


def initial_sender(request: Any, user_id: str | None, source: Conversation | None) -> str | None:
    """Only a verified orchestration source can name a runner's initial input."""
    if source is not None:
        return session_sender(source.id, source.labels)
    if request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or request.headers.get(
        ORCHESTRATION_SOURCE_HEADER
    ):
        return None
    return person_sender(user_id)


def parent_sender(parent: Conversation | None, runner_id: str | None) -> str | None:
    """Name a parent only after its runner binding matches the caller."""
    if runner_id and parent is not None and parent.runner_id == runner_id:
        return session_sender(parent.id, parent.labels)
    return None


def _is_harness_command(content: list[dict[str, Any]], harness: str | None) -> bool:
    """Whether the harness runs this message itself, so it must arrive exactly as typed.

    Only text-only content can be a command; an attachment makes it a prompt.
    """
    if not all(block.get("type") in {"input_text", "text"} for block in content):
        return False
    text = "\n".join(str(block.get("text", "")) for block in content).strip()
    if harness == "claude-sdk":
        return text == "/compact"
    if harness == "claude-native":
        from omnigent.harnesses.claude_native.bridge import is_passthrough_slash_command

        return (
            text in {"exit", "quit", ":q", ":q!", ":wq", ":wq!"}
            or text.startswith("!")
            or is_passthrough_slash_command(text)
        )
    if harness == "codex-native":
        from omnigent.harnesses.codex_native.shell_input import shell_command_from_content
        from omnigent.harnesses.codex_native.side_chat import is_side_chat_command
        from omnigent.inner.codex_goal_command import goal_objective_from_content

        return (
            is_side_chat_command(text)
            or shell_command_from_content(content) is not None
            or goal_objective_from_content(content) is not None
        )
    return False


def claude_native_content_with_sender(
    content: list[dict[str, Any]], sender: str | None
) -> list[dict[str, Any]]:
    """Add the sender beside a Claude Code message; its typed text stays as sent.

    Commands the terminal runs itself get no context, so a notice can't linger
    for the next prompt typed directly in the terminal.
    """
    return runner_message_content(content, sender, "claude-native")


def runner_message_content(
    content: list[dict[str, Any]],
    sender: str | None,
    harness: str | None,
    *,
    sender_context_enabled: bool | None = None,
    include_sender_notice: bool = True,
) -> list[dict[str, Any]]:
    """Name the sender beside the message for the harness that runs it.

    The sender travels as a framework notice block, which clients can never author.
    Only harnesses that read notices get it; every other harness, an unresolved one
    and harness commands get the message exactly as typed.
    """
    harness = _notice_harness(harness)
    if harness not in _NOTICE_HARNESSES or _is_harness_command(content, harness):
        return content
    result = list(content)
    if sender_context_enabled is not None:
        result.append(
            framework_notice_block({SENDER_CONTEXT_METADATA_KEY: sender_context_enabled})
        )
    if include_sender_notice and names_sender(content, sender):
        result.append(framework_text_notice_block(sender_notice(sender)))
    return result


async def session_sender_context(app: Any, conversation: Any) -> bool:
    """Resolve the project boundary once for a send or history page."""
    return await sender_context_enabled(getattr(app.state, "factory", None), conversation)
