"""Record which files a block opens and which directories it scans under a root, and match
filesystem paths the same way on every platform."""

from __future__ import annotations

import builtins
import io
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest


def posix_path(path: Any) -> str:
    """*path* with ``/`` separators, so a fault predicate that names a path matches on every
    platform; a file descriptor, which names no path, as its number."""
    if not isinstance(path, (str, bytes, os.PathLike)):
        return str(path)
    return Path(os.fsdecode(path)).as_posix()


def record_file_access(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    binary_reads_only: bool = False,
    relative: bool = False,
) -> tuple[list[str], list[str]]:
    """From here on, the files opened and the directories scanned under *root*: what reached
    the filesystem there, through ``open``, ``io.open`` (which ``Path.open`` calls), or
    ``os.scandir`` and ``os.listdir``. *binary_reads_only* counts only binary reads, as a store
    reads its files; *relative* reports each path relative to *root*, with ``/`` separators.
    Containment is decided by path components, without touching the filesystem. The caller
    keeps its own faults and assertions; *monkeypatch* undoes the recording."""
    opened: list[str] = []
    scanned: list[str] = []
    real_open, real_scandir, real_listdir = io.open, os.scandir, os.listdir

    def record(path: Any, into: list[str]) -> None:
        if not isinstance(path, (str, bytes, os.PathLike)):
            return  # a file descriptor names no path
        candidate = Path(os.fsdecode(path))
        if candidate.is_relative_to(root):
            into.append(candidate.relative_to(root).as_posix() if relative else str(candidate))

    def recording_open(file: Any, mode: str = "r", *args: Any, **keywords: Any) -> Any:
        if not binary_reads_only or ("r" in mode and "b" in mode):
            record(file, opened)
        return real_open(file, mode, *args, **keywords)

    def recording_scandir(path: Any = ".") -> Any:
        record(path, scanned)
        return real_scandir(path)

    def recording_listdir(path: Any = ".") -> list[Any]:
        record(path, scanned)
        return real_listdir(path)

    monkeypatch.setattr(io, "open", recording_open)
    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(os, "scandir", recording_scandir)
    monkeypatch.setattr(os, "listdir", recording_listdir)
    return opened, scanned


class _ObservedReader:
    """A file handle that passes what each read returns to *observe*."""

    def __init__(self, handle: Any, observe: Callable[[Any], None]) -> None:
        self._handle, self._observe = handle, observe

    def _seen(self, data: Any, *size: Any) -> Any:
        if size[:1] != (0,):  # a zero-size request reads nothing
            self._observe(data)
        return data

    def read(self, *args: Any) -> Any:
        return self._seen(self._handle.read(*args), *args)

    def readline(self, *args: Any) -> Any:
        return self._seen(self._handle.readline(*args), *args)

    def readlines(self, *args: Any) -> list[Any]:
        return [self._seen(line) for line in self._handle.readlines(*args)]

    def readinto(self, buffer: Any) -> int:
        size = self._handle.readinto(buffer) or 0
        self._observe(bytes(memoryview(buffer)[:size]))
        return size

    def __iter__(self) -> _ObservedReader:
        return self

    def __next__(self) -> Any:
        return self._seen(next(self._handle))

    def __enter__(self) -> _ObservedReader:
        self._handle.__enter__()
        return self

    def __exit__(self, *exc: object) -> Any:
        return self._handle.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)


def _observe_reads(
    monkeypatch: pytest.MonkeyPatch, root: Path, observe: Callable[[str, Any], None]
) -> None:
    """Pass what each read of a file under *root* returns to *observe*, with the file's
    ``/``-separated path relative to *root*."""
    real_open = io.open

    def observing_open(file: Any, mode: str = "r", *args: Any, **keywords: Any) -> Any:
        handle = real_open(file, mode, *args, **keywords)
        if "r" not in mode or not isinstance(file, (str, bytes, os.PathLike)):
            return handle
        candidate = Path(os.fsdecode(file))
        if not candidate.is_relative_to(root):
            return handle
        key = candidate.relative_to(root).as_posix()
        return _ObservedReader(handle, lambda data: observe(key, data))

    monkeypatch.setattr(io, "open", observing_open)
    monkeypatch.setattr(builtins, "open", observing_open)


def count_bytes_read(monkeypatch: pytest.MonkeyPatch, root: Path) -> dict[str, int]:
    """Count the bytes each file under *root* returns to readers opened via ``open``/``io.open``,
    keyed by its ``/``-separated path relative to *root*. A text read counts as its UTF-8
    encoding. *monkeypatch* undoes the counting."""
    counts: dict[str, int] = {}

    def count(key: str, data: Any) -> None:
        size = len(data.encode("utf-8")) if isinstance(data, str) else len(data)
        counts[key] = counts.get(key, 0) + size

    _observe_reads(monkeypatch, root, count)
    return counts


def run_at_end_of_file(
    monkeypatch: pytest.MonkeyPatch, path: Path, action: Callable[[], None]
) -> None:
    """Run *action* once, when a ``read`` or ``readline`` of *path* first returns nothing and
    before that call returns: a write landing just as a reader reaches the end of the file,
    with that reader's handle still open. *monkeypatch* undoes the hook."""
    pending = True

    def observe(key: str, data: Any) -> None:
        nonlocal pending
        if pending and key == path.name and not data:
            pending = False
            action()

    _observe_reads(monkeypatch, path.parent, observe)
