"""Thread-pool behavior when a host temporarily cannot start more threads."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

_logger = logging.getLogger(__name__)


class ResourceTolerantThreadPoolExecutor(ThreadPoolExecutor):
    """Allow existing workers to drain the queue when the host cannot add one."""

    _growth_warning_reported = False

    def _adjust_thread_count(self) -> None:
        try:
            super()._adjust_thread_count()
        except RuntimeError as exc:
            if str(exc) != "can't start new thread" or not any(
                thread.is_alive() for thread in self._threads
            ):
                raise
            # submit already queued the work; a live worker can take it next.
            if not self._growth_warning_reported:
                self._growth_warning_reported = True
                _logger.warning(
                    "Thread pool could not add a worker; queued jobs will use its existing workers"
                )
