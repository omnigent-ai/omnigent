"""Transport server-written sender notices outside Codex user input."""

from __future__ import annotations

from omnigent.inner.executor import EnqueuedContent, Message
from omnigent.inner.native_attachments import FRAMEWORK_NOTICE_BLOCK_TYPE

# Conservatively enable the experimental field on a verified protocol version.
CODEX_CONTEXT_MIN_VERSION = (0, 179, 0)


def split_codex_context(content: EnqueuedContent) -> tuple[EnqueuedContent, str]:
    """Remove written notices without interpreting any authored text as metadata."""
    if not isinstance(content, list):
        return content, ""
    visible: list[EnqueuedContent] = []
    notices: list[str] = []
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == FRAMEWORK_NOTICE_BLOCK_TYPE
            and isinstance(block.get("context"), str)
        ):
            notices.append(block["context"])
        else:
            visible.append(block)
    if not notices:
        return content, ""
    # A notice makes the runner preserve blocks; restore ordinary text normalization.
    if all(
        isinstance(block, dict) and block.get("type") in {"input_text", "text"}
        for block in visible
    ):
        return (
            "\n".join(block["text"] for block in visible if isinstance(block.get("text"), str)),
            "\n\n".join(notices),
        )
    return visible, "\n\n".join(notices)


def codex_additional_context(notice: str) -> dict[str, dict[str, str]]:
    """An empty map clears Codex's sticky context for an unattributed message."""
    return {"sender": {"kind": "application", "value": notice}} if notice else {}


def prepare_codex_context(
    messages: list[Message], *, replay_history: bool
) -> tuple[list[Message], dict[str, dict[str, str]]]:
    """Extract context before serialization, scoping historical notices by message."""
    cleaned: list[Message] = []
    notices: dict[int, str] = {}
    latest_user: int | None = None
    for position, message in enumerate(messages, 1):
        content, notice = split_codex_context(message.get("content"))
        cleaned.append(
            {**message, "content": content} if content is not message.get("content") else message
        )
        if message.get("role") == "user":
            latest_user = position
            if notice:
                notices[position] = notice
    if replay_history and sum(message.get("role") == "user" for message in messages) > 1:
        if not notices:
            return cleaned, {}
        notice = (
            "Sender context for the replayed conversation. Message numbers count all messages "
            "in order, including assistant messages. Each notice applies only to its numbered "
            "message: 'this turn' inside it means that message, not the current turn. "
            "No sender context is supplied for unlisted messages.\n\n"
            + "\n\n".join(
                f"Message {position} (user):\n{notice}" for position, notice in notices.items()
            )
        )
    else:
        notice = notices.get(latest_user, "") if latest_user is not None else ""
    return cleaned, codex_additional_context(notice)
