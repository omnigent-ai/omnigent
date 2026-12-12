"""Tell a rate-limited ``gh`` answer apart from a sign-in or repository failure.

GitHub refuses a rate-limited call with a 403 or 429 and "API rate limit exceeded", or a
GraphQL ``RATE_LIMITED`` error; a rate-limiting ``gh`` wrapper on the host exits with
``EX_TEMPFAIL`` (75) and may say when to retry. A read that ran into one reports it, so the
page says GitHub is rate limiting the host rather than that its sign-in or repository failed.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

RateLimitKind = Literal["primary", "secondary", "local"]

# sysexits' "temporary failure, try again": how a rate-limiting gh wrapper refuses a call.
EX_TEMPFAIL = 75

_PRIMARY = re.compile(r"API rate limit (?:already )?exceeded", re.I)
_SECONDARY = re.compile(r"secondary rate limit|\bHTTP 429\b|abuse detection", re.I)
_LOCAL = re.compile(r"rate limit reached", re.I)
_RETRY_IN = re.compile(r"retry in (\d+)\s*(s|sec|secs|seconds|m|min|mins|minutes)\b", re.I)


def call_host(argv: Sequence[str]) -> str | None:
    """The host ``gh`` *argv* names: ``--hostname``, ``-h``, or ``-R host/owner/repo``."""
    words = list(argv)
    for flag in ("--hostname", "-h"):
        if flag in words[:-1]:
            return words[words.index(flag) + 1].lower()
    if "-R" in words[:-1]:
        parts = words[words.index("-R") + 1].split("/")
        if len(parts) == 3:
            return parts[0].lower()
    return None


@dataclass(frozen=True)
class RateLimit:
    """What a rate-limited answer said: which limit, and when to ask again if it said."""

    kind: RateLimitKind
    retry_after_s: float | None = None

    def payload(self, host: str | None, now_epoch: float) -> dict[str, object]:
        """The ``rate_limited`` object an info payload carries, e.g. for the page's notice.

        ``until`` (epoch seconds, rounded up) is there only when the answer said when to retry.
        """
        payload: dict[str, object] = {"kind": self.kind}
        if host:
            payload["host"] = host
        if self.retry_after_s is not None:
            payload["until"] = math.ceil(now_epoch + self.retry_after_s)
        return payload


def classify(returncode: int | None, stdout: str, stderr: str) -> RateLimit | None:
    """The rate limit a finished ``gh`` call ran into, or ``None`` when it didn't.

    :param returncode: ``gh``'s exit code; ``None`` when it never ran.
    :param stdout: What it printed, which for ``gh api`` is GitHub's own answer.
    :param stderr: Its error output.
    """
    if returncode is None:
        return None
    if returncode == EX_TEMPFAIL and _LOCAL.search(stderr):
        return RateLimit("local", _retry_in(stderr))
    if returncode != 0 and _PRIMARY.search(stderr):
        return RateLimit("primary")
    if returncode != 0 and _SECONDARY.search(stderr):
        return RateLimit("secondary")
    if _graphql_rate_limited(stdout):
        return RateLimit("primary")
    return None


def classify_message(message: str) -> RateLimit | None:
    """The rate limit an error message names, such as a failing account check's, or ``None``."""
    if _PRIMARY.search(message):
        return RateLimit("primary")
    if _SECONDARY.search(message):
        return RateLimit("secondary")
    return None


def classify_account_check(stdout: str, host: str) -> RateLimit | None:
    """The rate limit a ``gh auth status --json hosts`` answer names for *host*'s accounts.

    That command exits zero even when an account's check fails, and says why in the
    account's ``error``, so the exit code alone can't tell a rate limit from a success.
    """
    try:
        hosts = json.loads(stdout).get("hosts")
    except (ValueError, AttributeError):
        return None
    entries = hosts.get(host) if isinstance(hosts, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        error = entry.get("error") if isinstance(entry, dict) else None
        if entry.get("state") == "error" and isinstance(error, str):
            if (limit := classify_message(error)) is not None:
                return limit
    return None


def _retry_in(stderr: str) -> float | None:
    match = _RETRY_IN.search(stderr)
    if match is None:
        return None
    seconds = float(match[1])
    return seconds * 60 if match[2].lower().startswith("m") else seconds


def _graphql_rate_limited(stdout: str) -> bool:
    if '"RATE_LIMITED"' not in stdout:
        return False
    try:
        errors = json.loads(stdout).get("errors")
    except (ValueError, AttributeError):
        return False
    return isinstance(errors, list) and any(
        isinstance(error, dict) and error.get("type") == "RATE_LIMITED" for error in errors
    )
