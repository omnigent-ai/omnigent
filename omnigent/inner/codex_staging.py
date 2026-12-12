"""Private Codex homes and explicitly granted, session-owned skill directories.

Homes stay outside the workspace. Skills live in a separate directory granted
only to their owning session; no sandbox discovers grants by scanning temp homes.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from filelock import FileLock, SoftFileLock, Timeout

_logger = logging.getLogger(__name__)

# Prefix of each per-conversation home created under the staging root. Also
# what identifies an Omnigent-private codex home to nested launches (see
# ``_is_omnigent_private_codex_home`` in ``codex_executor``).
CODEX_HOME_PREFIX = "omnigent-codex-home-"
CODEX_SKILLS_PREFIX = "omnigent-codex-skills-"
SKILL_STAGING_ROOT_ENV_VAR = "OMNIGENT_SKILL_STAGING_ROOT"
_MANAGED_SKILL_PREFIX = CODEX_SKILLS_PREFIX + "managed-"


def _staging_root_path() -> Path:
    # The shared temp root must not route private homes through another user.
    suffix = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    return Path(tempfile.gettempdir()).resolve() / f"omnigent-codex-homes{suffix}"


def codex_home_staging_root() -> Path:
    """Create-and-return the root that per-conversation CODEX_HOMEs live under.

    :returns: The per-user staging root, verified private (``0o700``) to the
        current user.
    :raises OSError: When the root cannot be created (e.g. an unwritable
        system temp dir), or exists but is not a real directory owned by the
        current user without group/other write access. Callers fall back to a
        plain unpredictable temp-dir home. Skills use a separate directory,
        so this fallback does not change their sandbox visibility.
    """
    root = _staging_root_path()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not hasattr(os, "getuid"):
        # Windows temp dirs are already per-user; POSIX ownership semantics
        # don't apply.
        return root
    # ``mkdir(exist_ok=True)`` silently accepts a pre-existing path — even a
    # symlink to a directory — and the name is predictable in a shared temp
    # dir, so another principal could have planted it first. Codex later
    # reads ``config.toml``/``auth.json`` from homes under this root by
    # pathname, so refuse anything that is not a real directory we own.
    root_stat = os.lstat(root)
    if not stat.S_ISDIR(root_stat.st_mode) or root_stat.st_uid != os.getuid():
        raise OSError(
            f"codex home staging root {root} is not a directory owned by the current user"
        )
    if root_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        # A pre-existing root may carry a permissive umask-derived mode;
        # tighten it — failing loud when we cannot — so no other principal
        # can rename homes out from under live sessions.
        root.chmod(0o700)
    return root


def skill_staging_root_path() -> Path:
    """Return the staging root shared by the host and its runners."""
    from omnigent.process_logging import data_dir

    if root := os.environ.get(SKILL_STAGING_ROOT_ENV_VAR):
        return Path(root)
    if hasattr(os, "getuid"):
        return Path(tempfile.gettempdir()).resolve() / f"omnigent-session-skills-{os.getuid()}"
    return data_dir().resolve() / "session-skills"


def _skill_staging_root(*, create: bool = False) -> Path:
    root = skill_staging_root_path()
    uid = os.getuid() if hasattr(os, "getuid") else None
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root_stat = root.lstat()
    if (
        not stat.S_ISDIR(root_stat.st_mode)
        or root.is_junction()
        or (
            uid is not None
            and (root_stat.st_uid != uid or root_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
        )
    ):
        raise OSError(f"skill staging root {root} is not a private directory")
    return root


def _skill_lock(path: Path, *, timeout: float = 0) -> FileLock:
    if FileLock is SoftFileLock:
        raise OSError("native skill staging locks are unavailable")
    if path.is_symlink() or path.is_junction():
        raise OSError(f"skill staging lock {path} is a link")
    return FileLock(
        path,
        timeout=timeout,
        mode=0o600,
        thread_local=False,
        fallback_to_soft=False,
        preserve_lock_file=True,
    )


class SkillStagingDirectory(tempfile.TemporaryDirectory[str]):
    """A temporary skill directory with a native lock held for its lifetime."""

    def __init__(self) -> None:
        self._owner: FileLock | None = None
        try:
            root = _skill_staging_root(create=True)
            # Serialize publication with the reaper's snapshot so that it never
            # sees a newly created directory before its owner has locked it.
            with _skill_lock(root / ".allocate.lock", timeout=1):
                super().__init__(prefix=_MANAGED_SKILL_PREFIX, dir=root)
                try:
                    owner = _skill_lock(Path(self.name + ".lock"))
                    owner.acquire()
                except (OSError, Timeout, NotImplementedError):
                    super().cleanup()
                    raise
                self._owner = owner
        except (OSError, Timeout, NotImplementedError):
            if self._owner is not None:
                self.cleanup()
            # Preserve the previous startup behavior on filesystems that cannot
            # host the managed directories or their native locks.
            _logger.debug("Managed skill staging unavailable", exc_info=True)
            super().__init__(prefix=CODEX_SKILLS_PREFIX, dir=Path(tempfile.gettempdir()).resolve())

    def cleanup(self) -> None:
        try:
            super().cleanup()
        finally:
            if self._owner is not None:
                _release_skill_lock(Path(self.name), self._owner)
                self._owner = None


def _release_skill_lock(entry: Path, lock: FileLock) -> None:
    try:
        with _skill_lock(entry.parent / ".allocate.lock", timeout=1):
            lock.release()
            if not os.path.lexists(entry):
                Path(lock.lock_file).unlink(missing_ok=True)
    except (OSError, Timeout, NotImplementedError):
        lock.release()


def _rmtree_retry_read_only_or_skip(
    func: Callable[..., object], path: str, exc: BaseException
) -> None:
    # Windows may refuse to unlink read-only files. Never chmod a link target.
    if (
        sys.platform == "win32"
        and func in (os.unlink, os.rmdir)
        and isinstance(exc, PermissionError)
        and not os.path.islink(path)
        and not os.path.isjunction(path)
    ):
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | stat.S_IWRITE)
            func(path)


def reap_orphaned_skill_dirs() -> int:
    """Sweep managed skill directories whose owners released their native locks."""
    try:
        root = _skill_staging_root()
        with _skill_lock(root / ".allocate.lock"):
            entries = {
                entry.with_suffix("") if entry.suffix == ".lock" else entry
                for entry in root.iterdir()
                if entry.name.startswith(_MANAGED_SKILL_PREFIX)
            }
    except (OSError, Timeout, NotImplementedError):
        return 0
    reaped = 0
    for entry in entries:
        try:
            with _skill_lock(root / ".allocate.lock"):
                lock_path = Path(str(entry) + ".lock")
                if not lock_path.is_file():
                    continue
                lock = _skill_lock(lock_path)
                lock.acquire()
            try:
                if entry.is_symlink() or entry.is_junction():
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry, onexc=_rmtree_retry_read_only_or_skip)
                    if not os.path.lexists(entry):
                        reaped += 1
            finally:
                _release_skill_lock(entry, lock)
        except (OSError, Timeout, NotImplementedError):
            continue
    return reaped


def prepare_codex_skills_dir(path: Path) -> Path:
    """Validate and empty an owned skill directory without replacing its inode.

    Existing sandbox mounts keep this directory across harness restarts. Clear
    old contents so a narrower skill filter cannot retain previously loaded skills.
    """
    root = path.parent.resolve() / path.name
    root_stat = root.lstat()
    if (
        not root.name.startswith(CODEX_SKILLS_PREFIX)
        or not stat.S_ISDIR(root_stat.st_mode)
        or root.is_junction()
    ):
        raise OSError("Codex skills must use a dedicated session staging directory")
    if hasattr(os, "getuid") and (
        root_stat.st_uid != os.getuid() or stat.S_IMODE(root_stat.st_mode) != 0o700
    ):
        raise OSError("Codex skills staging directory must be private to the current user")
    for child in root.iterdir():
        if child.is_junction():
            child.rmdir()
        elif child.is_symlink() or not child.is_dir():
            child.unlink()
        else:
            shutil.rmtree(child)
    return root


def link_codex_skills_dir(link_path: Path, skills_dir: Path) -> None:
    """Link a skill-discovery entry to a directory without copying its target.

    Codex publishes resolved skill paths, keeping read grants tied to the target.

    :param link_path: Home-level ``skills`` entry or individual skill; must not exist yet.
    :param skills_dir: Session-owned skills directory or selected source directory.
    :raises OSError: When the platform can create neither a symlink nor, on
        Windows, a directory junction.
    """
    try:
        link_path.symlink_to(skills_dir, target_is_directory=True)
    except OSError:
        if sys.platform == "win32":
            # Windows refuses symlinks without Developer Mode or the symlink
            # privilege; a junction needs neither and resolves the same way.
            import _winapi

            _winapi.CreateJunction(str(skills_dir), str(link_path))
        else:
            raise
