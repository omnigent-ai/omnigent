"""Resolve model-only sender context without changing stored messages or authority."""

from __future__ import annotations

from typing import Any

from omnigent.harness_aliases import canonicalize_harness
from omnigent.inner.codex_goal_command import goal_objective_from_content
from omnigent.runtime.prompt import message_with_sender, sender_context_enabled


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
        if (
            harness in {None, "auto", "codex", "codex-native"}
            and goal_objective_from_content(content) is not None
        ):
            return content
        if harness == "codex-native":
            from omnigent.harnesses.codex_native.shell_input import shell_command_from_content
            from omnigent.harnesses.codex_native.side_chat import side_chat_question_from_content

            if shell_command_from_content(content) or side_chat_question_from_content(content):
                return content
        if harness == "claude-native":
            from omnigent.harnesses.claude_native.bridge import is_passthrough_slash_command

            if (
                text in {"exit", "quit", ":q", ":q!", ":wq", ":wq!"}
                or text.startswith("!")
                or is_passthrough_slash_command(text)
            ):
                return content
    return message_with_sender(content, sender)


async def session_sender_context(app: Any, conversation: Any) -> bool:
    """Resolve the project boundary once for a send or history page."""
    return await sender_context_enabled(getattr(app.state, "factory", None), conversation)
