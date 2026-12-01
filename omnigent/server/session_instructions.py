"""Deliver a running native session's changed instructions with its next message.

Native harnesses read their instructions only at launch. A feature whose
instructions can change while a session runs registers a
:class:`SessionInstructionsProvider`. Then, each time the server forwards a user
message to a native session on a runner that supports it, it asks the providers
for the session's current text and attaches the session's nonce, plus the text if
it changed since it was last delivered. The runner delivers it (see
:mod:`omnigent.runtime.instructions_notice`). A launching or resuming session gets
the same text, with its update note, from :func:`startup_session_instructions`; its
runner confirms the launch included it with :func:`confirm_session_instructions`.

With no provider registered, nothing here runs: no store reads or writes, and the
forwarded message is unchanged.

Per-session state lives in server-owned conversation labels, so it survives runner
restarts and is shared across server replicas: the session's nonce, and a digest
of the text last delivered, so an unchanged text isn't sent again. A provider that
also puts its text into a session's launch instructions should call
:func:`record_session_instructions_delivered` there, and put
:func:`~omnigent.runtime.instructions_notice.update_channel_note` with
:func:`session_instructions_nonce` into the launch text too, so a launch or resume
isn't followed by the same text again.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from omnigent.runtime.instructions_notice import UPDATED_NOTICE, update_channel_note
from omnigent.stores.conversation_store import INSTRUCTIONS_LABEL_PREFIX

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores import ConversationStore

#: Prefix of the server-owned labels below. Clients can't set them or read them,
#: and forks don't copy them.
LABEL_PREFIX = INSTRUCTIONS_LABEL_PREFIX
NONCE_LABEL = f"{LABEL_PREFIX}nonce"
DELIVERED_LABEL = f"{LABEL_PREFIX}delivered_sha256"

_NONCE = re.compile(r"[0-9a-f]{32}")


class SessionInstructionsProvider(Protocol):
    """A source of instructions that can change while a session runs."""

    def current_instructions(self, conversation: Conversation) -> str | None:
        """The session's current text from this provider, or ``None`` when it has none.

        Called from a worker thread for each forwarded user message, so keep it to
        bounded reads.
        """
        ...


_providers: list[SessionInstructionsProvider] = []


def register_session_instructions_provider(
    provider: SessionInstructionsProvider,
) -> Callable[[], None]:
    """Register *provider*; returns a function that unregisters it."""
    _providers.append(provider)

    def unregister() -> None:
        if provider in _providers:
            _providers.remove(provider)

    return unregister


def has_session_instructions_providers() -> bool:
    """Whether any provider is registered; when not, callers skip all instructions work."""
    return bool(_providers)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def current_session_instructions(conversation: Conversation) -> str | None:
    """The providers' current text for *conversation*, joined, or ``None`` when none has any."""
    texts = [
        text.strip()
        for provider in tuple(_providers)
        if (text := provider.current_instructions(conversation)) and text.strip()
    ]
    return "\n\n".join(texts) or None


def session_instructions_nonce(
    conversation_store: ConversationStore, conversation: Conversation
) -> str:
    """The session's update nonce, created and stored on first use.

    Created only if absent, under the conversation's row lock, so a concurrent launch
    or forward gets the same nonce rather than overwriting it.
    """
    nonce = (conversation.labels or {}).get(NONCE_LABEL)
    if nonce is not None and _NONCE.fullmatch(nonce):
        return nonce
    return conversation_store.set_label_if_absent(
        conversation.id,
        NONCE_LABEL,
        secrets.token_hex(16),
        keep=lambda stored: _NONCE.fullmatch(stored) is not None,
    )


def record_session_instructions_delivered(
    conversation_store: ConversationStore, session_id: str, text: str
) -> None:
    """Record that the session was given *text*, so it isn't sent again until it changes."""
    conversation_store.set_labels(session_id, {DELIVERED_LABEL: _digest(text)})


@dataclass(frozen=True)
class LaunchInstructions:
    """What a launching session adds to its instructions.

    :param text: The providers' text, then the session's update note.
    :param digest: What the runner confirms once its launch includes *text*.
    """

    text: str
    digest: str


def startup_session_instructions(
    conversation_store: ConversationStore, conversation: Conversation
) -> LaunchInstructions | None:
    """The providers' text for a launching native session, then its update note.

    Records nothing as delivered: the runner confirms that with
    :func:`confirm_session_instructions` once the launch includes the text, so a lost
    answer costs a repeat with the next message, never the text. ``None``, writing
    nothing, when no provider has text, so the launch instructions stay unchanged.
    """
    text = current_session_instructions(conversation)
    if text is None:
        return None
    nonce = session_instructions_nonce(conversation_store, conversation)
    return LaunchInstructions(f"{text}\n\n{update_channel_note(nonce)}", _digest(text))


def confirm_session_instructions(
    conversation_store: ConversationStore, conversation: Conversation, digest: str
) -> bool:
    """Record that the session's launch included the current text, if *digest* is its.

    A text that changed since the launch fetched it isn't recorded, so the next message
    carries the new one.

    :returns: Whether it was recorded.
    """
    text = current_session_instructions(conversation)
    if text is None or _digest(text) != digest:
        return False
    record_session_instructions_delivered(conversation_store, conversation.id, text)
    return True


@dataclass(frozen=True)
class PendingInstructions:
    """What to attach to one forwarded message.

    :param field: The forwarded-message value: ``{"nonce": ..., "update": text | None}``.
    :param changed_text: The text to record as delivered once the runner accepts the
        message, or ``None`` when it was already delivered.
    """

    field: dict[str, str | None]
    changed_text: str | None


def pending_instructions(
    conversation_store: ConversationStore,
    conversation: Conversation,
    *,
    runner_supported: bool,
) -> PendingInstructions | None:
    """The instructions to attach to a message forwarded to *conversation*, or ``None``.

    ``None`` without reading anything when no provider is registered or the runner
    can't deliver them, and when no provider has text for a session whose channel
    was never opened. Two forwards racing on one change may both carry it; that's
    harmless, since both carry the same text.
    """
    if not _providers or not runner_supported:
        return None
    text = current_session_instructions(conversation)
    if text is None:
        # A session whose channel was opened keeps defusing typed tags.
        nonce = (conversation.labels or {}).get(NONCE_LABEL)
        if nonce is None or not _NONCE.fullmatch(nonce):
            return None
        return PendingInstructions(field={"nonce": nonce, "update": None}, changed_text=None)
    nonce = session_instructions_nonce(conversation_store, conversation)
    changed = (conversation.labels or {}).get(DELIVERED_LABEL) != _digest(text)
    return PendingInstructions(
        field={"nonce": nonce, "update": UPDATED_NOTICE + text if changed else None},
        changed_text=text if changed else None,
    )
