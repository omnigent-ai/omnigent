"""A Space write stops before creating another file once its deadline has passed or its
ownership has moved."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.local import LocalSpaceFiles


def _files(tmp_path: Path) -> LocalSpaceFiles:
    (tmp_path / "space").mkdir()
    (tmp_path / "tmp").mkdir()
    return LocalSpaceFiles(tmp_path / "space", tmp_path / "tmp")


def test_a_write_past_its_deadline_creates_no_file(tmp_path: Path) -> None:
    files = _files(tmp_path)
    with pytest.raises(WriteDeadlineExceeded), write_fence(-1.0):
        files.create_json("a.json", {"x": 1})
    assert not (tmp_path / "space" / "a.json").exists()


def test_a_write_whose_ownership_moved_creates_no_file(tmp_path: Path) -> None:
    files = _files(tmp_path)
    with pytest.raises(WriteDeadlineExceeded), write_fence(60.0, lambda: False):
        files.create_json("a.json", {"x": 1})
    assert not (tmp_path / "space" / "a.json").exists()


def test_a_write_inside_its_deadline_and_ownership_creates_its_file(tmp_path: Path) -> None:
    files = _files(tmp_path)
    with write_fence(60.0, lambda: True):
        files.create_json("a.json", {"x": 1})
    assert files.read_json("a.json") == {"x": 1}


def test_writes_outside_a_fence_are_not_checked(tmp_path: Path) -> None:
    files = _files(tmp_path)
    files.create_json("b.json", {"y": 2})
    assert files.read_json("b.json") == {"y": 2}
