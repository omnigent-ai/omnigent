"""Resolve model-only sender context without changing stored messages or authority."""

from __future__ import annotations

from typing import Any

from omnigent.harness_aliases import canonicalize_harness
from omnigent.inner.codex_goal_command import GOAL_OBJECTIVE_MAX_CHARS, goal_objective_from_content
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.runtime.prompt import names_sender, sender_context_enabled, sender_notice

# Harnesses whose executors read framework notices: OpenAI Agents as system
# context, Claude through prompt hooks, and the Codex SDK through additionalContext.
# Others would drop the block or reject it, so they get the message as typed.
_NOTICE_HARNESSES = frozenset({"openai-agents", "claude-sdk", "claude-native", "codex"})
_CODEX_INSPECTION_BUDGET = GOAL_OBJECTIVE_MAX_CHARS + len("/goal ")


def _notice_harness(harness: str | None) -> str | None:
    """The harness name in the spelling the sets here use, e.g. ``claude_sdk`` → ``claude-sdk``."""
    canonical = canonicalize_harness(harness)
    return canonical.replace("_", "-") if canonical else None


def _is_harness_command(content: list[dict[str, Any]], harness: str | None) -> bool:
    """Whether the harness runs this message itself, so it must arrive exactly as typed.

    Only text-only content can be a command; an attachment makes it a prompt.
    Codex omits notices when bounded inspection cannot rule out a command.
    """
    if harness == "codex":
        budget = _CODEX_INSPECTION_BUDGET
        if len(content) > budget:
            return True
        parts: list[str] = []
        truncated = False
        for block in content:
            text = block.get("text")
            if block.get("type") not in {"input_text", "text"} or not isinstance(text, str):
                return False
            truncated |= len(text) > budget
            part = text[:budget]
            parts.append(part)
            budget -= len(part)
        prefix = "".join(parts)
        if goal_objective_from_content(prefix) is not None:
            return True
        # A truncated whitespace or command prefix may still be a real command.
        prefix = prefix.lstrip()
        return truncated and ("/goal ".startswith(prefix) or prefix.startswith("/goal "))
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
    Only harnesses that read notices get it; every other harness, an unresolved one
    and harness commands get the message exactly as typed.
    """
    harness = _notice_harness(harness)
    if (
        harness not in _NOTICE_HARNESSES
        or _is_harness_command(content, harness)
        or not names_sender(
            content, sender, max_chars=_CODEX_INSPECTION_BUDGET if harness == "codex" else None
        )
    ):
        return content
    return [*content, framework_text_notice_block(sender_notice(sender))]


async def session_sender_context(app: Any, conversation: Any) -> bool:
    """Resolve the project boundary once for a send or history page."""
    return await sender_context_enabled(getattr(app.state, "factory", None), conversation)
