"""Make the runner process unreadable to other same-user processes on Linux.

With ``PR_SET_DUMPABLE`` cleared, ``/proc/<pid>/environ``, ``/proc/<pid>/mem``
and ptrace attach to the process are refused to every process except root. A
runner keeps its secrets in memory after the handoff, so this closes that read.
Only runners call this. The server must stay dumpable: the local-server
orphan cleanup reads the listener's environment and working directory.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from collections.abc import Mapping

from omnigent.runner.identity import RUNNER_DUMPABLE_OPT_OUT_ENV_VAR

_logger = logging.getLogger(__name__)
_PR_SET_DUMPABLE = 4


def harden_runner_process(environ: Mapping[str, str] | None = None) -> bool:
    """Clear the dumpable flag on Linux, unless the debugging opt-out is set.

    :param environ: Environment to read the opt-out from; defaults to ``os.environ``.
    :returns: ``True`` when the flag was cleared, ``False`` when it was left set
        (opt-out, non-Linux, or the syscall failed).
    """
    source = os.environ if environ is None else environ
    if source.get(RUNNER_DUMPABLE_OPT_OUT_ENV_VAR) == "1":
        _logger.warning(
            "runner left dumpable at its own request (%s=1); same-user processes can read its "
            "environment and memory",
            RUNNER_DUMPABLE_OPT_OUT_ENV_VAR,
        )
        return False
    if not sys.platform.startswith("linux"):
        _logger.info("runner dumpable flag is Linux-only; not applied on %s", sys.platform)
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        result = libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
    except (OSError, AttributeError):
        _logger.warning("could not clear the runner dumpable flag", exc_info=True)
        return False
    if result != 0:
        _logger.warning("prctl(PR_SET_DUMPABLE, 0) failed: errno %d", ctypes.get_errno())
        return False
    return True
