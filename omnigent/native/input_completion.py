"""Optional, process-local observers for exact native input completion evidence."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping

ARMED_MARKER = "factory-input-completion.armed"
_observers: dict[str, Callable[[str, Mapping[str, object]], object]] = {}
_opener_observers: dict[str, Callable[[str, Mapping[str, object]], object]] = {}
_logger = logging.getLogger(__name__)


def arm(session_id: str, observer: Callable[[str, Mapping[str, object]], object]) -> None:
    _observers[session_id] = observer


def disarm(session_id: str) -> None:
    _observers.pop(session_id, None)


def arm_opener(session_id: str, observer: Callable[[str, Mapping[str, object]], object]) -> None:
    """Subscribe to native opener receipts without changing completion observers."""
    _opener_observers[session_id] = observer


def disarm_opener(session_id: str) -> None:
    """Release this runner's native opener subscription."""
    _opener_observers.pop(session_id, None)


def armed(session_id: str) -> bool:
    return session_id in _observers or session_id in _opener_observers


def observe(session_id: str, kind: str, evidence: Mapping[str, object]) -> object:
    observer = _observers.get(session_id)
    if observer is not None and not kind.startswith("native_"):
        try:
            observer(kind, evidence)
        except Exception:
            _logger.exception("Native completion evidence was lost; retaining the cap")
    opener_observer = _opener_observers.get(session_id)
    if opener_observer is not None:
        try:
            return opener_observer(kind, evidence)
        except Exception:
            _logger.exception("Native opener evidence was lost; retaining legacy attribution")
    return None
