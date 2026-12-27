"""Stage files sent to a terminal on its own host, where the terminal can read them.

Each file lands in ``<anchor>/omnigent-terminal-files/<terminal key>/<drop id>/<name>``.
The client never picks a directory. Every level is opened from its parent's
descriptor without following links, files are created exclusively and never
reused, and removal walks the same way, so a link or a swapped directory can't
send a write or a removal outside the anchor.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import re
import secrets
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.terminals.file_names import (
    RUNNER_STAGING_QUOTA_BYTES,
    TERMINAL_FILE_MAX_BYTES,
    TERMINAL_STAGING_QUOTA_BYTES,
    staged_file_name,
)

if TYPE_CHECKING:
    from omnigent.terminals.registry import TerminalRegistry

logger = logging.getLogger(__name__)

STAGING_DIRNAME = "omnigent-terminal-files"
# A terminal's staging is removed this long after its last file, even while it runs.
STALE_AFTER_S = 24 * 60 * 60
SWEEP_INTERVAL_S = 60 * 60
# Below the staging dir: terminal key, drop dir, file. Nothing deeper is ever written.
_LAYOUT_DEPTH = 3
_DROP_ID = re.compile(r"[0-9a-f]{32}")
_KEY = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
# POSIX-only flags, absent on Windows; staging refuses there before any of them is used.
# Every one is required: a missing flag must refuse staging, never weaken a guard.
_POSIX_PRIMITIVES = ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK", "geteuid", "fchmod")
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIRECTORY_FLAGS = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC


def staging_supported() -> bool:
    """Whether this host can stage files: POSIX, with the no-follow primitives staging needs."""
    return sys.platform != "win32" and all(hasattr(os, name) for name in _POSIX_PRIMITIVES)


def check_staging_anchor(area: StagingArea) -> None:
    """Refuse now, before any body is sent, if *area*'s anchor is one staging would refuse.

    :raises StagingRefused: ``unsupported_platform``, or ``unsafe_anchor`` for a missing,
        linked, foreign or shared-writable anchor. Staging checks it again on every write.
    """
    if not staging_supported():
        raise StagingRefused("unsupported_platform")
    os.close(_open_anchor(area.anchor))


def _checkpoint(step: str) -> None:
    """A no-op between staging steps; tests replace it to race the filesystem."""


class StagingRefused(Exception):
    """Staging was refused; :attr:`code` says why, and is safe to log and return.

    Codes: ``unsupported_platform``, ``sandbox_unsupported``, ``unsafe_anchor``,
    ``invalid_name``, ``too_large``, ``terminal_quota``, ``runner_quota``,
    ``changed`` and ``failed``.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class StagingArea:
    """Where one terminal's files are staged.

    :param anchor: An existing directory the terminal can read at the same path,
        e.g. the runner's data dir or a sandboxed terminal's private dir.
    :param key: The terminal instance's key, e.g. ``"omnigent-terminal-ab12cd"``.
    """

    anchor: Path
    key: str


def staging_area_for(
    *,
    key: str,
    sandboxed: bool,
    write_roots: list[Path],
    copy_on_write_roots: list[Path] | None,
    workspace: Path | None,
    private_dir: Path,
    data_dir: Path,
) -> StagingArea:
    """Pick where a terminal's files go, reading but never changing its sandbox.

    Unsandboxed, files go under the runner's data dir. Sandboxed, they go under
    the terminal's own private dir, which must be one of its write roots, bound at
    the same path, outside the workspace and not copy-on-write; otherwise this refuses.

    :param key: The terminal instance's key.
    :param sandboxed: Whether the terminal runs in an active sandbox.
    :param write_roots: The sandbox's write roots.
    :param copy_on_write_roots: The sandbox's copy-on-write roots, if any.
    :param workspace: The terminal's working directory, if known.
    :param private_dir: The terminal instance's private directory.
    :param data_dir: The runner's data directory.
    :returns: The staging area.
    :raises StagingRefused: ``unsupported_platform`` on Windows, ``sandbox_unsupported``
        when a sandboxed terminal has no suitable write root, or ``failed`` for a bad key.
    """
    if not staging_supported():
        raise StagingRefused("unsupported_platform")
    if not _valid_key(key):
        raise StagingRefused("failed")
    if not sandboxed:
        return StagingArea(anchor=data_dir, key=key)
    if not any(_same_path(root, private_dir) for root in write_roots):
        raise StagingRefused("sandbox_unsupported")
    if workspace is not None and _within(private_dir, workspace):
        raise StagingRefused("sandbox_unsupported")
    for root in copy_on_write_roots or []:
        if _within(private_dir, root) or _within(root, private_dir):
            raise StagingRefused("sandbox_unsupported")
    return StagingArea(anchor=private_dir, key=key)


