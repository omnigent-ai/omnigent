"""The document store's commit hook: called once per committed change, never for a replay."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
from omnigent.stores.space_store.local import LocalSpaceFiles


def _files(tmp_path: Path) -> LocalSpaceFiles:
    root = tmp_path / "scope"
    temporary = tmp_path / "tmp"
    root.mkdir()
    temporary.mkdir()
    return LocalSpaceFiles(root, temporary)


def test_each_committed_change_is_reported_once_and_a_replay_reports_nothing(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, str, str, bool]] = []
    store = ImmutableDocumentStore(
        _files(tmp_path),
        "data",
        limits=StoreLimits(),
        committed=lambda collection, record_id, version, deleted: calls.append(
            (collection, record_id, version, deleted)
        ),
    )

    created = store.create("cards", "c1", {"title": "Ship"}, "op-1", "alice")
    store.create("cards", "c1", {"title": "Ship"}, "op-1", "alice")  # the same operation again
    deleted = store.delete("cards", "c1", created.version, "op-2", "alice")

    assert [(c, r, d) for c, r, _v, d in calls] == [("cards", "c1", False), ("cards", "c1", True)]
    assert calls[0][2] == created.version
    assert calls[1][2] == deleted.version


def test_a_committed_create_is_reported_even_when_its_index_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    files = _files(tmp_path)
    store = ImmutableDocumentStore(
        files,
        "data",
        limits=StoreLimits(),
        committed=lambda collection, record_id, version, deleted: calls.append(record_id),
    )

    def broken_index(path: str, value: dict) -> None:
        if "/.creates/" in path:
            # The create-index file's own write fails, after the record has committed.
            raise OSError("index write stopped")
        original_create(path, value)

    original_create = files.create_json
    monkeypatch.setattr(files, "create_json", broken_index)
    with pytest.raises(OSError):
        store.create("cards", "c1", {"title": "Ship"}, "op-1", "alice")

    assert calls == ["c1"]
