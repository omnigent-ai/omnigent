"""Give a native session the registered features' instructions when it launches.

Native harnesses read their instructions only at launch. A feature that has text
for a session registers a :class:`SessionInstructionsProvider`. The server joins
the providers' text and adds it to the session-init message it sends the runner,
and the runner adds it to the session's own instructions when it launches, or to
each turn's composed instructions for an in-process harness if the provider opts in.

With no provider registered, nothing here reads anything, and the init message is
exactly what it was before. A provider may also offer a cheap ``applies`` check,
asked on the event loop; when no registered provider applies to a session, its init
carries no text without a worker thread or a read. A provider may also offer a
session some of Omnigent's own skills, such as ``setup-project``, which the runner
offers that session alone.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, Protocol, TypeVar

from sqlalchemy.exc import DBAPIError, DisconnectionError

from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    LaunchWindowState,
    SessionInitLaunch,
    with_launch_window,
)
from omnigent.util.http_retry import jittered_retry_delay

if TYPE_CHECKING:
    from omnigent.entities import Conversation, ConversationItem

_logger = logging.getLogger(__name__)
_clock = time.monotonic
_Read = TypeVar("_Read")


@dataclass
class SessionInstructionsRead:
    """The deferred notice from an instruction read, including its eligibility and reservation."""

    failure_notice: Callable[[], list[ConversationItem]] | None = None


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
    read: Callable[[Conversation], _Read],
    conversation: Conversation,
    deadline: float,
    cancelled: threading.Event,
) -> _Read:
    """Finish each store read before deciding whether there is time to retry it."""
    backoff = 0.1
    while True:
        try:
            return read(conversation)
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

    It may also define ``current_skills(conversation) -> Iterable[str]``: the names of
    Omnigent's own skills to offer the session, e.g. ``{"setup-project"}``, read on the
    same worker thread as its text.

    An optional ``current_instruction_texts(conversation) -> tuple[str | None, str | None]``
    replaces ``current_instructions`` and returns launch and update text in one read.
    Without it, update text is the launch text.

    An optional ``on_read_failure(conversation)`` reserves and returns a notice writer.
    Successful initialization runs that writer and broadcasts the saved items.

    A provider that sets ``for_sdk_harnesses = True`` also has its text sent as the
    init's ``sdk_session_instructions``, which in-process harnesses add to their instructions.
    Other providers' text reaches native launches only.
    """

    def current_instructions(self, conversation: Conversation) -> str | None:
        """Return this provider's text for the session, or ``None`` if it has none.

        The server calls this on a worker thread each time it initializes the
        session on a runner, so keep its reads quick and bounded.
        """
        ...


_providers: list[SessionInstructionsProvider] = []


# Set for the provider reads of one init, which run in a copied context of that worker.
_init_launch: ContextVar[SessionInitLaunch | None]
_init_launch = ContextVar("session_init_launch", default=None)


def session_init_launch() -> SessionInitLaunch | None:
    """The launch object of the init whose providers are being read, or ``None``."""
    return _init_launch.get()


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
    return _read_providers(conversation, _applying(conversation)).text


def current_session_skills(conversation: Conversation) -> frozenset[str]:
    """The skills the applying providers offer *conversation*, for its skill menu.

    Reads only the providers' skills. A provider that fails is logged and offers none.
    """
    names: set[str] = set()
    for provider in _applying(conversation):
        offered = getattr(provider, "current_skills", None)
        if offered is None:
            continue
        try:
            names.update(_skill_names(offered(conversation)))
        except Exception:
            _logger.warning(
                "Session instructions provider %s couldn't list its skills; offering none",
                type(provider).__name__,
                exc_info=True,
                extra={"session_id": conversation.id},
            )
    return frozenset(names)


def _skill_names(names: Iterable[object]) -> set[str]:
    return {name for name in names if isinstance(name, str) and name}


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


class _ProviderTexts(NamedTuple):
    """The providers' joined text and the part in-process harnesses add, each ``None`` when empty.

    :param failed: Whether any provider failed.
    :param skills: Their skills, or ``None`` when one couldn't list them.
    """

    text: str | None
    update_text: str | None
    sdk_text: str | None
    failed: bool
    skills: frozenset[str] | None