class TerminalFileStaging:
    """Writes, measures and removes staged files for one runner.

    Staging is serialized, so each quota check sees every earlier write.

    :param terminal_quota: Staged bytes one terminal may hold.
    :param runner_quota: Staged bytes all of this runner's terminals may hold.
    :param max_file_bytes: The largest file staged.
    :param clock: Wall-clock seconds, for the sweep.
    """

    def __init__(
        self,
        *,
        terminal_quota: int = TERMINAL_STAGING_QUOTA_BYTES,
        runner_quota: int = RUNNER_STAGING_QUOTA_BYTES,
        max_file_bytes: int = TERMINAL_FILE_MAX_BYTES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._terminal_quota = terminal_quota
        self._runner_quota = runner_quota
        self._max_file_bytes = max_file_bytes
        self._clock = clock
        self._lock = threading.Lock()
        # Bytes this runner staged per terminal. The runner-wide quota counts these, never what
        # a sandboxed terminal wrote into its own staging, so one terminal can't starve the rest.
        self._staged: dict[StagingArea, int] = {}

    def stage(self, area: StagingArea, display_name: str, content: bytes) -> Path:
        """Write *content* as a new file in a new drop dir and return its path.

        :param area: The terminal's staging area.
        :param display_name: The file's name as the user's computer had it.
        :param content: The file's bytes.
        :returns: The staged file's absolute path, which names the written file.
        :raises StagingRefused: See the class's codes; nothing is left behind.
        """
        if not staging_supported():
            raise StagingRefused("unsupported_platform")
        name = staged_file_name(display_name)
        if name is None:
            raise StagingRefused("invalid_name")
        if len(content) > self._max_file_bytes:
            raise StagingRefused("too_large")
        with self._lock:
            if self._staged_bytes(area) + len(content) > self._terminal_quota:
                raise StagingRefused("terminal_quota")
            if sum(self._staged.values()) + len(content) > self._runner_quota:
                raise StagingRefused("runner_quota")
            path = _write(area, name, content)
            self._staged[area] = self._staged.get(area, 0) + len(content)
            return path

    def remove(self, area: StagingArea) -> None:
        """Remove everything staged for *area*'s terminal, never following a link."""
        if not staging_supported():
            return
        with self._lock:
            self._staged.pop(area, None)
            _remove_area(area)

    def discard(self, area: StagingArea, path: Path) -> None:
        """Remove one staged file's drop, as :meth:`stage` returned it, never following a link."""
        if not staging_supported():
            return
        drop_id = path.parent.name
        in_this_terminal = path.parent.parent == area.anchor / STAGING_DIRNAME / area.key
        if not in_this_terminal or not _DROP_ID.fullmatch(drop_id):
            return
        with self._lock, _opened_key_dir(area) as key_fd:
            if key_fd is None:
                return
            size = 0
            with contextlib.suppress(OSError, StagingRefused):
                drop_fd = _open_level(key_fd, drop_id, create=False)
                try:
                    size = os.stat(path.name, dir_fd=drop_fd, follow_symlinks=False).st_size
                finally:
                    os.close(drop_fd)
            left = _remove_entry(key_fd, drop_id, 1)
            if area in self._staged:
                self._staged[area] = max(0, self._staged[area] - size)
        if left:
            logger.warning("terminal file staging left %d entries it couldn't remove", left)

    def sweep(
        self,
        live: dict[str, StagingArea],
        data_dir: Path,
        *,
        is_live_elsewhere: Callable[[str], bool] = lambda _key: False,
    ) -> None:
        """Remove staging of terminals that aren't live, and anything stale.

        :param live: Each of this runner's live terminals' staging area, by key.
        :param data_dir: The runner's data directory, where unsandboxed staging lives.
        :param is_live_elsewhere: Whether a key belongs to a terminal another runner
            sharing this data dir still runs; that runner removes its own staging.
        """
        if not staging_supported():
            return
        cutoff = self._clock() - STALE_AFTER_S
        with self._lock:
            for key in _listed_keys(data_dir):
                area = StagingArea(anchor=data_dir, key=key)
                if live.get(key) == area:
                    continue
                if key in live or not is_live_elsewhere(key) or _staged_before(area, cutoff):
                    _remove_area(area)
            for area in live.values():
                if _staged_before(area, cutoff):
                    _remove_area(area)
                    self._staged.pop(area, None)
            live_areas = set(live.values())
            self._staged = {
                area: size for area, size in self._staged.items() if area in live_areas
            }

    def _staged_bytes(self, area: StagingArea) -> int:
        with _opened_key_dir(area) as key_fd:
            # Drop dirs, then their files: what the layout holds, never deeper.
            return 0 if key_fd is None else _regular_bytes(key_fd, _LAYOUT_DEPTH - 2)


_process_staging: TerminalFileStaging | None = None
_process_staging_lock = threading.Lock()


def terminal_file_staging() -> TerminalFileStaging:
    """The runner process's staging, shared by its routes, close hooks and sweep."""
    global _process_staging
    with _process_staging_lock:
        if _process_staging is None:
            _process_staging = TerminalFileStaging()
        return _process_staging


def live_staging_areas(registry: TerminalRegistry) -> dict[str, StagingArea]:
    """Each running terminal's staging area, by key; terminals that can't stage are left out."""
    areas: dict[str, StagingArea] = {}
    for conversation_id in registry.active_conversation_ids():
        for entry in registry.list_for_conversation(conversation_id):
            try:
                area = entry.instance.staging_area()
            except StagingRefused:
                continue
            areas[area.key] = area
    return areas


def _private_dir_exists(key: str) -> bool:
    """Whether a terminal instance dir of this name still exists, for any runner on the host."""
    return _valid_key(key) and os.path.isdir(os.path.join(tempfile.gettempdir(), key))


async def run_terminal_file_sweeper(
    registry: TerminalRegistry,
    *,
    data_dir: Path,
    interval_s: float = SWEEP_INTERVAL_S,
) -> None:
    """Sweep at once, then every *interval_s*, until cancelled; no-op where unsupported."""
    if not staging_supported():
        return
    staging = terminal_file_staging()
    while True:
        try:
            await asyncio.to_thread(
                staging.sweep,
                live_staging_areas(registry),
                data_dir,
                is_live_elsewhere=_private_dir_exists,
            )
        except Exception as exc:  # noqa: BLE001 - the sweep keeps running
            # The error's type only: its text may name a staged file.
            logger.warning("terminal file staging sweep failed: %s", type(exc).__name__)
        await asyncio.sleep(interval_s)


def _valid_key(key: str) -> bool:
    return _KEY.fullmatch(key) is not None and key not in {".", ".."}


def _same_path(first: Path, second: Path) -> bool:
    return os.path.realpath(first) == os.path.realpath(second)


def _within(path: Path, root: Path) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))


