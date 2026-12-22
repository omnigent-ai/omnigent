"""Desktop notifications that programs in a terminal raise with OSC 9 or OSC 777.

The terminal's PTY relay parses them (see :mod:`omnigent.terminals.program_status`)
and appends each one to a small spool file in the terminal's private directory.
:class:`ProgramNotificationForwarder` drains those spools on the runner and hands
each notification to a publisher, which turns it into an Inbox item.

Spool contents come from the terminal's programs, so every reader treats them as
untrusted: sizes are bounded, fields are re-validated, and links are not followed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from omnigent.terminals.program_status import (
    MAX_BODY_CHARS,
    MAX_TITLE_CHARS,
    SPOOL_LIMIT_BYTES,
    ProgramNotification,
    clean_notification_text,
)

_logger = logging.getLogger(__name__)

# How often the forwarder drains the spools it watches, in seconds.
FORWARD_INTERVAL_S = 1.0


def drain_notifications(path: Path) -> list[ProgramNotification]:
    """Take every notification queued in the spool at *path*, oldest first.

    The spool is renamed before it is read, so the relay starts a new file for
    notifications that arrive meanwhile. Malformed lines are skipped.
    """
    draining = path.with_name(path.name + ".draining")
    try:
        path.rename(draining)
    except OSError:
        return []
    try:
        fd = os.open(draining, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        with contextlib.suppress(OSError):
            draining.unlink()
        return []
    try:
        data = os.read(fd, SPOOL_LIMIT_BYTES * 2)
    except OSError:
        data = b""
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            draining.unlink()
    notifications: list[ProgramNotification] = []
    for raw_line in data.splitlines():
        try:
            record = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        body, title = record.get("body"), record.get("title")
        if not isinstance(body, str) or not (title is None or isinstance(title, str)):
            continue
        clean_body = clean_notification_text(body, MAX_BODY_CHARS)
        clean_title = (
            (clean_notification_text(title, MAX_TITLE_CHARS) or None)
            if title is not None
            else None
        )
        if clean_body or clean_title:
            notifications.append(ProgramNotification(body=clean_body, title=clean_title))
    return notifications


@dataclass(frozen=True)
class NotificationSource:
    """The terminal a notification came from."""

    conversation_id: str
    terminal_name: str
    session_key: str


NotificationPublisher = Callable[[NotificationSource, ProgramNotification], None]


class ProgramNotificationForwarder:
    """Drain the spools of watched terminals and publish what they hold.

    It runs one daemon thread, started by the first :meth:`watch` and stopped
    once nothing is watched, so a runner with no notifying terminal does no work.
    Within one pass only a terminal's newest notification is published: the
    Inbox keeps one unread item per terminal anyway.
    """

    def __init__(
        self, publish: NotificationPublisher, *, interval_s: float = FORWARD_INTERVAL_S
    ) -> None:
        """
        :param publish: Called from the forwarder thread with each notification;
            it must hand the work to its own loop and return quickly.
        :param interval_s: Seconds between passes.
        """
        self._publish = publish
        self._interval_s = interval_s
        self._watched: dict[NotificationSource, Path] = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def watch(self, source: NotificationSource, spool: Path) -> None:
        """Start forwarding the notifications of *source* from *spool*."""
        with self._lock:
            self._watched[source] = spool
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="terminal-notifications", daemon=True
                )
                self._thread.start()

    def unwatch(self, source: NotificationSource) -> None:
        """Stop forwarding *source*, publishing what its spool still holds."""
        with self._lock:
            spool = self._watched.pop(source, None)
        if spool is not None:
            self._forward(source, spool)

    def unwatch_conversation(self, conversation_id: str) -> None:
        """Stop forwarding every terminal of *conversation_id*."""
        with self._lock:
            sources = [s for s in self._watched if s.conversation_id == conversation_id]
        for source in sources:
            self.unwatch(source)

    def stop(self) -> None:
        """Stop forwarding everything; the thread exits after its current pass."""
        with self._lock:
            self._watched.clear()
        self._wake.set()

    def drain_once(self) -> None:
        """Run one pass over every watched spool."""
        with self._lock:
            watched = list(self._watched.items())
        for source, spool in watched:
            self._forward(source, spool)

    def _forward(self, source: NotificationSource, spool: Path) -> None:
        notifications = drain_notifications(spool)
        if not notifications:
            return
        try:
            self._publish(source, notifications[-1])
        except Exception:
            _logger.warning("Terminal notification publish failed", exc_info=True)

    def _run(self) -> None:
        while True:
            self._wake.wait(self._interval_s)
            self._wake.clear()
            self.drain_once()
            with self._lock:
                if not self._watched:
                    self._thread = None
                    return
