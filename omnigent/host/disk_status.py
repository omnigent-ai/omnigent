"""Free space on the filesystems a host writes to, for the server's low-disk warning."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path

from omnigent.host.frames import HostDiskVolume

_logger = logging.getLogger(__name__)

# How often a connected host reports; the server ignores reports much older than this.
DISK_STATUS_INTERVAL_S = 300.0


def host_disk_paths() -> list[Path]:
    """The host's home, data and temp directories: where worktrees, logs and builds land."""
    from omnigent.process_logging import data_dir

    return [Path.home(), data_dir(), Path(tempfile.gettempdir())]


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
        if usage.total > 0:
            volumes.append(
                HostDiskVolume(
                    path=str(_mount_point(resolved)),
                    free_bytes=usage.free,
                    total_bytes=usage.total,
                )
            )
    return volumes
