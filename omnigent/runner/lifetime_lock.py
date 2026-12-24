"""Persistent, process-owned exit evidence for host-launched runner generations."""

from __future__ import annotations

import logging
import os
from pathlib import Path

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


def acquire_runner_lifetime_lock() -> int | None:
    """Best-effort publish exit evidence, retaining its descriptor until exit."""
    marker = os.environ.get(RUNNER_CONNECT_MARKER_ENV_VAR)
    if fcntl is None or not marker:
        return None
    try:
        marker_path = Path(marker)
        lock_path = runner_lifetime_lock_path(marker_path.parent, os.environ[RUNNER_ID_ENV_VAR])
        temporary_path = marker_path.with_suffix(f".{os.getpid()}.locking")
        descriptor = os.open(temporary_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            # Forked descendants can retain the lock after runner exit, failing closed.
            # Exec'd children must not inherit it; Python opens descriptors non-inheritable.
            os.set_inheritable(descriptor, False)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Publish only after locking: a booting runner must never look exited.
            os.link(temporary_path, lock_path)
        except BaseException:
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
        with path.open("rb") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Retain the file so lost replies and host restarts can retry the proof.
        return True
    except (OSError, ValueError):
        return False
