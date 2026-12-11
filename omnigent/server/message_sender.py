"""Resolve model-only sender context without changing stored messages or authority."""

from __future__ import annotations

from typing import Any

from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.inner.codex_goal_command import goal_objective_from_content
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.runtime.prompt import names_sender, sender_context_enabled, sender_notice


def _is_harness_command(content: list[dict[str, Any]], harness: str | None) -> bool:
    """Whether the harness runs this message itself, so it must arrive exactly as typed.

    Only text-only content can be a command; an attachment makes it a prompt.
    """
    if not all(block.get("type") in {"input_text", "text"} for block in content):
        return False
    text = "\n".join(str(block.get("text", "")) for block in content).strip()
    if harness == "claude-sdk":
        return text == "/compact"
    if harness == "codex":
        return goal_objective_from_content(content) is not None
    if harness == "claude-native":
        from omnigent.harnesses.claude_native.bridge import is_passthrough_slash_command

        return (
            text in {"exit", "quit", ":q", ":q!", ":wq", ":wq!"}
            or text.startswith("!")
            or is_passthrough_slash_command(text)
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
    content: list[dict[str, Any]], sender: str | None, harness: str | None
) -> list[dict[str, Any]]:
    """Name the sender beside the message for the harness that runs it.

    The sender travels as a framework notice block, which clients can never author.
    SDK harnesses read it as system context and Claude Code through its prompt hook,
    so typed text can't pose as a sender. Other native terminals and an unresolved
    harness get nothing, and harness commands arrive exactly as typed.
    """
    harness = canonicalize_harness(harness)
    if not names_sender(content, sender) or _is_harness_command(content, harness):
        return content
    if harness in {None, "auto"} or (harness != "claude-native" and is_native_harness(harness)):
        return content
    return [*content, framework_text_notice_block(sender_notice(sender))]


async def session_sender_context(app: Any, conversation: Any) -> bool:
    """Resolve the project boundary once for a send or history page."""
    return await sender_context_enabled(getattr(app.state, "factory", None), conversation)
