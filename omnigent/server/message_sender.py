"""Resolve model-only sender context without changing stored messages or authority."""

from __future__ import annotations

from typing import Any

from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.runtime.prompt import sender_context_enabled, sender_notice

# Harnesses whose executors read framework notices: OpenAI Agents as system
# context, the Claude SDK and Claude Code through their prompt-hook context.
# Others would drop the block or reject it, so they get the message as typed.
_NOTICE_HARNESSES = frozenset({"openai-agents", "claude-sdk", "claude-native"})
# Sender named for runner-posted turns, which no person typed.
RUNNER_SENDER = "system"


def _notice_harness(harness: str | None) -> str | None:
    """The harness name in the spelling the sets here use, e.g. ``claude_sdk`` → ``claude-sdk``."""
    canonical = canonicalize_harness(harness)
    return canonical.replace("_", "-") if canonical else None


# A sender that suppresses the note, even when the message carries an author. None means
# "use the recorded author" instead.
NO_SENDER_NOTE = ""


def parent_sender_label_keys() -> tuple[str, ...]:
    """The only labels :func:`parent_session_sender` reads, so a lookup can ask for these alone."""
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    return (PROJECT_IDENTITY_LABEL_KEY, _TURN_ACTOR_LABEL)


def parent_session_sender(session: Any) -> str:
    """Name a session that messages another: its id, role and the person it acts for.

    All three come from the session's own record: the identity label is its role, and
    the turn-actor label is the person it acts for.
    """
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    role = session.labels.get(PROJECT_IDENTITY_LABEL_KEY) or "none"
    principal = session.labels.get(parent_sender_label_keys()[1]) or "none recorded"
    return f"session {session.id}; role {role}; acts for {principal}"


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
    # A message with no recorded sender, e.g. single-user, gets no note.
    if harness not in _NOTICE_HARNESSES or not sender or _is_harness_command(content, harness):
        return content
    return [*content, framework_text_notice_block(sender_notice(sender))]


def add_history_agent_content(items: list[dict[str, Any]], harness: str | None) -> None:
    """Keep the SDK replay field on eligible user messages without inferring a sender."""
    harness = _notice_harness(harness)
    if harness not in _NOTICE_HARNESSES or is_native_harness(harness):
        return
    for item in items:
        if item.get("type") != "message" or item.get("role") != "user":
            continue
        content = item.get("content", [])
        if _is_harness_command(content, harness):
            continue
        if item.get("created_by") is None:
            text = "".join(
                block["text"]
                for block in content
                if block.get("type") in {"input_text", "text"}
                and isinstance(block.get("text"), str)
            )
            if text.lstrip().startswith("[System:"):
                continue
        item["agent_content"] = content


async def session_sender_context(app: Any, conversation: Any) -> bool:
    """Resolve the project boundary once for a send or history page."""
    return await sender_context_enabled(getattr(app.state, "factory", None), conversation)
