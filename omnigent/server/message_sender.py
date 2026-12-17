"""Resolve model-only sender context without changing stored messages or authority."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from omnigent.entities import Conversation
from omnigent.factory.mentions import person_display_name
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime.prompt import sender_context_enabled, sender_notice
from omnigent.server.routes._auth_helpers import attribution_user
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

# These executors deliver context separately from the prompt text.
_NOTICE_HARNESSES = frozenset({"openai-agents", "claude-sdk", "claude-native"})


def _notice_harness(harness: str | None) -> str | None:
    """The harness name in the spelling the sets here use, e.g. ``claude_sdk`` → ``claude-sdk``."""
    canonical = canonicalize_harness(harness)
    return canonical.replace("_", "-") if canonical else None


def person_sender(user_id: str | None) -> str | None:
    """Use the same readable name as board mentions, alongside the sign-in."""
    actor = attribution_user(user_id)
    return f"{person_display_name(actor)} ({actor})" if actor else None


def session_sender(session_id: str, labels: Mapping[str, str], *, slack: bool = False) -> str:
    """Use the verified session's own labels, never the receiving session's owner."""
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL

    if slack:
        # The manager's sender facts stay inside the forwarded request.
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
    """The caller matched the claimed id to the child's parent before loading it."""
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
    if is_native_harness(harness) and (
        text.startswith("!") or text in {"exit", "quit", ":q", ":q!", ":wq", ":wq!"}
    ):
        return True
    if harness == "claude-native":
        from omnigent.harnesses.claude_native.bridge import is_passthrough_slash_command

        return is_passthrough_slash_command(text)
    # Preserve slash commands, but allow prompts beginning with an absolute file path.
    return is_native_harness(harness) and bool(re.match(r"/[\w:-]+(?:\s|$)", text))


def runner_message_content(
    content: list[dict[str, Any]], sender: str | None, harness: str | None
) -> list[dict[str, Any]]:
    """Add verified context only to the copy forwarded to the runner."""
    harness = _notice_harness(harness)
    if not sender or not content:
        return content
    if harness in _NOTICE_HARNESSES and not _is_harness_command(content, harness):
        return [*content, framework_text_notice_block(sender_notice(sender))]
    return content


async def session_sender_context(app: Any, conversation: Any) -> bool:
    """Keep the runtime-origin stamp scoped to active projects."""
    return await sender_context_enabled(getattr(app.state, "factory", None), conversation)
