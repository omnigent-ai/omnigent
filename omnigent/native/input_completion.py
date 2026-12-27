"""Optional, process-local observers for exact native input completion evidence."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping

ARMED_MARKER = "factory-input-completion.armed"
_observers: dict[str, Callable[[str, Mapping[str, object]], None]] = {}
_logger = logging.getLogger(__name__)


def arm(session_id: str, observer: Callable[[str, Mapping[str, object]], None]) -> None:
    _observers[session_id] = observer


def disarm(session_id: str) -> None:
    _observers.pop(session_id, None)


def armed(session_id: str) -> bool:
    return session_id in _observers


def observe(session_id: str, kind: str, evidence: Mapping[str, object]) -> None:
    observer = _observers.get(session_id)
    if observer is not None:
        try:
            observer(kind, evidence)
        except Exception:
            _logger.exception("Native completion evidence was lost; retaining the cap")
