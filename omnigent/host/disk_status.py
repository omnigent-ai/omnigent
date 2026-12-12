"""Free space on the filesystems a host writes to, for the server's low-disk warning."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path

from omnigent.host.frames import DISK_STATUS_MAX_VOLUMES, HostDiskVolume

_logger = logging.getLogger(__name__)

# How often a connected host reports; the server ignores reports much older than this.
DISK_STATUS_INTERVAL_S = 300.0
_GIB = 1024**3
# A filesystem is critical below min(3%, 20 GiB) free and low below min(10%, 100 GiB),
# so a big disk warns well before it fills.
_DISK_LINES = ((0.03, 20 * _GIB), (0.10, 100 * _GIB))
DISK_LOW = 1
DISK_CRITICAL = 2


def low_disk_line(total_bytes: int) -> float:
    """Free bytes below which a filesystem of *total_bytes* is low on space."""
    fraction, cap = _DISK_LINES[1]
    return min(total_bytes * fraction, cap)


def disk_level(free_bytes: int, total_bytes: int) -> int:
    """0 when a filesystem has room, else :data:`DISK_LOW` or :data:`DISK_CRITICAL`."""
    for level, (fraction, cap) in zip((DISK_CRITICAL, DISK_LOW), _DISK_LINES, strict=True):
        if free_bytes < min(total_bytes * fraction, cap):
            return level
    return 0


def format_size(size: int) -> str:
    """A byte count for people, e.g. ``"62 GB"``."""
    return f"{size / _GIB:.0f} GB" if size >= _GIB else f"{size / 1024**2:.0f} MB"


def disk_full_message(volumes: Iterable[HostDiskVolume]) -> str | None:
    """A note telling people to free space when one of *volumes* is almost full, else ``None``."""
    critical = [v for v in volumes if disk_level(v.free_bytes, v.total_bytes) == DISK_CRITICAL]
    if not critical:
        return None
    fullest = min(critical, key=lambda volume: volume.free_bytes)
    return (
        f"The host's disk is almost full ({format_size(fullest.free_bytes)} free on "
        f"{fullest.path}), which can stop Omnigent from refreshing credentials and saving "
        "session state. Free up disk space on the host, then try again."
    )


def host_disk_paths() -> list[Path]:
    """The host's home, data and temp directories: where worktrees, logs and builds land."""
    from omnigent.process_logging import data_dir

    paths = [Path.home(), data_dir()]
    try:
        paths.append(Path(tempfile.gettempdir()))
    except OSError:  # Finding the temp directory writes a probe file, which a full disk refuses.
        _logger.debug("No temp directory for disk status", exc_info=True)
    return paths


def _mount_point(path: Path) -> Path:
    while not os.path.ismount(path) and path.parent != path:
        path = path.parent
    return path


def read_disk_volumes(paths: Iterable[Path]) -> list[HostDiskVolume]:
    """Free and total space of each distinct filesystem holding one of *paths*.

    A path that doesn't exist or can't be read is skipped.
    """
    volumes: list[HostDiskVolume] = []
    devices: set[int] = set()
    for path in paths:
        try:
            resolved = path.expanduser().resolve()
            device = resolved.stat().st_dev
            if device in devices:
                continue
            usage = shutil.disk_usage(resolved)
        except OSError:
            _logger.debug("No disk status for %s", path, exc_info=True)
            continue
        devices.add(device)
        if usage.total > 0 and 0 <= usage.free <= usage.total:
            volumes.append(
                HostDiskVolume(
                    path=str(_mount_point(resolved))
                    .encode("utf-8", errors="replace")
                    .decode("utf-8"),
                    free_bytes=usage.free,
                    total_bytes=usage.total,
                )
            )
            if len(volumes) == DISK_STATUS_MAX_VOLUMES:
                break
    return volumes
