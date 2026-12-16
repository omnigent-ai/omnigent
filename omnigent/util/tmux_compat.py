"""Shared tmux compatibility checks for managed terminals."""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import subprocess
import time

_logger = logging.getLogger(__name__)
# Readiness re-checks tmux every minute, so a host without tmux logs each kind of failure once.
_logged_reasons: set[str] = set()
# Cache verified versions by binary identity so repeated launches avoid re-spawning ``tmux -V``.
_version_cache: dict[tuple[str, int, int], tuple[int, int]] = {}
_TRANSIENT_PROBE_ERRNOS = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR})
_VERSION_RETRY_DELAY_S = 0.05


def _log_once(reason: str, message: str, *args: object) -> None:
    """Log *message* at INFO the first time this process hits *reason*."""
    if reason not in _logged_reasons:
        _logged_reasons.add(reason)
        _logger.info(message, *args)


# Managed terminals enable ``allow-passthrough``, which tmux added in 3.3.
MIN_TMUX_VERSION = (3, 3)
MIN_TMUX_VERSION_HINT = ".".join(str(part) for part in MIN_TMUX_VERSION)
_TMUX_VERSION_RE = re.compile(r"(\d+)\.(\d+)")


def _binary_cache_key(tmux_path: str) -> tuple[str, int, int] | None:
    """Identify the on-disk binary so upgrades or replacements miss the cache."""
    try:
        real_path = os.path.realpath(tmux_path)
        st = os.stat(real_path)
    except OSError:
        return None
    return (real_path, st.st_size, st.st_mtime_ns)


def _run_tmux_version(tmux_path: str) -> subprocess.CompletedProcess[str] | None:
    """Run ``tmux -V`` with one retry for transient spawn/timeout hiccups."""
    for attempt in range(2):
        try:
            return subprocess.run(
                [tmux_path, "-V"],
                capture_output=True,
                text=True,
                # Undecodable output must read as an unknown version, not raise.
                errors="replace",
                timeout=10,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if attempt == 0:
                time.sleep(_VERSION_RETRY_DELAY_S)
                continue
            _log_once(
                "version-run-failed", "tmux -V could not run: %s: %s", type(exc).__name__, exc
            )
            return None
        except OSError as exc:
            if attempt == 0 and exc.errno in _TRANSIENT_PROBE_ERRNOS:
                time.sleep(_VERSION_RETRY_DELAY_S)
                continue
            _log_once(
                "version-run-failed", "tmux -V could not run: %s: %s", type(exc).__name__, exc
            )
            return None
        except subprocess.SubprocessError as exc:
            _log_once(
                "version-run-failed", "tmux -V could not run: %s: %s", type(exc).__name__, exc
            )
            return None
    return None


def tmux_version(tmux_path: str) -> tuple[int, int] | None:
    """Return the installed tmux major/minor version, or ``None`` if unknown.

    :param tmux_path: Absolute path to tmux, as resolved by
        :func:`shutil.which`.
    :returns: The ``(major, minor)`` pair reported by ``tmux -V``. Release
        suffixes such as ``3.3a`` are ignored.
    """
    cache_key = _binary_cache_key(tmux_path)
    if cache_key is not None and (cached := _version_cache.get(cache_key)) is not None:
        return cached
    result = _run_tmux_version(tmux_path)
    if result is None:
        return None
    match = None
    if result.returncode == 0:
        match = _TMUX_VERSION_RE.search(result.stdout) or _TMUX_VERSION_RE.search(result.stderr)
    if match is None:
        _log_once(
            "version-unparsed",
            "tmux -V gave no version: exit %s, stdout %r, stderr %r",
            result.returncode,
            result.stdout[:200],
            result.stderr[:200],
        )
        return None
    parsed = (int(match.group(1)), int(match.group(2)))
    if cache_key is not None:
        _version_cache[cache_key] = parsed
    return parsed


def tmux_unavailable_reason() -> str | None:
    """Return why managed terminals can't use this host's tmux, or ``None``.

    Resolves ``tmux`` on the current ``PATH`` each call, so a tmux installed
    after startup is picked up without a restart.

    :returns: A client-safe remedy, e.g. ``"tmux 3.2 is too old; ..."``, or
        ``None`` when tmux is on ``PATH`` at :data:`MIN_TMUX_VERSION` or newer.
    """
    tmux = shutil.which("tmux")
    if tmux is None:
        _log_once("not-on-path", "tmux is not on PATH: %s", os.environ.get("PATH", ""))
        return (
            "tmux is not installed or not on PATH. Native terminals need tmux "
            f"{MIN_TMUX_VERSION_HINT} or newer: install it (macOS: `brew install tmux`) and "
            "check that `tmux -V` works in a terminal. If Omnigent still can't find it, "
            "quit and reopen the Omnigent app, or restart a CLI-started host from a shell "
            "where `tmux -V` works."
        )
    version = tmux_version(tmux)
    if version is None:
        return (
            "Could not determine the installed tmux version; managed terminals require "
            f"tmux {MIN_TMUX_VERSION_HINT} or newer"
        )
    if version < MIN_TMUX_VERSION:
        detected = f"{version[0]}.{version[1]}"
        return (
            f"tmux {detected} is too old; managed terminals require "
            f"tmux {MIN_TMUX_VERSION_HINT} or newer"
        )
    return None
