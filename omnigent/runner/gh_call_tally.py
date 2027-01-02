"""Count the ``gh`` processes the panel starts, by command, host and caller.

Set ``OMNIGENT_GH_CALL_TALLY=1`` and the host logs one line, at most every
:data:`TALLY_LOG_SECONDS`, with what it ran since the last line. Unset, a call
costs one environment read: no timer runs and nothing is kept.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from contextvars import Context, ContextVar
from typing import Any

_logger = logging.getLogger(__name__)

TALLY_ENV = "OMNIGENT_GH_CALL_TALLY"
TALLY_LOG_SECONDS = 300.0
# Callers named per call: the nearest frames above the ``gh`` helpers, innermost first.
_CALLER_DEPTH = 3
# Modules whose functions name a caller; others, such as thread pools, are passed over.
CALLER_MODULES: tuple[str, ...] = ("omnigent.",)
# Generic plumbing a caller is named past, so the name says who wanted the call.
_PLUMBING = frozenset(
    {
        "_gh",
        "_gh_pr_view",
        "_pr_json",
        "_pr_json_write",
        "_pr_api",
        "_graphql",
        "_query",
        "_listed_accounts",
        "_read_accounts",
        "_shared_accounts",
        "_list_accounts",
        "record",
        # Run reads on worker threads; the reads' own callers are named past them.
        "_side_by_side",
        "_commit_pulls_lookup",
        "_repo_view_probe",
    }
)
# ``gh`` commands whose second word names what they do, e.g. ``pr view``.
_GROUPS = frozenset({"auth", "pr", "repo", "issue", "release", "run", "workflow"})
# Options of ``gh api`` that take a value, so the endpoint isn't mistaken for one.
_API_VALUED = frozenset(
    {
        "--hostname",
        "-X",
        "--method",
        "-f",
        "--raw-field",
        "-F",
        "--field",
        "-H",
        "--header",
        "--input",
        "--cache",
        "-q",
        "--jq",
        "-t",
        "--template",
        "-p",
        "--preview",
    }
)

TallyKey = tuple[str, str | None, str]


def gh_command(argv: Sequence[str]) -> tuple[str, str | None]:
    """Name a ``gh`` call by its command and the host it is for.

    :param argv: The arguments after ``gh``.
    :returns: ``(command, host)``, e.g. ``("pr view", "github.com")``. ``gh api`` reads as
        ``api graphql`` or ``api rest``. ``host`` comes from ``--hostname``, ``-h`` or a
        ``-R host/owner/repo``, else ``None``.
    """
    words = list(argv)
    first = words[0] if words else ""
    if first == "api":
        command = "api rest"
        index = 1
        while index < len(words):
            word = words[index]
            if word in _API_VALUED:
                index += 2
                continue
            if not word.startswith("-"):
                command = "api graphql" if word == "graphql" else "api rest"
                break
            index += 1
    elif first in _GROUPS and len(words) > 1:
        command = f"{first} {words[1]}"
    else:
        command = first
    return command, _host(words)


def _host(words: list[str]) -> str | None:
    for flag in ("--hostname", "-h"):
        if flag in words[:-1]:
            return words[words.index(flag) + 1].lower()
    if "-R" in words[:-1]:
        parts = words[words.index("-R") + 1].split("/")
        if len(parts) == 3:
            return parts[0].lower()
    return None


# The callers of the thread that handed a read to a worker thread (see
# :func:`carry_callers`), so the worker's calls are named as if run in that thread.
_outer_callers: ContextVar[tuple[str, ...]] = ContextVar("gh_tally_outer_callers", default=())


def _caller_names(frame: Any) -> tuple[str, ...]:
    names: list[str] = []
    while frame is not None and len(names) < _CALLER_DEPTH:
        name = frame.f_code.co_name
        if name not in _PLUMBING and frame.f_globals.get("__name__", "").startswith(
            CALLER_MODULES
        ):
            names.append(name)
        frame = frame.f_back
    return (*names, *_outer_callers.get())[:_CALLER_DEPTH]


def _caller() -> str:
    """The nearest few functions above the ``gh`` plumbing, innermost first."""
    return "<".join(_caller_names(sys._getframe(2))) or "unknown"


def carry_callers(context: Context) -> None:
    """Name the calls run in ``context`` on another thread after this thread's callers.

    Call it from the function that hands the work over; with the tally off it only
    reads the environment.
    """
    if os.environ.get(TALLY_ENV) != "1":
        return
    names = _caller_names(sys._getframe(1))
    context.run(_outer_callers.set, names)


class GhCallTally:
    """Every ``gh`` call since the last log line, while :data:`TALLY_ENV` is ``1``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._counts: Counter[TallyKey] = Counter()
        self._since: float | None = None

    def record(self, argv: Sequence[str], host: str | None = None) -> None:
        """Count one call when the tally is on; otherwise only read the environment.

        :param argv: The arguments after ``gh``.
        :param host: The host the call is for when its arguments don't say.
        """
        if os.environ.get(TALLY_ENV) != "1":
            return
        command, named_host = gh_command(argv)
        key = (command, named_host or host, _caller())
        now = self._clock()
        with self._lock:
            if self._since is None:
                self._since = now
            self._counts[key] += 1
            if now - self._since < TALLY_LOG_SECONDS:
                return
            counts, since = self._counts, self._since
            self._counts, self._since = Counter(), now
        _log(counts, now - since)

    def snapshot(self) -> Counter[TallyKey]:
        """The calls counted since the last log line; for tests and diagnostics."""
        with self._lock:
            return Counter(self._counts)


def _log(counts: Counter[TallyKey], seconds: float) -> None:
    total = sum(counts.values())
    rows = ", ".join(
        f"{count}x {command} @{host or '-'} by {caller}"
        for (command, host, caller), count in counts.most_common()
    )
    _logger.info("gh calls: %d in %.0fs: %s", total, seconds, rows)


TALLY = GhCallTally()
