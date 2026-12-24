"""Persistent, process-owned exit evidence for host-launched runner generations."""

from __future__ import annotations

import logging
import math
import os
import stat
from pathlib import Path

from omnigent.inner import _proc
from omnigent.runner.identity import RUNNER_CONNECT_MARKER_ENV_VAR, RUNNER_ID_ENV_VAR

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock.
    fcntl = None  # type: ignore[assignment]

_logger = logging.getLogger(__name__)


def runner_lifetime_lock_path(log_directory: Path, runner_id: str) -> Path:
    """Locate a generation's lock beside its host-owned log and connect marker."""
    if not runner_id or not all(
        character.isascii() and (character.isalnum() or character in "-_")
        for character in runner_id
    ):
        raise ValueError("invalid runner id for lifetime lock")
    return log_directory / f"runner-{runner_id}.lock"


def _open_existing_lock(path: Path, *, writable: bool = False) -> int:
    """Reject redirected, shared or non-regular evidence without blocking."""
    descriptor = os.open(
        path,
        (os.O_RDWR if writable else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
    )
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
        ):
            raise ValueError("unsafe runner lifetime lock")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def acquire_runner_lifetime_lock() -> int | None:
    """Best-effort publish exit evidence, retaining its descriptor until exit."""
    marker = os.environ.get(RUNNER_CONNECT_MARKER_ENV_VAR)
    if fcntl is None or not marker:
        return None
    try:
        create_time = _proc.process_create_time(os.getpid())
        if create_time is None:
            raise ValueError("runner process identity unavailable")
        identity = f"{os.getpid()} {create_time!r}\n".encode("ascii")
        marker_path = Path(marker)
        lock_path = runner_lifetime_lock_path(marker_path.parent, os.environ[RUNNER_ID_ENV_VAR])
        temporary_path = marker_path.with_suffix(f".{os.getpid()}.locking")
        descriptor = os.open(temporary_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            # Forked descendants can retain the lock after runner exit, failing closed.
            # Exec'd children must not inherit it; Python opens descriptors non-inheritable.
            os.set_inheritable(descriptor, False)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.write(descriptor, identity) != len(identity):
                raise OSError("incomplete runner process identity")
            # Publish only after locking and writing this runner's identity.
            try:
                os.link(temporary_path, lock_path)
            except FileExistsError:
                os.close(descriptor)
                descriptor = -1
                descriptor = _open_existing_lock(lock_path, writable=True)
                # Failure leaves a held or unsafe file, which probes reject;
                # success replaces stale identity while holding the lock.
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.ftruncate(descriptor, 0)
                if os.write(descriptor, identity) != len(identity):
                    raise OSError("incomplete runner process identity") from None
        except BaseException:
            if descriptor != -1:
                os.close(descriptor)
            raise
        finally:
            temporary_path.unlink(missing_ok=True)
        return descriptor
    except (OSError, ValueError, KeyError):
        _logger.warning("Runner lifetime lock unavailable; continuing startup", exc_info=True)
        return None


def runner_lifetime_lock_proves_exit(log_directory: Path, runner_id: str) -> bool:
    """Probe existing evidence without creating files or waiting for a live holder."""
    if fcntl is None:
        return False
    try:
        path = runner_lifetime_lock_path(log_directory, runner_id)
        descriptor = _open_existing_lock(path)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            content = os.read(descriptor, 257)
            if len(content) > 256:
                return False
            pid_text, create_time_text = content.decode("ascii").split()
            pid, create_time = int(pid_text), float(create_time_text)
            if pid <= 0 or not math.isfinite(create_time) or create_time < 0:
                return False
            if not _proc.process_identity_proves_exit(pid, create_time):
                return False
        finally:
            os.close(descriptor)
        # Retain the file so lost replies and host restarts can retry the proof.
        return True
    except (OSError, ValueError, OverflowError):
        return False
