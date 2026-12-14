"""A Space write stops before creating another file once its deadline has passed or its
ownership has moved."""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.stores.space_store import NotFound, SpaceFiles
from omnigent.stores.space_store import deadline as deadline_module
from omnigent.stores.space_store import local as local_module
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore


def _files(tmp_path: Path) -> LocalSpaceFiles:
    (tmp_path / "space").mkdir()
    (tmp_path / "tmp").mkdir()
    return LocalSpaceFiles(tmp_path / "space", tmp_path / "tmp")


def _stored(files: SpaceFiles, path: str) -> bool:
    try:
        files.read_json(path)
    except NotFound:
        return False
    return True


FENCE_CASES = [
    # (operation, fence seconds, ownership answer, refusal reason or None when it commits).
    # Every fence state on a create, and an expired deadline on every other storage write.
    pytest.param("create", 60.0, lambda: True, None, id="create-owned-inside-its-deadline"),
    pytest.param("create", -1.0, lambda: True, "deadline", id="create-past-its-deadline"),
    pytest.param("create", 60.0, lambda: False, "moved", id="create-ownership-moved"),
    pytest.param("create", 60.0, lambda: None, "ownership_unknown", id="create-ownership-unknown"),
    pytest.param("rename", -1.0, lambda: True, "deadline", id="rename-past-its-deadline"),
    pytest.param("delete", -1.0, lambda: True, "deadline", id="delete-past-its-deadline"),
    pytest.param(
        "delete_tree", -1.0, lambda: True, "deadline", id="delete_tree-past-its-deadline"
    ),
]


@pytest.mark.parametrize(("operation", "seconds", "owned", "refusal"), FENCE_CASES)
def test_a_storage_write_commits_only_inside_its_deadline_with_ownership_confirmed(
    tmp_path: Path, operation: str, seconds: float, owned, refusal: str | None
) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    writes = {
        "create": lambda: files.create_json("data/cards/two.json", {"title": "New"}),
        "rename": lambda: store.rename(space.id, "Renamed"),
        "delete": lambda: store.delete(space.id),
        "delete_tree": lambda: files.delete_tree("data/cards"),
    }

    with contextlib.ExitStack() as stack:
        if refusal is not None:
            refused = stack.enter_context(pytest.raises(WriteDeadlineExceeded))
        stack.enter_context(write_fence(seconds, owned))
        writes[operation]()
    if refusal is not None:
        assert refused.value.reason == refusal

    # Another replica on the same directory sees the write only if it committed.
    committed = refusal is None
    replica = LocalSpaceStore(str(tmp_path / "spaces"))
    seen = replica.get(space.id)
    assert (seen is None) is (committed and operation == "delete")
    if seen is not None:
        assert seen.name == ("Renamed" if committed and operation == "rename" else "Board")
        replica_files = replica.space_files(space.id)
        assert _stored(replica_files, "data/cards/two.json") is (
            committed and operation == "create"
        )
        assert _stored(replica_files, "data/cards/one.json") is not (
            committed and operation == "delete_tree"
        )
    assert not any(Path(store._tmp_dir).glob("stage-*"))  # no staged file is left behind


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


def test_a_replace_whose_deadline_passes_while_staged_leaves_the_target_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_filesystem_while_staging(monkeypatch)
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    target = tmp_path / "space.json"
    target.write_text('{"name": "Board"}')

    with pytest.raises(WriteDeadlineExceeded), write_fence(1.0):
        local_module._replace_file(temporary, target, {"name": "Renamed"})

    assert target.read_text() == '{"name": "Board"}'
    assert list(temporary.iterdir()) == []


def test_a_create_whose_deadline_passes_while_staged_leaves_no_file_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_filesystem_while_staging(monkeypatch)
    files = _files(tmp_path)

    with pytest.raises(WriteDeadlineExceeded), write_fence(1.0):
        files.create_json("a.json", {"x": 1})

    assert not (tmp_path / "space" / "a.json").exists()
    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_fence_that_expires_while_a_delete_waits_for_the_metadata_lock_moves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fence is valid when the delete starts and expires while it waits for the metadata lock,
    # held here as another writer would hold it: the check made under the lock must still refuse
    # it before the directory moves.
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    clock = [1000.0]
    checked = threading.Event()

    def monotonic() -> float:
        checked.set()  # the delete has checked its fence once, before it waits for the lock
        return clock[0]

    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=monotonic))
    outcome: list[object] = []

    def delete() -> None:
        try:
            with write_fence(5.0, admitted_at=1000.0):
                outcome.append(store.delete(space.id))
        except Exception as error:  # the test asserts on it below
            outcome.append(error)

    with store._metadata_lock:  # the store's own lock, taken by another holder
        worker = threading.Thread(target=delete)
        worker.start()
        assert checked.wait(10)
        clock[0] += 10  # the deadline passes while the delete waits for the lock
    worker.join(10)

    assert len(outcome) == 1 and isinstance(outcome[0], WriteDeadlineExceeded), outcome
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
        if "/data/cards/" in str(target) and "/." not in str(target):
            clock[0] += 60  # the record committed; the deadline passes before its index

    monkeypatch.setattr(os, "link", late_after_the_record)
    with write_fence(5.0, admitted_at=1000.0):
        created = store.create("cards", "c1", {"title": "Ship"}, "op-1", "alice")

    assert store.get("cards", "c1").version == created.version
    indexed = files.list_paths("data/.creates/cards/c1")
    assert len(indexed) == 1, indexed
