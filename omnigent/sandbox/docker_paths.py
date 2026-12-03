"""Reserved host paths shared by Docker ownership and Linux containment."""

import os
import stat
from pathlib import Path


def docker_control_root() -> Path:
    return Path("/tmp") / f"omnigent-docker-{os.getuid()}"


def ensure_docker_control_root() -> Path:
    """Reserve controls before any sandbox can acquire a broad ancestor grant."""
    root = docker_control_root()
    root.mkdir(mode=0o700, exist_ok=True)
    status = root.lstat()
    if (
        not stat.S_ISDIR(status.st_mode)
        or status.st_uid != os.getuid()
        or stat.S_IMODE(status.st_mode) != 0o700
    ):
        raise OSError("Docker control directory must be a private, owned directory")
    return root
