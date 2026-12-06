"""Tests for the host's free-space reading."""

from __future__ import annotations

from pathlib import Path

from omnigent.host.disk_status import read_disk_volumes


def test_each_filesystem_is_reported_once_and_missing_paths_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    volumes = read_disk_volumes([tmp_path, tmp_path / "sub", tmp_path / "missing"])
    [volume] = volumes
    assert Path(volume.path) in (tmp_path, *tmp_path.parents)
    assert 0 <= volume.free_bytes <= volume.total_bytes
