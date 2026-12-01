"""Give a native session the registered features' instructions when it launches.

Native harnesses read their instructions only at launch. A feature that has text
for a session registers a :class:`SessionInstructionsProvider`; the server then
adds the providers' joined text to the session-init message it sends the runner,
and the runner's native launch adds it to the session's own instructions.

With no provider registered, nothing here reads anything, and the init message is
exactly what it was before.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Protocol

from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation

_logger = logging.getLogger(__name__)


class SessionInstructionsProvider(Protocol):
    """A feature's source of instructions for the sessions it applies to."""

    def current_instructions(self, conversation: Conversation) -> str | None:
        """The session's text from this provider, or ``None`` when it has none.

        Called from a worker thread each time the server initializes the session
        on a runner, so keep it to bounded reads.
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


def current_session_instructions(conversation: Conversation) -> str | None:
    """The providers' text for *conversation*, in registration order, or ``None``.

    A provider that fails is logged and skipped, so it can't stop the launch.
    """
    return _read_providers(conversation)[0]


def _read_providers(conversation: Conversation) -> tuple[str | None, bool]:
    """The providers' joined text, or ``None``, and whether any provider failed."""
    texts: list[str] = []
    failed = False
    for provider in tuple(_providers):
        try:
            text = provider.current_instructions(conversation)
        except Exception:
            _logger.warning(
                "Session instructions provider %s failed; "
                "the session keeps its previous instructions, if any",
                type(provider).__name__,
                exc_info=True,
                extra={"session_id": conversation.id},
            )
            failed = True
            continue
        if text and text.strip():
            texts.append(text.strip())
    return "\n\n".join(texts) or None, failed


async def with_session_instructions(
    payload: dict[str, object],
    conversation: Conversation,
    *,
    store_slots: asyncio.Semaphore | None = None,
) -> dict[str, object]:
    """Add the providers' text for *conversation* to a session-init *payload*.

    The providers are read on a worker thread, never on the event loop. The runner
    keeps the text until an init changes it: ``""`` clears it, and an envelope
    without the field leaves it. So the field carries the text, or ``""`` when no
    provider has any, but it's left out when any provider failed, so the runner
    keeps its last complete text rather than a part of it. With no provider
    registered, *payload* itself comes back unread.

    :param payload: A body from
        :func:`~omnigent.runner.session_init_protocol.build_runner_session_init_payload`.
    :param conversation: The session being initialized.
    :param store_slots: The caller's bound on concurrent store reads, if it has one.
    :returns: *payload*, or a copy whose envelope carries ``session_instructions``.
    """
    envelope = payload.get(SESSION_INIT_PAYLOAD_KEY)
    if not _providers or not isinstance(envelope, dict):
        return payload
    async with store_slots or nullcontext():
        text, failed = await asyncio.to_thread(_read_providers, conversation)
    if failed:
        return payload
    instructions = text or ""
    return {
        **payload,
        SESSION_INIT_PAYLOAD_KEY: {**envelope, "session_instructions": instructions},
    }
