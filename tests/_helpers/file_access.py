"""Record which files a block opens and which directories it scans under a root, and match
filesystem paths the same way on every platform."""

from __future__ import annotations

import builtins
import io
import os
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


class _CountingReader:
    """A file handle that adds what each read returns to *counts* under *key*."""

    def __init__(self, handle: Any, counts: dict[str, int], key: str) -> None:
        self._handle, self._counts, self._key = handle, counts, key

    def _count(self, data: Any) -> Any:
        self._counts[self._key] = self._counts.get(self._key, 0) + len(data)
        return data

    def read(self, *args: Any) -> Any:
        return self._count(self._handle.read(*args))

    def readline(self, *args: Any) -> Any:
        return self._count(self._handle.readline(*args))

    def readlines(self, *args: Any) -> list[Any]:
        return [self._count(line) for line in self._handle.readlines(*args)]

    def readinto(self, buffer: Any) -> int:
        size = self._handle.readinto(buffer) or 0
        self._counts[self._key] = self._counts.get(self._key, 0) + size
        return size

    def __iter__(self) -> _CountingReader:
        return self

    def __next__(self) -> Any:
        return self._count(next(self._handle))

    def __enter__(self) -> _CountingReader:
        self._handle.__enter__()
        return self

    def __exit__(self, *exc: object) -> Any:
        return self._handle.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)


def count_bytes_read(monkeypatch: pytest.MonkeyPatch, root: Path) -> dict[str, int]:
    """Count what each file under *root* returns to readers opened via ``open``/``io.open``,
    keyed by its ``/``-separated path relative to *root*; *monkeypatch* undoes the counting."""
    counts: dict[str, int] = {}
    real_open = io.open

    def counting_open(file: Any, mode: str = "r", *args: Any, **keywords: Any) -> Any:
        handle = real_open(file, mode, *args, **keywords)
        if "r" not in mode or not isinstance(file, (str, bytes, os.PathLike)):
            return handle
        candidate = Path(os.fsdecode(file))
        if not candidate.is_relative_to(root):
            return handle
        return _CountingReader(handle, counts, candidate.relative_to(root).as_posix())

    monkeypatch.setattr(io, "open", counting_open)
    monkeypatch.setattr(builtins, "open", counting_open)
    return counts