def _open_anchor(anchor: Path) -> int:
    """Open the anchor itself without following a link, owned by us and not shared-writable."""
    try:
        fd = os.open(anchor, _DIRECTORY_FLAGS)
    except OSError as exc:
        raise StagingRefused("unsafe_anchor") from exc
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        os.close(fd)
        raise StagingRefused("unsafe_anchor")
    return fd


def _open_level(parent_fd: int, name: str, *, create: bool) -> int:
    """Open (creating if asked) one private directory below *parent_fd*, never via a link."""
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            # Read-only, full, or removed under us: a refusal, never a bare OSError.
            raise StagingRefused("failed") from exc
    try:
        fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        raise StagingRefused("unsafe_anchor") from exc
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        raise StagingRefused("unsafe_anchor")
    return fd


@contextlib.contextmanager
def _descriptors() -> Iterator[list[int]]:
    opened: list[int] = []
    try:
        yield opened
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _write(area: StagingArea, name: str, content: bytes) -> Path:
    drop_id = secrets.token_hex(16)
    with _descriptors() as opened:
        opened.append(_open_anchor(area.anchor))
        _checkpoint("anchor-opened")
        opened.append(_open_level(opened[-1], STAGING_DIRNAME, create=True))
        opened.append(_open_level(opened[-1], area.key, create=True))
        try:
            os.mkdir(drop_id, 0o700, dir_fd=opened[-1])
        except OSError as exc:
            raise StagingRefused("failed") from exc
        opened.append(_open_level(opened[-1], drop_id, create=False))
        drop_fd = opened[-1]
        _checkpoint("before-create")
        try:
            file_fd = os.open(name, _FILE_FLAGS, 0o600, dir_fd=drop_fd)
        except OSError as exc:
            _discard_drop(opened[-2], drop_id, drop_fd, None)
            raise StagingRefused(
                "changed" if exc.errno in {errno.EEXIST, errno.ELOOP} else "failed"
            ) from exc
        try:
            os.fchmod(file_fd, 0o600)
            view = memoryview(content)
            while view:
                view = view[os.write(file_fd, view) :]
            written = os.fstat(file_fd)
        except OSError as exc:
            os.close(file_fd)
            _discard_drop(opened[-2], drop_id, drop_fd, name)
            raise StagingRefused("failed") from exc
        os.close(file_fd)
        path = area.anchor / STAGING_DIRNAME / area.key / drop_id / name
        _checkpoint("written")
        # The path typed must name this very file; a swap above it since the open refuses.
        if _identity_at(path, area) != (written.st_dev, written.st_ino):
            _discard_drop(opened[-2], drop_id, drop_fd, name)
            raise StagingRefused("changed")
        return path


