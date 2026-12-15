"""Record which files a block opens and which directories it scans under a root."""

from __future__ import annotations

import builtins
import io
import os
from pathlib import Path
from typing import Any

import pytest


def record_file_access(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    binary_reads_only: bool = False,
    relative: bool = False,
) -> tuple[list[str], list[str]]:
    """From here on, the files opened and the directories scanned under *root*: what reached
    the filesystem there, through ``open``, ``io.open`` (which ``Path.open`` calls) or
    ``os.scandir``. *binary_reads_only* counts only binary reads, as a store reads its files;
    *relative* reports each path relative to *root*, with ``/`` separators. Containment is
    decided by path components, without touching the filesystem. The caller keeps its own faults
    and assertions; *monkeypatch* undoes the recording."""
    opened: list[str] = []
    scanned: list[str] = []
    real_open, real_scandir = io.open, os.scandir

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

    monkeypatch.setattr(io, "open", recording_open)
    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(os, "scandir", recording_scandir)
    return opened, scanned
