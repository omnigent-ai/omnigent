"""A Space write stops before creating another file once its deadline has passed or its
ownership has moved."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.stores.space_store import deadline as deadline_module
from omnigent.stores.space_store import local as local_module
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore


def _files(tmp_path: Path) -> LocalSpaceFiles:
    (tmp_path / "space").mkdir()
    (tmp_path / "tmp").mkdir()
    return LocalSpaceFiles(tmp_path / "space", tmp_path / "tmp")


CREATE_FENCE_GRID = [
    # (fence seconds, ownership answer, refusal reason or None when the create goes through)
    pytest.param(60.0, lambda: True, None, id="inside-deadline-owned"),
    pytest.param(-1.0, lambda: True, "deadline", id="past-deadline"),
    pytest.param(60.0, lambda: False, "moved", id="ownership-moved"),
    pytest.param(60.0, lambda: None, "ownership_unknown", id="ownership-unknown"),
]


@pytest.mark.parametrize(("seconds", "owned", "refusal"), CREATE_FENCE_GRID)
def test_a_create_is_refused_only_past_its_deadline_or_without_confirmed_ownership(
    tmp_path: Path, seconds: float | None, owned, refusal: str | None
) -> None:
    files = _files(tmp_path)
    if refusal is None:
        with write_fence(seconds, owned):
            files.create_json("a.json", {"x": 1})
    else:
        with write_fence(seconds, owned), pytest.raises(WriteDeadlineExceeded) as refused:
            files.create_json("a.json", {"x": 1})
        assert refused.value.reason == refusal

    assert (tmp_path / "space" / "a.json").exists() is (refusal is None)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_rename_past_its_deadline_leaves_the_metadata_alone_for_every_replica(
    tmp_path: Path,
) -> None:
    from omnigent.stores.space_store.local import LocalSpaceStore

    former_owner = LocalSpaceStore(str(tmp_path / "spaces"))
    new_owner = LocalSpaceStore(str(tmp_path / "spaces"))
    space = former_owner.create("alice@example.com", "Board")

    with pytest.raises(WriteDeadlineExceeded), write_fence(-1.0):
        former_owner.rename(space.id, "Renamed")

    assert new_owner.get(space.id).name == "Board"


def test_a_rename_after_ownership_moved_leaves_the_metadata_alone_for_every_replica(
    tmp_path: Path,
) -> None:
    from omnigent.stores.space_store.local import LocalSpaceStore

    former_owner = LocalSpaceStore(str(tmp_path / "spaces"))
    new_owner = LocalSpaceStore(str(tmp_path / "spaces"))
    space = former_owner.create("alice@example.com", "Board")

    with pytest.raises(WriteDeadlineExceeded), write_fence(60.0, lambda: False):
        former_owner.rename(space.id, "Renamed")

    assert new_owner.get(space.id).name == "Board"


def test_a_rename_inside_its_deadline_is_seen_by_the_new_owner(tmp_path: Path) -> None:
    from omnigent.stores.space_store.local import LocalSpaceStore

    former_owner = LocalSpaceStore(str(tmp_path / "spaces"))
    new_owner = LocalSpaceStore(str(tmp_path / "spaces"))
    space = former_owner.create("alice@example.com", "Board")

    with write_fence(60.0, lambda: True):
        former_owner.rename(space.id, "Renamed")

    assert new_owner.get(space.id).name == "Renamed"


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


@pytest.mark.parametrize("operation", ["delete", "delete_tree", "delete_user_files"])
def test_an_expired_fence_stops_a_storage_delete_before_anything_moves(
    tmp_path: Path, operation: str
) -> None:
    # The deadline has already passed when the delete starts: nothing is moved to the trash.
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    user = store.user_files("alice@example.com")
    user.mkdirs("shelf")
    user.create_json("shelf/pins.json", {"pins": []})

    with pytest.raises(WriteDeadlineExceeded), write_fence(-1.0):
        if operation == "delete":
            store.delete(space.id)
        elif operation == "delete_tree":
            files.delete_tree("data/cards")
        else:
            store.delete_user_files("alice@example.com")

    assert store.get(space.id) is not None
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
    assert user.read_json("shelf/pins.json") == {"pins": []}


def test_a_fence_that_expires_while_a_delete_waits_for_the_metadata_lock_moves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fence is valid when the delete starts and expires while it waits for the metadata lock:
    # the check made under the lock must still refuse it before the directory moves.
    clock = [1000.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    real_lock = store._metadata_lock
    waiting = threading.Event()

    class _SignalsItsWait:
        def __enter__(self) -> bool:
            waiting.set()
            return real_lock.__enter__()

        def __exit__(self, *exc: object) -> None:
            real_lock.__exit__(*exc)

    store._metadata_lock = _SignalsItsWait()  # type: ignore[assignment]
    outcome: list[object] = []

    def delete() -> None:
        try:
            with write_fence(5.0):
                outcome.append(store.delete(space.id))
        except Exception as error:  # the test asserts on it below
            outcome.append(error)

    with real_lock:
        worker = threading.Thread(target=delete)
        worker.start()
        assert waiting.wait(10)
        clock[0] += 10  # the deadline passes while the delete waits for the lock
    worker.join(10)

    assert len(outcome) == 1 and isinstance(outcome[0], WriteDeadlineExceeded), outcome
    assert store.get(space.id) is not None
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