def _read_providers(
    conversation: Conversation,
    providers: list[SessionInstructionsProvider],
    *,
    retry_transient: bool = False,
    cancelled: threading.Event | None = None,
    read: SessionInstructionsRead | None = None,
) -> _ProviderTexts:
    """*providers*' text in registration order, and the part from those for SDK harnesses.

    A provider that can't list its skills still counts its text.
    """
    texts: list[str] = []
    update_texts: list[str] = []
    sdk_texts: list[str] = []
    skills: set[str] | None = set()
    failed = False
    deadline = _clock() + 5.0
    cancelled = cancelled or threading.Event()
    for provider in providers:
        if cancelled.is_set():
            return _ProviderTexts(None, None, None, True, None)
        try:
            paired: Callable[[Conversation], tuple[str | None, str | None]] | None
            paired = getattr(provider, "current_instruction_texts", None)
            if paired is not None:
                text, update_text = (
                    _read_provider(paired, conversation, deadline, cancelled)
                    if retry_transient
                    else paired(conversation)
                )
            else:
                text = (
                    _read_provider(
                        provider.current_instructions, conversation, deadline, cancelled
                    )
                    if retry_transient
                    else provider.current_instructions(conversation)
                )
                update_text = text
        except Exception:
            notify = getattr(provider, "on_read_failure", None)
            if read is not None and notify is not None:
                read.failure_notice = notify(conversation)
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
            if getattr(provider, "for_sdk_harnesses", False) is True:
                sdk_texts.append(text.strip())
        if update_text and update_text.strip():
            update_texts.append(update_text.strip())
        offered = getattr(provider, "current_skills", None)
        if offered is None or skills is None:
            continue
        try:
            skills.update(
                _skill_names(
                    _read_provider(offered, conversation, deadline, cancelled)
                    if retry_transient
                    else offered(conversation)
                )
            )
        except Exception:
            _logger.warning(
                "Session instructions provider %s couldn't list its skills; "
                "the session keeps the skills it was offered, if any",
                type(provider).__name__,
                exc_info=True,
                extra={"session_id": conversation.id},
            )
            skills = None
    return _ProviderTexts(
        "\n\n".join(texts) or None,
        "\n\n".join(update_texts) or None,
        "\n\n".join(sdk_texts) or None,
        failed,
        None if skills is None else frozenset(skills),
    )


async def session_init_payload_with_window(
    payload: dict[str, object],
    conversation: Conversation,
    *,
    store_slots: asyncio.Semaphore | None = None,
    read: SessionInstructionsRead | None = None,
) -> dict[str, object]:
    """*payload* with the providers' text and the session's current launch window.

    Every session-init body goes through this, so the window is resolved in the
    providers' read rather than taken from the label stored at start.
    """
    launch = SessionInitLaunch()
    body = await with_session_instructions(
        payload, conversation, store_slots=store_slots, launch=launch, read=read
    )
    return with_launch_window(body, launch)


async def read_session_init_payload(
    payload: dict[str, object],
    conversation: Conversation,
    *,
    store_slots: asyncio.Semaphore | None = None,
) -> tuple[dict[str, object], SessionInstructionsRead]:
    """Return the launch payload and the read outcome for successful-init completion."""
    read = SessionInstructionsRead()
    body = await session_init_payload_with_window(
        payload, conversation, store_slots=store_slots, read=read
    )
    return body, read


async def session_init_launch_window(
    conversation: Conversation,
    *,
    store_slots: asyncio.Semaphore | None = None,
) -> SessionInitLaunch:
    """The launch state of *conversation* now, read by the providers as its init is."""
    launch = SessionInitLaunch()
    await with_session_instructions(
        {SESSION_INIT_PAYLOAD_KEY: {}}, conversation, store_slots=store_slots, launch=launch
    )
    if launch.permission_error is not None:
        raise launch.permission_error
    return launch


async def with_session_instructions(
    payload: dict[str, object],
    conversation: Conversation,
    *,
    store_slots: asyncio.Semaphore | None = None,
    launch: SessionInitLaunch | None = None,
    read: SessionInstructionsRead | None = None,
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
    :param launch: Filled by the providers during the same read, e.g. the window a
        Factory session launches with. Not touched when no provider applies.
    :returns: *payload*, or a copy whose envelope carries ``session_instructions`` and
        ``session_skills``, the providers' offered skills, kept and cleared alike. It also
        carries ``sdk_session_instructions`` when providers for SDK harnesses have text,
        and ``session_update_instructions`` when update text differs from launch text.
    """
    envelope = payload.get(SESSION_INIT_PAYLOAD_KEY)
    if not _providers or not isinstance(envelope, dict):
        return payload
    applying = _applying(conversation)
    if launch is not None and not applying:
        # No provider reads this session, so the Factory window is off for it.
        launch.state = LaunchWindowState.DISABLED
    text: str | None = None
    update_text: str | None = None
    sdk_text: str | None = None
    skills: frozenset[str] | None = frozenset()
    if applying:
        async with store_slots or nullcontext():
            cancelled = threading.Event()
            token = _init_launch.set(launch)
            try:
                text, update_text, sdk_text, failed, skills = await asyncio.to_thread(
                    _read_providers,
                    conversation,
                    applying,
                    retry_transient=True,
                    cancelled=cancelled,
                    read=read,
                )
            finally:
                _init_launch.reset(token)
                cancelled.set()
        if failed:
            return payload
    if launch is not None and launch.state is LaunchWindowState.UNREAD:
        # The Factory provider didn't read this session, so its window is off.
        launch.state = LaunchWindowState.DISABLED
    instructions = text or ""
    # A failed skills read leaves only that field out, so the runner keeps its skills.
    offered = {} if skills is None else {"session_skills": sorted(skills)}
    updated = {**envelope, "session_instructions": instructions, **offered}
    updated.pop("session_update_instructions", None)
    if (update_text or "") != instructions:
        updated["session_update_instructions"] = update_text or ""
    # Left out when empty, so an init with no such text is what it was before the field.
    updated.pop("sdk_session_instructions", None)
    if sdk_text:
        updated["sdk_session_instructions"] = sdk_text
    return {**payload, SESSION_INIT_PAYLOAD_KEY: updated}
