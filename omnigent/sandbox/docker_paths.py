"""Reserved host paths shared by Docker ownership and Linux containment."""

import os
import stat
from pathlib import Path


def docker_control_root() -> Path:
    import pwd

    # Worker HOME/XDG overrides must not change the path hidden by containment.
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if not home.is_absolute() or ".." in home.parts:
        raise OSError("Docker controls require an absolute account home directory")
    return home / ".omnigent" / "docker"


def ensure_docker_control_root() -> Path:
    """Reserve controls before any sandbox can acquire a broad ancestor grant."""
    root = docker_control_root()
    home = root.parents[1]
    owner = os.getuid()
    for parent in [*reversed(home.parents), home]:
        status = parent.lstat()
        # A root-owned sticky ancestor cannot replace this account's child.
        sticky_parent = (
            parent != home and status.st_uid == 0 and bool(status.st_mode & stat.S_ISVTX)
        )
        if (
            not stat.S_ISDIR(status.st_mode)
            or status.st_uid not in ((owner,) if parent == home else (0, owner))
            or (status.st_mode & 0o022 and not sticky_parent)
        ):
            raise OSError("Docker controls require safe, owned parent directories")
    for directory in [root.parent, root]:
        directory.mkdir(mode=0o700, exist_ok=True)
        status = directory.lstat()
        if (
            not stat.S_ISDIR(status.st_mode)
            or status.st_uid != owner
            or status.st_mode & 0o022
            or (directory == root and stat.S_IMODE(status.st_mode) != 0o700)
        ):
            raise OSError("Docker control directory must be a private, owned directory")
    return root