def _identity_at(path: Path, area: StagingArea) -> tuple[int, int] | None:
    """The device and inode *path* names, walking down from the anchor without links."""
    relative = path.relative_to(area.anchor).parts
    with _descriptors() as opened:
        try:
            opened.append(_open_anchor(area.anchor))
            for part in relative[:-1]:
                opened.append(_open_level(opened[-1], part, create=False))
            info = os.stat(relative[-1], dir_fd=opened[-1], follow_symlinks=False)
        except (OSError, StagingRefused):
            return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino


def _discard_drop(key_fd: int, drop_id: str, drop_fd: int, name: str | None) -> None:
    """Remove a drop that failed, through the descriptors it was made with."""
    if name is not None:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=drop_fd)
    with contextlib.suppress(OSError):
        os.rmdir(drop_id, dir_fd=key_fd)


@contextlib.contextmanager
def _opened_key_dir(area: StagingArea) -> Iterator[int | None]:
    """The terminal's key dir, or ``None`` when nothing is staged or the path is unsafe."""
    with _descriptors() as opened:
        try:
            opened.append(_open_anchor(area.anchor))
            opened.append(_open_level(opened[-1], STAGING_DIRNAME, create=False))
            opened.append(_open_level(opened[-1], area.key, create=False))
        except StagingRefused:
            yield None
            return
        yield opened[-1]


def _regular_bytes(dir_fd: int, depth: int) -> int:
    """Total size of regular files below *dir_fd*, at most *depth* levels down, never via links."""
    total = 0
    for entry in os.listdir(dir_fd):
        try:
            info = os.stat(entry, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
        elif stat.S_ISDIR(info.st_mode) and depth > 0:
            try:
                child = os.open(entry, _DIRECTORY_FLAGS, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                total += _regular_bytes(child, depth - 1)
            finally:
                os.close(child)
    return total


def _listed_keys(data_dir: Path) -> list[str]:
    with _descriptors() as opened:
        try:
            opened.append(_open_anchor(data_dir))
            opened.append(_open_level(opened[-1], STAGING_DIRNAME, create=False))
        except StagingRefused:
            return []
        return [key for key in os.listdir(opened[-1]) if _valid_key(key)]


def _staged_before(area: StagingArea, cutoff: float) -> bool:
    """Whether the terminal's last drop dir was made before *cutoff*."""
    with _opened_key_dir(area) as key_fd:
        return key_fd is not None and os.fstat(key_fd).st_mtime < cutoff


def _remove_area(area: StagingArea) -> None:
    with _descriptors() as opened:
        try:
            opened.append(_open_anchor(area.anchor))
            opened.append(_open_level(opened[-1], STAGING_DIRNAME, create=False))
        except StagingRefused:
            return
        left = _remove_entry(opened[-1], area.key, _LAYOUT_DEPTH - 1)
        with contextlib.suppress(OSError):
            os.rmdir(STAGING_DIRNAME, dir_fd=opened[-2])
    if left:
        # A count only: an entry's name is a staged file's name.
        logger.warning("terminal file staging left %d entries it couldn't remove", left)


def _remove_entry(parent_fd: int, name: str, depth: int) -> int:
    """Remove *name* below *parent_fd* without following links; returns entries left behind.

    A directory is descended into through its own descriptor, at most *depth*
    levels below *name*; anything else, a link included, is unlinked without being
    opened. An entry that can't be removed, say in a dir the terminal made read-only,
    is left and counted; nothing raised from here carries its name.
    """
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    if not stat.S_ISDIR(info.st_mode):
        return _unlink(parent_fd, name)
    if depth <= 0:
        return 1
    _checkpoint("before-descend")
    try:
        child = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        # Swapped for a link or a file since the stat: unlink that instead.
        return _unlink(parent_fd, name) if exc.errno in {errno.ELOOP, errno.ENOTDIR} else 1
    left = 0
    try:
        try:
            entries = os.listdir(child)
        except OSError:
            entries = []
            left += 1
        for entry in entries:
            left += _remove_entry(child, entry, depth - 1)
    finally:
        os.close(child)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except FileNotFoundError:
        pass
    except NotADirectoryError:
        left += _unlink(parent_fd, name)
    except OSError:
        # Not empty because something below stayed, or not removable itself.
        left = max(left, 1)
    return left


def _unlink(parent_fd: int, name: str) -> int:
    """Unlink a non-directory entry; 1 when it stays, 0 when it's gone."""
    try:
        os.unlink(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return 0
    except OSError:
        return 1
    return 0
