"""The server's stderr log levels, shared by the Databricks app's entry point and startup.

The server sets the ``omnigent`` loggers to ``OMNIGENT_LOG_LEVEL``. Their records reach
the root logger's handlers without passing the root's own level, so a stderr handler
with no level of its own passes DEBUG through. These helpers give it a level.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping

#: Lowers the app's stderr level on purpose, e.g. ``DEBUG`` with ``OMNIGENT_LOG_LEVEL=DEBUG``.
STDERR_LEVEL_ENV = "OMNIGENT_APP_STDERR_LEVEL"
#: Set by the Databricks Apps runtime, so it marks the deployed app.
APP_NAME_ENV = "DATABRICKS_APP_NAME"

_logger = logging.getLogger(__name__)


def stderr_level(environ: Mapping[str, str] = os.environ) -> int:
    """The level the app's stderr holds: INFO unless :data:`STDERR_LEVEL_ENV` names another."""
    requested = environ.get(STDERR_LEVEL_ENV, "INFO").strip().upper()
    level = logging.getLevelName(requested)
    if isinstance(level, int):
        return level
    _logger.warning(
        "Ignoring %s=%r: not a log level; stderr stays at INFO", STDERR_LEVEL_ENV, requested
    )
    return logging.INFO


def hold_stderr_handlers(level: int) -> int:
    """Give the root logger's stderr handlers *level*; returns how many there were."""
    held = 0
    for handler in logging.getLogger().handlers:
        if (
            isinstance(handler, logging.StreamHandler)
            and not isinstance(handler, logging.FileHandler)
            and handler.stream in (sys.stderr, sys.__stderr__)
        ):
            handler.setLevel(level)
            held += 1
    return held


def configure_stderr_logging() -> None:
    """Log to stderr at INFO and above, as the Databricks app's entry point starts."""
    level = stderr_level()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, force=True)
    hold_stderr_handlers(level)


def apply_server_log_levels(environ: Mapping[str, str] = os.environ) -> None:
    """Set the ``omnigent`` loggers to ``OMNIGENT_LOG_LEVEL``; on a Databricks app, hold stderr.

    Local servers keep their stderr as configured.
    """
    level_name = environ.get("OMNIGENT_LOG_LEVEL", "INFO").upper()
    logging.getLogger("omnigent").setLevel(getattr(logging, level_name, logging.INFO))
    if not environ.get(APP_NAME_ENV, "").strip():
        return
    level = stderr_level(environ)
    held = hold_stderr_handlers(level)
    _logger.info(
        "Databricks app: stderr held at %s on %d handler(s); %s changes it",
        logging.getLevelName(level),
        held,
        STDERR_LEVEL_ENV,
    )
