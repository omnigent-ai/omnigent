"""Which folders a priority text search looks at before the rest."""

from __future__ import annotations

import pytest

from omnigent.host import workspace_text_priority
from omnigent.host.workspace_text_priority import (
    MAX_CHANGED_DIRECTORIES,
    ordered_directories,
    weighted_change_directories,
)


def test_changed_folders_come_heaviest_first_by_lines_plus_one_per_file() -> None:
    changes = [("a/x.py", 10), ("b/y.py", 4), ("b/z.py", 4), ("c/w.py", 0)]
    # Eight lines each, but b has two files.
    even = [("a/x.py", 8), ("b/y.py", 4), ("b/z.py", 4)]

    # a weighs 11, b weighs 10, c weighs 1.
    assert weighted_change_directories(changes) == ["a", "b", "c"]
    # a weighs 9, b weighs 10.
    assert weighted_change_directories(even) == ["b", "a"]


def test_ties_go_to_path_order_and_the_root_is_left_out() -> None:
    assert weighted_change_directories([("top.py", 99), ("z/a", 1), ("m/a", 1)]) == ["m", "z"]


def test_a_folder_beneath_a_heavier_one_is_left_out() -> None:
    changes = [("src/a.py", 50), ("src/lib/b.py", 5), ("srcx/c.py", 1)]

    assert weighted_change_directories(changes) == ["src", "srcx"]


def test_at_most_the_cap_of_changed_folders() -> None:
    changes = [(f"d{index:03}/f.py", index) for index in range(100)]

    folders = weighted_change_directories(changes)

    assert len(folders) == MAX_CHANGED_DIRECTORIES
    assert folders[0] == "d099"


def test_ordered_folders_drop_the_root_repeats_and_what_was_searched() -> None:
    assert ordered_directories(["", "a/b", "a/b", "a/b/c", "a", "d"], ["d"]) == ["a/b", "a"]


@pytest.mark.parametrize("limit", [0, 1, 2, 10])
def test_ordered_folders_limit_the_kept_directories(limit: int) -> None:
    directories = ["", "a/b", "a/b", "a/b/c", "a", "d", "e"]

    assert ordered_directories(directories, ["d"], limit=limit) == ["a/b", "a", "e"][:limit]


def test_changed_folders_fill_the_cap_after_skipping_descendants() -> None:
    changes = [
        ("src/top.py", 100),
        *[(f"src/d{index:03}/file.py", 50) for index in range(100)],
        *[(f"other{index:03}/file.py", 1) for index in range(MAX_CHANGED_DIRECTORIES + 1)],
    ]

    assert weighted_change_directories(changes) == [
        "src",
        *[f"other{index:03}" for index in range(MAX_CHANGED_DIRECTORIES - 1)],
    ]


@pytest.mark.parametrize("directory_count", [100, 1000])
def test_changed_folders_stop_comparing_after_the_cap(
    monkeypatch: pytest.MonkeyPatch, directory_count: int
) -> None:
    comparisons = 0
    original_beneath = workspace_text_priority.beneath

    def counted_beneath(path: str, directory: str) -> bool:
        nonlocal comparisons
        comparisons += 1
        return original_beneath(path, directory)

    monkeypatch.setattr(workspace_text_priority, "beneath", counted_beneath)
    directories = [f"d{index:04}" for index in range(directory_count)]
    changes = [(f"{directory}/file.py", 1) for directory in directories]

    assert weighted_change_directories(changes) == directories[:MAX_CHANGED_DIRECTORIES]
    assert comparisons <= MAX_CHANGED_DIRECTORIES * (MAX_CHANGED_DIRECTORIES - 1) // 2
