"""Request activity records: one OpenTelemetry log record per user-driven operation.

The server writes a record when a session is created, an input is submitted, a
turn completes, a comment is created, a file is uploaded, a shell command runs,
or a session's permission or model is set. Each record is emitted on the
``omnigent.request_activity`` logger with an ``omnigent.*`` event name and typed
attributes, and goes wherever the process's OpenTelemetry logger provider sends
it, such as the OTLP exporter that :func:`omnigent.runtime.telemetry.init` sets up.

Off by default. A record is emitted only when :func:`request_activity_enabled`
says so: the ``OMNIGENT_TELEMETRY_ENABLED`` master opt-in is on, the server's
``request_activity_records`` feature is on, and the logger provider would record
it (``Logger.enabled()``). The feature is read live from the server's flags, so
turning it off takes effect without a restart. Call sites check it before they
prepare a record's attributes, so a server with the feature off, or with no
logger provider, does no extra work beyond that check. Emitting checks the
feature again, so a record prepared before it was turned off is dropped.

Emitting never raises: telemetry must not perturb request handling.

Attributes hold plain values. A ``None`` attribute is left off the record, so an
unknown value stays unknown rather than becoming 0 or "".
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

from omnigent.runtime.telemetry import telemetry_enabled
from omnigent.server.feature_flags import request_activity_records_enabled

if TYPE_CHECKING:
    from opentelemetry._logs import Logger

_logger = logging.getLogger(__name__)

REQUEST_ACTIVITY_LOGGER_NAME = "omnigent.request_activity"

# Event names, one per operation.
SESSION_CREATED = "omnigent.session.created"
EVENT_CREATED = "omnigent.event.created"
# Written when the turn a request started finishes, not once per request.
TURN_COMPLETED = "omnigent.turn.completed"
COMMENT_CREATED = "omnigent.comment.created"
FILE_UPLOADED = "omnigent.file.uploaded"
SHELL_RUN = "omnigent.shell.run"
SESSION_PERMISSION_SET = "omnigent.session.permission.set"
SESSION_MODEL_SET = "omnigent.session.model.set"

AttributeValue = str | bool | int | float


@functools.cache
def _request_activity_logger() -> Logger | None:
    """The request activity logger, or ``None`` when the installed
    ``opentelemetry-api`` has no ``Logger.enabled()`` (added in 1.45).

    Cached: before a logger provider is installed this is the API's proxy
    logger, which starts forwarding once one is set.
    """
    from opentelemetry._logs import get_logger

    logger = get_logger(REQUEST_ACTIVITY_LOGGER_NAME)
    if not callable(getattr(logger, "enabled", None)):
        _logger.warning(
            "request activity records need opentelemetry-api 1.45 or newer; "
            "the request_activity_records feature has no effect"
        )
        return None
    return logger


def _records_on() -> bool:
    """Whether telemetry is opted in and the ``request_activity_records`` feature is on now."""
    return telemetry_enabled() and request_activity_records_enabled()


def request_activity_enabled(event_name: str) -> bool:
    """Return whether a record named *event_name* would be emitted.

    ``False`` unless ``OMNIGENT_TELEMETRY_ENABLED`` and the live
    ``request_activity_records`` feature are both on and the logger provider would
    record it. Call sites check this before preparing attributes. Never raises.
    """
    try:
        if not _records_on():
            return False
        logger = _request_activity_logger()
        return logger is not None and bool(logger.enabled(event_name=event_name))
    except Exception:  # telemetry must never break the request
        _logger.debug("request activity: enabled check failed", exc_info=True)
        return False


def emit_request_activity(
    event_name: str, attributes: Mapping[str, AttributeValue | None]
) -> None:
    """Emit one request activity record. ``None`` attributes are left off.

    Call only after :func:`request_activity_enabled` returned ``True`` for
    *event_name*. The feature is checked again here, so a record whose request
    was in flight when it was turned off is not written. Never raises.
    """
    try:
        if not _records_on():
            return
        logger = _request_activity_logger()
        if logger is None:
            return
        from opentelemetry._logs import SeverityNumber

        logger.emit(
            event_name=event_name,
            severity_number=SeverityNumber.INFO,
            attributes={key: value for key, value in attributes.items() if value is not None},
        )
    except Exception:  # telemetry must never break the request
        _logger.warning("request activity: emit failed for %s", event_name, exc_info=True)
