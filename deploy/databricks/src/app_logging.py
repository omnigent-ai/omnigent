"""The Databricks app's stderr logging, kept free of side effects so tests can load it."""

from __future__ import annotations

import logging
import os
import sys

#: Lowers the stderr level on purpose, e.g. ``DEBUG`` with ``OMNIGENT_LOG_LEVEL=DEBUG``.
STDERR_LEVEL_ENV = "OMNIGENT_APP_STDERR_LEVEL"


def configure_stderr_logging() -> None:
    """
    Log to stderr at INFO and above, whatever level omnigent's own loggers are set to.

    The server sets the ``omnigent`` loggers to ``OMNIGENT_LOG_LEVEL``. Their records
    reach the root handler without passing the root's level, so the handler holds the
    level itself. :data:`STDERR_LEVEL_ENV` lowers it deliberately.
    """
    requested = os.environ.get(STDERR_LEVEL_ENV, "INFO").strip().upper()
    level = logging.getLevelName(requested)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, force=True)
    for handler in logging.getLogger().handlers:
        handler.setLevel(level if isinstance(level, int) else logging.INFO)
    if not isinstance(level, int):
        logging.getLogger("omnigent-app").warning(
            "Ignoring %s=%r: not a log level; stderr stays at INFO", STDERR_LEVEL_ENV, requested
        )
