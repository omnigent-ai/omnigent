"""Bounded observer-process context after a resource-admission failure."""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Literal

_PROC_ROOT = Path("/proc")
_CGROUP_ROOT = Path("/sys/fs/cgroup")
_READ_LIMIT = 4096
_SNAPSHOT_INTERVAL_S = 300.0
_last_snapshot_at = float("-inf")
_snapshot_lock = threading.Lock()


def _read_text(path: Path) -> str | None:
    try:
        with path.open(encoding="ascii", errors="strict") as stream:
            text = stream.read(_READ_LIMIT + 1)
        return text if len(text) <= _READ_LIMIT else None
    except (OSError, UnicodeError):
        return None


def _counter(text: str) -> int | None:
    if text.strip() == "max":
        return -1
    try:
        value = int(text)
    except ValueError:
        return None
    return value if 0 <= value <= 2**63 - 1 else None


def resource_pressure_attributes(
    failure: BaseException | str, *, observer: Literal["host", "runner"]
) -> dict[str, Any]:
    """Read numeric context at most once per five minutes in this process.

    Values describe the observer, which may have different limits or a different
    cgroup from an exited CLI. Missing, malformed or oversized reads are omitted.
    No process/thread is started and no argv, environment or transcript is retained.

    :param failure: The caught refusal or already-captured terminal output.
    :param observer: Which process observed the failure.
    :returns: Numeric attributes and their scope, or an empty throttled/non-Linux result.
        Like StageTimings.attributes, Any permits unpacking into debug_event's kwargs.
    """
    global _last_snapshot_at
    text = str(failure).lower()
    refused = isinstance(failure, OSError) and failure.errno == errno.EAGAIN
    refused = refused or any(
        signature in text
        for signature in (
            "eagain",
            "cannot fork",
            "can't start new thread",
            "cannot start new thread",
        )
    )
    refused = refused or (
        "resource temporarily unavailable" in text
        and ("pthread_create failed" in text or "thread constructor failed" in text)
    )
    if not refused or sys.platform != "linux" or not _snapshot_lock.acquire(blocking=False):
        return {}
    try:
        now = time.monotonic()
        if now - _last_snapshot_at < _SNAPSHOT_INTERVAL_S:
            return {}
        _last_snapshot_at = now
    finally:
        _snapshot_lock.release()

    import resource

    attributes: dict[str, int | str] = {
        "pressure_observer": observer,
        "pressure_scope": "observer_process",
        "pressure_observer_pid": os.getpid(),
        "pressure_observer_ppid": os.getppid(),
        "pressure_observer_euid": os.geteuid(),
        "pressure_read_limit_bytes": _READ_LIMIT,
    }
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
        attributes.update(pressure_nproc_soft=soft, pressure_nproc_hard=hard)
    except (OSError, ValueError):
        pass
    for line in (_read_text(_PROC_ROOT / "self/status") or "").splitlines():
        name, _, value = line.partition(":")
        if name == "Threads" and (count := _counter(value)) is not None:
            attributes["pressure_observer_threads"] = count

    cgroup = next(
        (
            line.removeprefix("0::")
            for line in (_read_text(_PROC_ROOT / "self/cgroup") or "").splitlines()
            if line.startswith("0::/")
        ),
        None,
    )
    if cgroup is None or ".." in Path(cgroup).parts:
        return attributes
    directory = _CGROUP_ROOT / cgroup.lstrip("/")
    attributes["pressure_cgroup_version"] = 2
    for name in ("pids.current", "pids.max", "memory.current", "memory.max"):
        value = _read_text(directory / name)
        if value is not None and (count := _counter(value)) is not None:
            attributes[f"pressure_cgroup_{name.replace('.', '_')}"] = count
    for name, counters in (("pids.events", {"max"}), ("memory.events", {"oom", "oom_kill"})):
        for line in (_read_text(directory / name) or "").splitlines():
            key, _, value = line.partition(" ")
            if key in counters and (count := _counter(value)) is not None:
                attributes[f"pressure_cgroup_{name.replace('.', '_')}_{key}"] = count
    return attributes
