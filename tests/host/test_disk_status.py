"""Tests for the host's free-space reading."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.host.disk_status import disk_level, read_disk_volumes

GIB = 1024**3


def test_each_filesystem_is_reported_once_and_missing_paths_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    volumes = read_disk_volumes([tmp_path, tmp_path / "sub", tmp_path / "missing"])
    [volume] = volumes
    assert Path(volume.path) in (tmp_path, *tmp_path.parents)
    assert 0 <= volume.free_bytes <= volume.total_bytes


@pytest.mark.parametrize(
    ("free_gib", "total_gib", "level"),
    [(99, 1000, 1), (101, 1000, 0), (19, 1000, 2), (9, 100, 1), (11, 100, 0), (2, 100, 2)],
)
def test_disk_level_lines(free_gib: int, total_gib: int, level: int) -> None:
    assert disk_level(free_gib * GIB, total_gib * GIB) == level
