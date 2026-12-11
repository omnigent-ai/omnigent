"""Resolve model-only sender context without changing stored messages or authority."""

from __future__ import annotations

from typing import Any

from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.inner.codex_goal_command import goal_objective_from_content
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.runtime.prompt import (
    message_with_sender,
    names_sender,
    sender_context_enabled,
    sender_notice,
)


def model_message_content(
    content: list[dict[str, Any]], sender: str | None, harness: str | None
) -> list[dict[str, Any]]:
    """Keep actual harness commands intact; format everything that reaches the model."""
    harness = canonicalize_harness(harness)
    text_only = all(block.get("type") in {"input_text", "text"} for block in content)
    text = "\n".join(str(block.get("text", "")) for block in content).strip()
    if text_only:
        if harness in {None, "auto", "claude-sdk"} and text == "/compact":
            return content
        # A one-line goal stays a command; more lines are quoted like any message.
        if (
            harness in {None, "auto", "codex"}
            and "\n" not in text
            and goal_objective_from_content(content) is not None
        ):
            return content
    return message_with_sender(content, sender)


def claude_native_content_with_sender(
    content: list[dict[str, Any]], sender: str | None
) -> list[dict[str, Any]]:
    """Add the sender beside a Claude Code message; its typed text stays as sent.

    Commands the terminal runs itself get no context, so a notice can't linger
    for the next prompt typed directly in the terminal.
    """
    from omnigent.harnesses.claude_native.bridge import is_passthrough_slash_command

    if not names_sender(content, sender):
        return content
    # With an attachment, the executor writes its path line first, so Claude Code
    # reads an ordinary prompt and the commands below don't apply.
    if all(block.get("type") in {"input_text", "text"} for block in content):
        text = "\n".join(str(block.get("text", "")) for block in content).strip()
        if (
            text in {"exit", "quit", ":q", ":q!", ":wq", ":wq!"}
            or text.startswith("!")
            or is_passthrough_slash_command(text)
        ):
            return content
    return [*content, framework_text_notice_block(sender_notice(sender))]


def runner_message_content(
    content: list[dict[str, Any]], sender: str | None, harness: str | None
) -> list[dict[str, Any]]:
    """Name the sender for the harness that runs this message, or leave it as typed.

    SDK harnesses get the sender line in the model-only text. Claude Code gets it
    beside the typed text. Other native terminals get nothing yet: what they're
    sent is typed into the terminal and comes back as the user's message.
    """
    harness = canonicalize_harness(harness)
    if not names_sender(content, sender):
        return content
    if harness == "claude-native":
        return claude_native_content_with_sender(content, sender)
    if harness in {None, "auto"} or is_native_harness(harness):
        # An unresolved harness may be a native terminal, which would type the line.
        return content
    return model_message_content(content, sender, harness)


async def session_sender_context(app: Any, conversation: Any) -> bool:
    """Resolve the project boundary once for a send or history page."""
    return await sender_context_enabled(getattr(app.state, "factory", None), conversation)
