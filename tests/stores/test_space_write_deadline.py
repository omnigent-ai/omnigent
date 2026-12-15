"""A Space write stops before its next file once its deadline passes or ownership moves."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.stores.space_store import deadline as deadline_module
from omnigent.stores.space_store import local as local_module
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore
from tests._helpers.file_access import posix_path


def _files(tmp_path: Path) -> LocalSpaceFiles:
    (tmp_path / "space").mkdir()
    (tmp_path / "tmp").mkdir()
    return LocalSpaceFiles(tmp_path / "space", tmp_path / "tmp")


def _slow_filesystem_while_staging(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make the staged write slow at the filesystem: the deadline passes while the temp file is
    being written, so the fence checked after staging must refuse. Only the file-open boundary is
    patched; the store's own staging and checks run unchanged."""
    now = [0.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real_fdopen = os.fdopen

    def slow_fdopen(fd, mode="r", *args, **keywords):  # type: ignore[no-untyped-def]
        now[0] = 5.0
        return real_fdopen(fd, mode, *args, **keywords)

    monkeypatch.setattr(os, "fdopen", slow_fdopen)
    return now


@pytest.mark.parametrize("operation", ["replace", "create"])
def test_a_write_whose_deadline_passes_while_staged_leaves_the_store_as_it_was_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    # The deadline passes while the temp file is written: a replace keeps its target, a create
    # leaves no file, and neither leaves its temp file behind.
    files = _files(tmp_path)
    target = tmp_path / "space" / "a.json"
    before = '{"name": "Board"}' if operation == "replace" else None
    if before is not None:
        target.write_text(before)
    _slow_filesystem_while_staging(monkeypatch)

    with pytest.raises(WriteDeadlineExceeded), write_fence(1.0):
        if operation == "replace":
            local_module._replace_file(tmp_path / "tmp", target, {"name": "Renamed"})
        else:
            files.create_json("a.json", {"x": 1})

    assert (target.read_text() if target.exists() else None) == before
    assert list((tmp_path / "tmp").iterdir()) == []


def _tree(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


@pytest.mark.parametrize(
    "refusal", ["past-its-deadline", "ownership-lost", "passes-while-a-level-is-made"]
)
def test_a_refused_write_makes_no_directory_past_its_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    # Refused from the start (past its deadline, or its ownership lost), a document create, which
    # claims capacity in a directory before it writes its record, changes nothing in the store,
    # not even a directory. A deadline that passes while one level is made stops before the next.
    from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits

    root = tmp_path / "spaces"
    store = LocalSpaceStore(str(root))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    before = _tree(root)

    if refusal == "passes-while-a-level-is-made":
        clock = [1000.0]
        monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        real_mkdir = os.mkdir

        def slow_mkdir(path: Any, *args: Any, **keywords: Any) -> None:
            real_mkdir(path, *args, **keywords)
            clock[0] += 10  # the filesystem took long to make this level

        monkeypatch.setattr(os, "mkdir", slow_mkdir)
        with pytest.raises(WriteDeadlineExceeded), write_fence(5.0, admitted_at=1000.0):
            files.mkdirs("data/.capacity/cards")
        assert clock[0] == 1010.0  # one level was made, as intended
        made = sorted(set(_tree(root)) - set(before))
        assert len(made) == 1 and Path(made[0]).parts[-2:] == ("data", ".capacity"), made
        return
    fence = (
        write_fence(-1.0) if refusal == "past-its-deadline" else write_fence(20.0, lambda: False)
    )
    with pytest.raises(WriteDeadlineExceeded), fence:
        documents = ImmutableDocumentStore(files, "state", limits=StoreLimits())
        documents.create("settings", "current", {"a": 1}, "o1", "alice@example.com")

    assert _tree(root) == before


@pytest.mark.parametrize("primitive", ["delete", "delete_tree"])
def test_a_fence_that_expires_while_a_delete_waits_moves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, primitive: str
) -> None:
    # Past its deadline from the start, the delete changes nothing, not even the trash. One whose
    # fence is valid when it starts and expires while the filesystem prepares the trash directory,
    # after every earlier wait, is still refused by the check made just before the move.
    root = tmp_path / "spaces"
    store = LocalSpaceStore(str(root))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})

    def delete() -> None:
        if primitive == "delete":
            store.delete(space.id)
        else:
            files.delete_tree("data/cards")

    before = _tree(root)
    with pytest.raises(WriteDeadlineExceeded), write_fence(-1.0):
        delete()
    assert _tree(root) == before

    clock = [1000.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    real_mkdir = os.mkdir

    def slow_mkdir(path: Any, *args: Any, **keywords: Any) -> None:
        if os.fspath(path).endswith(".trash"):
            clock[0] += 10  # the deadline passes while the filesystem prepares the trash
        real_mkdir(path, *args, **keywords)

    monkeypatch.setattr(os, "mkdir", slow_mkdir)
    with pytest.raises(WriteDeadlineExceeded), write_fence(5.0, admitted_at=1000.0):
        delete()

    assert clock[0] == 1010.0  # the deadline passed at the trash directory, as intended
    assert store.get(space.id) is not None
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}


def test_a_create_whose_deadline_passes_after_its_record_commits_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The record's file is the commit; its create index, written after it, is bookkeeping. A
    # deadline that passes in between must not fail the done create, and the index is written.
    from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits

    files = _files(tmp_path)
    store = ImmutableDocumentStore(files, "data", limits=StoreLimits())
    clock = [1000.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    real_link = os.link

    def late_after_the_record(source, target, *args, **keywords):  # type: ignore[no-untyped-def]
        real_link(source, target, *args, **keywords)
        if "/data/cards/" in posix_path(target) and "/." not in posix_path(target):
            clock[0] += 60  # the record committed; the deadline passes before its index

    monkeypatch.setattr(os, "link", late_after_the_record)
    with write_fence(5.0, admitted_at=1000.0):
        created = store.create("cards", "c1", {"title": "Ship"}, "op-1", "alice")
    assert clock[0] == 1060.0  # the deadline passed after the record's link, as intended

    assert store.get("cards", "c1").version == created.version
    indexed = files.list_paths("data/.creates/cards/c1")
    assert len(indexed) == 1, indexed
