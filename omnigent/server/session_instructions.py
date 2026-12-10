"""Give a native session the registered features' instructions when it launches.

Native harnesses read their instructions only at launch. A feature that has text
for a session registers a :class:`SessionInstructionsProvider`. The server joins
the providers' text and adds it to the session-init message it sends the runner,
and the runner adds it to the session's own instructions when it launches.

With no provider registered, nothing here reads anything, and the init message is
exactly what it was before. A provider may also offer a cheap ``applies`` check,
asked on the event loop; when no registered provider applies to a session, its init
carries no text without a worker thread or a read.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.exc import DBAPIError, DisconnectionError

from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.util.http_retry import jittered_retry_delay

if TYPE_CHECKING:
    from omnigent.entities import Conversation

_logger = logging.getLogger(__name__)
_clock = time.monotonic


def _pause(seconds: float, cancelled: threading.Event) -> None:
    """Wake a store retry's backoff as soon as its init is cancelled."""
    cancelled.wait(seconds)


def _transient_store_error(error: Exception) -> bool:
    """Recognize lost connections and documented lock, restart, or retry conditions."""
    if isinstance(error, (ConnectionError, DisconnectionError)):
        return True
    if isinstance(error, DBAPIError) and error.connection_invalidated:
        return True
    original = error.orig if isinstance(error, DBAPIError) else error
    sqlite_code = getattr(original, "sqlite_errorcode", None)
    if isinstance(original, sqlite3.OperationalError) and isinstance(sqlite_code, int):
        return sqlite_code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if state in {
        "08000",
        "08001",
        "08003",
        "08006",
        "08007",
        "40001",
        "40P01",
        "53300",
        "57P01",
        "57P02",
        "57P03",
    }:
        return True
    # MySQL lock conflicts and lost/refused connections have stable numeric codes.
    arguments = getattr(original, "args", ())
    return (
        isinstance(error, DBAPIError)
        and bool(arguments)
        and arguments[0]
        in (
            1040,
            1205,
            1213,
            2002,
            2003,
            2006,
            2013,
        )
    )


def _read_provider(
    provider: SessionInstructionsProvider,
    conversation: Conversation,
    deadline: float,
    cancelled: threading.Event,
) -> str | None:
    """Finish each store read before deciding whether there is time to retry it."""
    backoff = 0.1
    while True:
        try:
            return provider.current_instructions(conversation)
        except Exception as error:
            if cancelled.is_set() or not _transient_store_error(error):
                raise
            remaining = deadline - _clock()
            delay = jittered_retry_delay(None, backoff=backoff, max_delay=remaining)
            if delay is None or delay >= remaining:
                raise
            _pause(delay, cancelled)
            if cancelled.is_set() or _clock() >= deadline:
                raise
            backoff = min(backoff * 2, 0.5)


class SessionInstructionsProvider(Protocol):
    """A feature's source of instructions for the sessions it applies to.

    A provider may also define ``applies(conversation) -> bool``: whether it could have
    text for the session at all. The server asks it on the event loop before any worker
    thread, so it must read nothing, only in-memory state such as a feature flag. A
    provider without it, or whose check raises, applies to every session.
    """

    def current_instructions(self, conversation: Conversation) -> str | None:
        """Return this provider's text for the session, or ``None`` if it has none.

        The server calls this on a worker thread each time it initializes the
        session on a runner, so keep its reads quick and bounded.
        """
        ...


_providers: list[SessionInstructionsProvider] = []


def register_session_instructions_provider(
    provider: SessionInstructionsProvider,
) -> Callable[[], None]:
    """Register *provider*, and return a function that unregisters it."""
    _providers.append(provider)

    def unregister() -> None:
        if provider in _providers:
            _providers.remove(provider)

    return unregister


def has_session_instructions_providers() -> bool:
    """Return whether any provider is registered."""
    return bool(_providers)


def current_session_instructions(conversation: Conversation) -> str | None:
    """Return the providers' text for *conversation*, joined in registration order.

    Returns ``None`` when no provider has text. A provider that fails is logged
    and skipped, so it can't stop the launch.
    """
    return _read_providers(conversation, _applying(conversation))[0]


def _applies(provider: SessionInstructionsProvider, conversation: Conversation) -> bool:
    """Whether *provider* could have text for *conversation*, by its own cheap check."""
    check = getattr(provider, "applies", None)
    if check is None:
        return True
    try:
        return bool(check(conversation))
    except Exception:
        # Read it, so its own read decides, and a failure there keeps the runner's text.
        _logger.warning(
            "Session instructions provider %s couldn't say whether it applies; reading it",
            type(provider).__name__,
            exc_info=True,
            extra={"session_id": conversation.id},
        )
        return True


def _applying(conversation: Conversation) -> list[SessionInstructionsProvider]:
    """The registered providers that apply to *conversation*, in registration order."""
    return [provider for provider in tuple(_providers) if _applies(provider, conversation)]


def _read_providers(
    conversation: Conversation,
    providers: list[SessionInstructionsProvider],
    *,
    retry_transient: bool = False,
    cancelled: threading.Event | None = None,
) -> tuple[str | None, bool]:
    """*providers*' joined text, or ``None``, and whether any provider failed."""
    texts: list[str] = []
    failed = False
    deadline = _clock() + 5.0
    cancelled = cancelled or threading.Event()
    for provider in providers:
        if cancelled.is_set():
            return None, True
        try:
            text = (
                _read_provider(provider, conversation, deadline, cancelled)
                if retry_transient
                else provider.current_instructions(conversation)
            )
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

    The providers are read on a worker thread, never on the event loop, and only when
    one applies to *conversation* (see :class:`SessionInstructionsProvider`); when none
    does, there's no thread and no read, and the field is ``""``. The runner
    keeps the text until an init changes it: ``""`` clears it, and an envelope
    without the field leaves it. So the field carries the text, or ``""`` when no
    provider has any, but it's left out when any provider failed, so the runner
    keeps its last complete text rather than a part of it. With no provider
    registered, *payload* itself comes back unread. Transient store failures may
    retry within five seconds in the same worker. Cancelling the init stops further retries.

    :param payload: A body from
        :func:`~omnigent.runner.session_init_protocol.build_runner_session_init_payload`.
    :param conversation: The session being initialized.
    :param store_slots: The caller's limit on concurrent store reads, if it has one.
    :returns: *payload*, or a copy whose envelope carries ``session_instructions``.
    """
    envelope = payload.get(SESSION_INIT_PAYLOAD_KEY)
    if not _providers or not isinstance(envelope, dict):
        return payload
    applying = _applying(conversation)
    text: str | None = None
    if applying:
        async with store_slots or nullcontext():
            cancelled = threading.Event()
            try:
                text, failed = await asyncio.to_thread(
                    _read_providers,
                    conversation,
                    applying,
                    retry_transient=True,
                    cancelled=cancelled,
                )
            finally:
                cancelled.set()
        if failed:
            return payload
    instructions = text or ""
    return {
        **payload,
        SESSION_INIT_PAYLOAD_KEY: {**envelope, "session_instructions": instructions},
    }
