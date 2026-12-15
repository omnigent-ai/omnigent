"""SpaceStore: space metadata, owner index, create-only files and path safety.

The store contract's scenarios run against both stores: the local one, and the
UC-volume one over the fake Files API with in-process locks. Scenarios that
reach into the local store's on-disk layout (its trash, segments and creation
notes) stay on the local store alone.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

import omnigent.stores.space_store.local as local_module
from omnigent.stores.space_store import (
    MAX_FILE_BYTES,
    Busy,
    CapacityExceeded,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    PrefixedFiles,
    SpaceFiles,
    SpaceStore,
    is_space_id,
)
from omnigent.stores.space_store import deadline as deadline_module
from omnigent.stores.space_store.deadline import write_fence
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.stores.fake_databricks_files import SpaceStoreCase, make_volume_space_store

ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest.fixture
def local_store(tmp_path: Path) -> LocalSpaceStore:
    return LocalSpaceStore(str(tmp_path / "spaces"))


@pytest.fixture(params=["local", "volume"])
def case(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[SpaceStoreCase]:
    """One store of each kind over its own storage, with the hooks its layout needs.

    The volume store coordinates through the in-process lock double, or
    through real Postgres advisory locks when the test database is one (the
    stores-postgres lane), so the whole contract runs on the locks production
    uses wherever the lane provides them.
    """
    if request.param == "local":
        store = LocalSpaceStore(str(tmp_path / "spaces"))
        local = SpaceStoreCase(kind="local", store=store, root=tmp_path / "spaces")
        yield local
        local.close()
        return
    # The Databricks extra and a test database are needed only for the volume
    # cases; local cases collect and run without either.
    pytest.importorskip("databricks.sdk")
    # The worker's database chooses the locks, so SQLite runs set up nothing.
    lock_db = request.getfixturevalue("_worker_db_uri") or None
    from sqlalchemy.engine import Engine

    store, files, coordinator = make_volume_space_store(db_uri=lock_db)
    engine = coordinator if isinstance(coordinator, Engine) else None
    volume = SpaceStoreCase(
        kind="volume",
        store=store,
        fake=files,
        locks=None if engine is not None else coordinator,
        engine=engine,
    )
    yield volume
    volume.close()
    if engine is not None:
        engine.dispose()


@pytest.fixture
def store(case: SpaceStoreCase) -> SpaceStore:
    return case.store


# Shared validators, decoders and wrappers run once, on the local store; the
# volume store repeats them unchanged, so its matrix keeps the cases whose
# outcome depends on the backend's own layout.
LOCAL_ONLY = pytest.mark.parametrize("case", ["local"], indirect=True)


def _written(case: SpaceStoreCase) -> object:
    """What shows a write: the volume's uploads, or each local file's inode, which an atomic
    replace changes (a timestamp may not, within one clock tick)."""
    if case.fake is not None:
        return [call for call in case.fake.calls if call.startswith("upload:")]
    assert case.root is not None
    return {str(path): path.stat().st_ino for path in case.root.rglob("*") if path.is_file()}


def test_spaces_are_created_listed_renamed_and_deleted_per_owner(
    case: SpaceStoreCase, store: SpaceStore
) -> None:
    first = store.create(ALICE, "Board")
    second = store.create(ALICE, "Report")
    other = store.create(BOB, "Tracker")
    assert len(first.id) == 32 and first.owner_id == ALICE

    assert sorted(space.id for space in store.iter_owned(ALICE)) == sorted([first.id, second.id])
    assert [space.id for space in store.iter_owned(BOB)] == [other.id]
    assert list(store.iter_owned("carol@example.com")) == []
    assert store.get_many([first.id, "f" * 32, other.id]) == {first.id: first, other.id: other}

    renamed = store.rename(first.id, "Launch board")
    assert renamed is not None and renamed.name == "Launch board"
    assert store.get(first.id) == renamed
    before = _written(case)
    assert store.rename(first.id, "Launch board") == renamed  # the stored name: nothing written
    assert _written(case) == before
    assert store.rename("f" * 32, "Nothing") is None

    store.space_files(first.id).mkdirs("data/cards")
    store.space_files(first.id).create_json("data/cards/one.json", {"title": "Ship"})
    assert store.delete(first.id) is True
    assert store.get(first.id) is None
    assert store.delete(first.id) is False
    assert [space.id for space in store.iter_owned(ALICE)] == [second.id]
    # The deleted space's files are gone too, and a new one starts empty.
    with pytest.raises(NotFound):
        store.space_files(first.id).read_json("data/cards/one.json")


@LOCAL_ONLY
@pytest.mark.parametrize("space_id", ["", "../x", "A" * 32, "-a", "a" * 65, 7])
def test_malformed_ids_name_no_space(store: SpaceStore, space_id: object) -> None:
    assert store.get(space_id) is None  # type: ignore[arg-type]


def test_a_store_reopened_on_the_same_storage_sees_the_same_spaces(case: SpaceStoreCase) -> None:
    created = case.store.create(ALICE, "Board")
    reopened = case.reopen()
    reopened.space_files(created.id).mkdirs("code")
    assert reopened.get(created.id) == created


def test_files_are_create_only_and_read_back(case: SpaceStoreCase, store: SpaceStore) -> None:
    files = store.space_files(store.create(ALICE, "Board").id)
    with pytest.raises(NotFound):
        files.create_json("data/x.json", {"n": 1})
    files.mkdirs("data")
    files.mkdirs("data")
    files.create_json("data/x.json", {"n": 1})
    with pytest.raises(Conflict):
        files.create_json("data/x.json", {"n": 2})
    assert files.read_json("data/x.json") == {"n": 1}
    files.mkdirs("data/sub")
    assert files.list_paths("data") == ["sub", "x.json"]
    if case.fake is not None:
        # The volume store's own pre-existence probe and file/directory
        # exclusion: the local store's plain create-only already covers
        # these, so they run where the behavior is new.
        with pytest.raises(Conflict):
            files.create_json("data/x.json", {"n": 1})
        assert files.read_json("data/x.json") == {"n": 1}
        with pytest.raises(Conflict):
            files.create_json("data/sub", {"n": 1})
        with pytest.raises(CorruptData, match="found a directory"):
            files.read_json("data/sub")
    with pytest.raises(NotFound):
        files.list_paths("missing")
    with pytest.raises(NotFound):
        files.read_json("data/missing.json")


def test_mkdirs_reports_a_directory_deleted_mid_call_as_not_found(
    local_store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = local_store.space_files(local_store.create(ALICE, "Board").id)
    files.mkdirs("data")
    real_mkdir = Path.mkdir

    # The race: os.mkdir finds the directory, then a deletion moves it away before mkdir's
    # own is_dir check, so mkdir(exist_ok=True) raises FileExistsError.
    def mkdir_racing_a_deletion(self: Path, *args: object, **kwargs: object) -> None:
        if self.name == "data":
            self.rename(self.with_name("data.deleted"))
            raise FileExistsError(str(self))
        real_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", mkdir_racing_a_deletion)
    with pytest.raises(NotFound):
        files.mkdirs("data/sub")


def test_concurrent_creates_of_one_file_have_exactly_one_winner(store: SpaceStore) -> None:
    files = store.space_files(store.create(ALICE, "Board").id)
    files.mkdirs("slots")
    outcomes: list[str] = []
    start = threading.Barrier(8)

    def write(index: int) -> None:
        start.wait()
        try:
            files.create_json("slots/00000001.json", {"writer": index})
            outcomes.append("won")
        except Conflict:
            outcomes.append("lost")

    threads = [threading.Thread(target=write, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["lost"] * 7 + ["won"]
    # Staging files never show up in a listing.
    assert files.list_paths("slots") == ["00000001.json"]


@LOCAL_ONLY
@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../escape.json", "data/../x.json", "data//x.json", "a\\b", "./x", ""]
)
def test_unsafe_paths_are_refused(case: SpaceStoreCase, store: SpaceStore, path: str) -> None:
    space = store.create(ALICE, "Board")
    files = store.space_files(space.id)
    files.create_json("x.json", {"warm": True})
    files.mkdirs("data")
    assert case.root is not None
    before = sorted(str(entry.relative_to(case.root)) for entry in case.root.rglob("*"))

    for operation in (
        files.read_json,
        files.list_paths,
        files.mkdirs,
        lambda refused: files.create_json(refused, {"x": 1}),
        files.delete_tree,
    ):
        with pytest.raises(InvalidInput):
            operation(path)

    assert sorted(str(entry.relative_to(case.root)) for entry in case.root.rglob("*")) == before


def test_cached_root_file_still_requires_a_relative_path(local_store: LocalSpaceStore) -> None:
    from omnigent.stores.space_store.cache import SpaceCache

    space = local_store.create(ALICE, "Board")
    files = local_store.space_files(space.id)
    files.create_json("x.json", {"warm": True})
    cached = SpaceCache().files(files, space.id, "shared")
    assert cached.read_json("x.json") == {"warm": True}
    # Both names split into the same directory and filename. The cache must validate
    # before looking up that key, even though a hit would never reach the store.
    with pytest.raises(InvalidInput):
        cached.read_json("/x.json")
    assert files.read_json("x.json") == {"warm": True}


def test_a_symlink_cannot_lead_a_scope_outside_itself(
    local_store: LocalSpaceStore, tmp_path: Path
) -> None:
    space = local_store.create(ALICE, "Board")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.json").write_text('{"secret": true}')
    root = tmp_path / "spaces" / "spaces" / space.id / "files"
    os.symlink(outside, root / "link")
    with pytest.raises(InvalidInput):
        local_store.space_files(space.id).read_json("link/secret.json")


@LOCAL_ONLY
def test_corrupt_and_oversized_files_fail_closed(case: SpaceStoreCase, store: SpaceStore) -> None:
    space = store.create(ALICE, "Board")
    files = store.space_files(space.id)
    files.mkdirs("data")
    case.write_raw(case.space_file_path(space.id, "data/bad.json"), b"{not json")
    case.write_raw(case.space_file_path(space.id, "data/list.json"), b"[1, 2]")
    case.write_raw(case.space_file_path(space.id, "data/nan.json"), b'{"n": NaN}')
    for name in ("bad.json", "list.json", "nan.json"):
        with pytest.raises(CorruptData):
            files.read_json(f"data/{name}")
    with pytest.raises(CapacityExceeded):
        files.create_json("data/big.json", {"text": "x" * MAX_FILE_BYTES})
    with pytest.raises(InvalidInput):
        files.create_json("data/inf.json", {"n": float("inf")})


def test_each_user_has_their_own_files(store: SpaceStore) -> None:
    for user in (ALICE, BOB, "../odd/user"):
        store.user_files(user).mkdirs("shelf")
        store.user_files(user).create_json("shelf/pins.json", {"owner": user})
    assert store.user_files(ALICE).read_json("shelf/pins.json") == {"owner": ALICE}
    assert store.user_files("../odd/user").read_json("shelf/pins.json") == {"owner": "../odd/user"}


@LOCAL_ONLY
def test_a_user_id_holding_a_separator_never_names_another_registrations_files(
    store: SpaceStore,
) -> None:
    store.user_files("a", owner_registration="b").mkdirs("shelf")
    store.user_files("a", owner_registration="b").create_json("shelf/pins.json", {"owner": "a"})
    # An ID that spells "a" and "b" joined by a newline is another person's scope.
    with pytest.raises(NotFound):
        store.user_files("a\nb").read_json("shelf/pins.json")


@LOCAL_ONLY
def test_metadata_with_the_wrong_shape_is_corrupt(case: SpaceStoreCase, store: SpaceStore) -> None:
    space = store.create(ALICE, "Board")
    case.write_raw(
        case.space_metadata_path(space.id), json.dumps({"kind": "other", "id": space.id}).encode()
    )
    with pytest.raises(CorruptData):
        store.get(space.id)


def test_writes_after_a_deletion_fail_and_never_bring_its_files_back(
    case: SpaceStoreCase, store: SpaceStore
) -> None:
    space = store.create(ALICE, "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/x.json", {"a": 1})
    assert store.delete(space.id) is True

    with pytest.raises(NotFound, match="Space not found"):
        files.mkdirs("data/cards/c1")
    with pytest.raises(NotFound, match="Space not found"):
        files.create_json("data/cards/y.json", {"a": 2})
    if case.fake is not None:
        # The volume's generations hide the tree before its cleanup runs.
        with pytest.raises(NotFound):
            files.read_json("data/cards/x.json")
        with pytest.raises(NotFound):
            files.list_paths("data/cards")
    assert store.rename(space.id, "Renamed") is None
    if case.fake is None:
        # The local store detaches the scope at once: the whole directory goes.
        assert not (case.root / "spaces" / space.id).exists()
    else:
        # The volume store's deferred cleanup empties it.
        case.drain_to_completion()
        assert not case.space_scope_files(space.id)


def test_deletion_racing_renames_and_writes_leaves_nothing_behind(
    case: SpaceStoreCase, store: SpaceStore
) -> None:
    for trial in range(8):
        space = store.create(ALICE, "Board")
        files = store.space_files(space.id)
        start = threading.Barrier(21)
        failures: list[BaseException] = []

        def rename(
            number: int, space_id: str = space.id, barrier=start, failures=failures
        ) -> None:
            barrier.wait()
            try:
                store.rename(space_id, f"Name {number}")
            except BaseException as exc:
                failures.append(exc)

        def write(number: int, scope=files, barrier=start, failures=failures) -> None:
            barrier.wait()
            try:
                scope.mkdirs(f"data/cards/c{number}")
                scope.create_json(f"data/cards/c{number}/00000001.json", {"n": number})
            except NotFound:
                pass  # Deleted first: refused, as it should be.
            except Busy:
                pass  # A racing deletion's lock on the volume store: retryable.
            except Conflict as exc:
                if exc.reason != "busy":  # The same on the local store.
                    failures.append(exc)
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=rename, args=(n,)) for n in range(10)]
        threads += [threading.Thread(target=write, args=(n,)) for n in range(10)]
        for thread in threads:
            thread.start()
        start.wait()
        store.delete(space.id)
        for thread in threads:
            thread.join()
        assert failures == [], (trial, failures)
        if case.kind == "local":
            assert not (case.root / "spaces" / space.id).exists(), trial
        case.drain_to_completion()
        assert not case.space_scope_files(space.id), trial
        assert store.get(space.id) is None


def test_reopening_removes_what_an_interrupted_deletion_left(
    local_store: LocalSpaceStore, tmp_path: Path
) -> None:
    location = tmp_path / "spaces"
    kept = local_store.create(ALICE, "Board")
    (location / ".trash" / "leftover" / "files").mkdir(parents=True)
    # Creates that stopped before their metadata: each left its note.
    old = 1_000_000_000
    orphan = location / "spaces" / ("a" * 32)
    (orphan / "files" / "data").mkdir(parents=True)
    fresh = location / "spaces" / ("b" * 32)
    (fresh / "files").mkdir(parents=True)
    for space_id, stamp in (("a" * 32, old), ("b" * 32, None)):
        note = location / ".creating" / space_id
        note.touch()
        if stamp is not None:
            os.utime(note, (stamp, stamp))

    LocalSpaceStore(str(location))
    assert not (location / ".trash" / "leftover").exists()
    assert not orphan.exists()
    assert not (location / ".creating" / ("a" * 32)).exists()
    # Maybe a create still in progress, and live spaces, are left alone.
    assert fresh.exists()
    assert (location / "spaces" / kept.id / "space.json").exists()


def test_reopening_removes_a_create_that_stopped_before_its_owner_marker(
    local_store: LocalSpaceStore, tmp_path: Path
) -> None:
    location = tmp_path / "spaces"
    stopped = local_store.create(ALICE, "Half made")
    finished = local_store.create(ALICE, "Board")
    # One create stopped after its metadata but before its owner marker; the other
    # finished but couldn't clear its note. Both notes are old.
    [marker] = (location / "owners").rglob(stopped.id)
    marker.unlink()
    old = 1_000_000_000
    for space in (stopped, finished):
        note = location / ".creating" / space.id
        note.touch()
        os.utime(note, (old, old))

    reopened = LocalSpaceStore(str(location))
    # The space no one was handed is gone, so owner pages and account cleanup agree.
    assert reopened.get(stopped.id) is None
    assert not (location / "spaces" / stopped.id).exists()
    assert reopened.get(finished.id) == finished
    assert [space.id for space in reopened.iter_owned(ALICE)] == [finished.id]
    assert not list((location / ".creating").iterdir())


def _hold_owner_index(store: LocalSpaceStore, location: Path, owner: str):  # type: ignore[no-untyped-def]
    """Another process's hold on *owner*'s owner index."""
    from filelock import FileLock

    name = store._owner_dir(owner).name
    (location / ".locks").mkdir(exist_ok=True)
    return FileLock(str(location / ".locks" / f"{name}.lock"))


def test_a_create_succeeds_when_its_cleanup_of_an_old_note_finds_a_busy_index(
    local_store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After the create commits, its sweep repairs another owner's stopped create, whose
    # index another process holds: that repair waits for a later sweep; the create stands.
    from omnigent.stores.space_store import local

    location = tmp_path / "spaces"
    stopped = local_store.create(BOB, "Half made")
    [marker] = (location / "owners").rglob(stopped.id)
    marker.unlink()
    note = location / ".creating" / stopped.id
    note.touch()
    os.utime(note, (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(local, "_OWNER_INDEX_WAIT_S", 0.05)

    with _hold_owner_index(local_store, location, BOB):
        board = local_store.create(ALICE, "Board")

    assert [space.id for space in local_store.iter_owned(ALICE)] == [board.id]
    assert note.exists()  # Left for a later sweep.
    LocalSpaceStore(str(location))
    assert not note.exists() and local_store.get(stopped.id) is None


def test_a_delete_succeeds_when_retiring_its_emptied_segment_finds_a_busy_index(
    case: SpaceStoreCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The emptied segment's retirement happens after the deletion commits;
    # a busy owner index defers it instead of failing the committed answer.
    if case.fake is None:
        from omnigent.stores.space_store import local

        monkeypatch.setattr(local, "_OWNER_SEGMENT_SIZE", 1)
        first = case.store.create(ALICE, "First")
        second = case.store.create(ALICE, "Second")
        monkeypatch.setattr(local, "_OWNER_INDEX_WAIT_S", 0.05)
        with _hold_owner_index(case.store, case.root, ALICE):
            assert case.store.delete(first.id) is True
    else:
        import threading

        import omnigent.stores.space_store.databricks_volume as volume_module

        monkeypatch.setattr(volume_module, "_OWNER_SEGMENT_SIZE", 1)
        monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.05)
        first = case.store.create(ALICE, "First")
        second = case.store.create(ALICE, "Second")
        # Another thread holds Alice's owner index: the same thread's
        # re-entrant hold must not mask the contention.
        owner_dir = case.store._owner_dir(ALICE, None)
        held, release = threading.Event(), threading.Event()

        def holder() -> None:
            with case.store._name_lock(owner_dir, "index", query_name="hold", timeout_s=10):
                held.set()
                release.wait(10)

        thread = threading.Thread(target=holder)
        thread.start()
        assert held.wait(10)
        try:
            assert case.store.delete(first.id) is True
        finally:
            release.set()
            thread.join(10)

    assert case.store.get(first.id) is None
    assert [space.id for space in case.store.iter_owned(ALICE)] == [second.id]


def test_a_delete_succeeds_when_its_deadline_passes_after_it_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The delete commits when its directory moves to the trash; a fence that has since
    # expired, met while retiring the emptied first segment, must not fail the done delete or
    # skip its cleanup.
    from omnigent.stores.space_store import local

    location = tmp_path / "spaces"
    store = LocalSpaceStore(str(location))
    first = store.create(ALICE, "First")
    fillers = [store.create(ALICE, "Filler") for _ in range(local._OWNER_SEGMENT_SIZE - 1)]
    second = store.create(ALICE, "Second")
    for filler in fillers:
        assert store.delete(filler.id)
    clock = [1000.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    real_replace = os.replace

    def replace_then_fence_fails(source, target, *args, **keywords):  # type: ignore[no-untyped-def]
        real_replace(source, target, *args, **keywords)
        if ".trash" in Path(target).parts:
            clock[0] += 60

    monkeypatch.setattr(os, "replace", replace_then_fence_fails)

    with write_fence(20.0, lambda: True):
        assert store.delete(first.id) is True
    assert clock[0] >= 1060.0  # the deadline passed once the directory reached the trash

    assert store.get(first.id) is None
    assert [space.id for space in store.iter_owned(ALICE)] == [second.id]
    assert not list((location / ".trash").iterdir())


def test_a_start_cleans_up_a_bounded_amount_and_never_lists_every_space(
    local_store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store import local

    location = tmp_path / "spaces"
    LocalSpaceStore(str(location))
    for _ in range(5):
        local_store.create(ALICE, "Board")
    # A large deleted tree, and many creates that stopped long ago.
    for n in range(50):
        (location / ".trash" / "big" / f"d{n}").mkdir(parents=True)
        (location / ".trash" / "big" / f"d{n}" / "f.json").write_text("{}")
    old = 1_000_000_000
    (location / ".creating").mkdir(exist_ok=True)
    for n in range(80):
        note = location / ".creating" / f"{n:032x}"
        note.touch()
        os.utime(note, (old, old))
    monkeypatch.setattr(local, "_TRASH_ENTRIES_PER_CALL", 30)
    listed: list[str] = []
    real_scandir = os.scandir

    def watching(path):  # type: ignore[no-untyped-def]
        listed.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(local.os, "scandir", watching)
    LocalSpaceStore(str(location))
    # One step: some of the trash and some notes, and the spaces directory isn't listed.
    assert not any(path.endswith("/spaces") for path in listed)
    assert (location / ".trash" / "big").exists()
    assert 0 < len(list((location / ".creating").iterdir())) < 80
    # Later steps finish it.
    for _ in range(20):
        LocalSpaceStore(str(location))
    assert not (location / ".trash" / "big").exists()
    assert list((location / ".creating").iterdir()) == []


def test_deleting_a_users_files_empties_their_scope(store: SpaceStore) -> None:
    files = store.user_files(ALICE)
    files.mkdirs("shelf/pins")
    files.create_json("shelf/pins/all.json", {"items": []})
    store.user_files(BOB).mkdirs("shelf")

    store.delete_user_files(ALICE)
    store.delete_user_files(ALICE)
    with pytest.raises(NotFound):
        files.list_paths("shelf")
    assert store.user_files(BOB).list_paths("shelf") == []


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("0123456789abcdef0123456789abcdef", True),  # this store's IDs
        ("102717306144392", True),  # another store's decimal IDs
        ("board-1", True),
        ("", False),
        ("-board", False),
        ("Board", False),
        ("a/b", False),
        ("a" * 65, False),
        (123, False),
    ],
)
def test_space_ids_follow_the_store_contract(value: object, valid: bool) -> None:
    assert is_space_id(value) is valid


def test_delete_tree_removes_a_file_or_a_directory_at_once(
    case: SpaceStoreCase, store: SpaceStore
) -> None:
    files = store.space_files(store.create(ALICE, "Board").id)
    assert files.supports_delete
    files.mkdirs("data/cards/c1")
    files.create_json("data/cards/c1/00000001.json", {"n": 1})
    files.create_json("data/cards/one.json", {"n": 1})
    files.delete_tree("data/cards/one.json")
    assert files.list_paths("data/cards") == ["c1"]
    files.delete_tree("data/cards/c1")
    assert files.list_paths("data/cards") == []
    files.delete_tree("data/cards/missing")  # nothing to delete is not an error
    # Deleting an already-deleted directory again, before any cleanup ran,
    # is a no-op too: the retired tree is not a file, nor live.
    files.delete_tree("data/cards/c1")
    assert files.list_paths("data/cards") == []
    # The emptied path can be used again, even while the trash still holds the old tree.
    files.mkdirs("data/cards/c1")
    files.create_json("data/cards/c1/00000001.json", {"n": 2})
    assert files.read_json("data/cards/c1/00000001.json") == {"n": 2}
    # A deleted directory reads NotFound before any cleanup runs, and a
    # file replaces it at once: the local store moved the tree away, and
    # the volume store brings its deferred removal of the retired tree
    # forward, so neither store reports a collision that is no file.
    files.mkdirs("data/swap")
    files.create_json("data/swap/old.json", {"n": 1})
    files.delete_tree("data/swap")
    with pytest.raises(NotFound):
        files.read_json("data/swap")
    files.create_json("data/swap", {"kind": "file"})
    assert files.read_json("data/swap") == {"kind": "file"}
    case.drain_to_completion()
    # The replacement file survives the cleanup of the tree it replaced.
    case.drain_to_completion()
    assert files.read_json("data/swap") == {"kind": "file"}
    # A deleted directory leaves the path free for a file, and that file
    # then excludes a directory at the same logical path — whichever
    # physical representation either kind uses — so one logical path
    # never holds both, and deleting it removes exactly that kind.
    files.delete_tree("data/cards/c1")
    case.drain_to_completion()
    files.create_json("data/cards/c1", {"kind": "file"})
    with pytest.raises(InvalidInput, match="in the way"):
        files.mkdirs("data/cards/c1")
    files.delete_tree("data/cards/c1")
    with pytest.raises(NotFound):
        files.read_json("data/cards/c1")
    # The reverse: a directory excludes a file at its logical path, and a
    # successful deletion of either kind leaves the exact path unreadable.
    files.mkdirs("data/cards/c1")
    with pytest.raises(Conflict, match="already exists"):
        files.create_json("data/cards/c1", {"kind": "file"})
    files.delete_tree("data/cards/c1")
    with pytest.raises(NotFound):
        files.read_json("data/cards/c1")
    with pytest.raises(NotFound):
        files.list_paths("data/cards/c1")
    # A file ancestor refuses the whole chain, whichever representation
    # either side would take, and the file keeps its contents.
    files.create_json("data/cards/c1", {"kind": "file"})
    with pytest.raises(InvalidInput, match="in the way"):
        files.mkdirs("data/cards/c1/deeper/leaf")
    assert files.read_json("data/cards/c1") == {"kind": "file"}
    assert files.list_paths("data/cards") == ["c1"]
    files.delete_tree("data/cards/c1")
    with pytest.raises(NotFound):
        files.read_json("data/cards/c1")
    # The first segment after cleanup: a file at a deleted top-level
    # directory's path refuses a directory beneath it, whichever store.
    files.delete_tree("data")
    case.drain_to_completion()
    files.create_json("data", {"kind": "file"})
    with pytest.raises(InvalidInput, match="in the way"):
        files.mkdirs("data/leaf")
    assert files.read_json("data") == {"kind": "file"}


def test_delete_tree_detaches_at_once_and_removes_files_a_step_at_a_time(
    local_store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.stores.space_store import local

    monkeypatch.setattr(local, "_TRASH_ENTRIES_PER_CALL", 5)
    files = local_store.space_files(local_store.create(ALICE, "Board").id)
    files.mkdirs("data/big")
    for n in range(40):
        files.create_json(f"data/big/{n:03d}.json", {"n": n})
    files.delete_tree("data/big")
    # Gone from the scope at once; its files go a few at a time.
    with pytest.raises(NotFound):
        files.list_paths("data/big")
    trash = tmp_path / "spaces" / ".trash"
    assert sum(1 for _ in trash.rglob("*.json")) > 30
    files.mkdirs("data/big")
    files.create_json("data/big/000.json", {"n": "new"})
    assert files.read_json("data/big/000.json") == {"n": "new"}
    # Later deletions each remove a few more until the trash is empty.
    for n in range(20):
        files.create_json(f"data/tmp{n}.json", {})
        files.delete_tree(f"data/tmp{n}.json")
    assert not any(trash.rglob("*.json"))


def _owned_pages(store: SpaceStore, owner: str, limit: int) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor = None
    while True:
        page, cursor = store.list_owned_page(owner, limit=limit, after=cursor)
        pages.append([space.id for space in page])
        if cursor is None:
            return pages


def test_owned_spaces_page_through_once_and_skip_markers_left_by_a_deletion(
    case: SpaceStoreCase, store: SpaceStore
) -> None:
    made = sorted(store.create(ALICE, f"Board {n}").id for n in range(5))
    # A page that fills on the last item of its read wave keeps a cursor while
    # unread markers remain: every page but the last is full, and each space
    # comes once, in order.
    pages = _owned_pages(store, ALICE, limit=2)
    assert [len(page) for page in pages] == [2, 2, 1]
    assert [space_id for page in pages for space_id in page] == made
    # A deletion that stopped before removing its owner marker.
    stale = made[1]
    store.delete(stale)
    case.leave_stale_marker(stale, ALICE, None)
    seen = [space_id for page in _owned_pages(store, ALICE, limit=2) for space_id in page]
    assert seen == [space_id for space_id in made if space_id != stale]
    assert sorted(space.id for space in store.iter_owned(ALICE)) == seen
    # A marker aged past the grace is reclaimed under the owner lock —
    # removed physically, not only skipped by the page's answer.
    case.leave_stale_marker(stale, ALICE, None)
    case.age_stale_marker(stale, ALICE, None)
    kept = [space_id for space_id in made if space_id != stale]
    assert [space.id for space in store.list_owned_page(ALICE, limit=10)[0]] == kept
    assert stale not in case.owner_markers(ALICE)
    with pytest.raises(InvalidInput):
        store.list_owned_page(ALICE, limit=0)
    for cursor in ("../x", "s00000000", "s1/abc", made[0]):
        with pytest.raises(InvalidInput):
            store.list_owned_page(ALICE, limit=2, after=cursor)


def test_a_page_of_owned_spaces_reads_a_bounded_part_of_a_large_account(
    local_store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 3)
    made = [local_store.create(ALICE, f"Board {n}").id for n in range(10)]
    owner_dir = next((tmp_path / "spaces" / "owners").iterdir())
    assert sorted(path.name for path in owner_dir.iterdir()) == [
        "head.json",
        "s00000000",
        "s00000001",
        "s00000002",
        "s00000003",
    ]
    listed: list[str] = []
    real_listdir = os.listdir

    def counting_listdir(path: object) -> list[str]:
        listed.append(Path(str(path)).name)
        return real_listdir(path)

    monkeypatch.setattr(local_module.os, "listdir", counting_listdir)
    page, cursor = local_store.list_owned_page(ALICE, limit=2)
    # Only the first segment's markers: the head names where the segments start and end.
    assert listed == ["s00000000"] and len(page) == 2 and cursor
    listed.clear()

    # Deleting every space in the next two segments leaves them empty: a page lists at
    # most two of them, returns short, and still continues.
    for space_id in made[3:9]:
        local_store.delete(space_id)
    listed.clear()
    page, cursor = local_store.list_owned_page(ALICE, limit=2, after=cursor)
    assert len(listed) <= 2 and cursor is not None
    monkeypatch.setattr(local_module.os, "listdir", real_listdir)
    seen = [space_id for page in _owned_pages(local_store, ALICE, limit=2) for space_id in page]
    assert sorted(seen) == sorted([*made[:3], made[9]])
    # The emptied segments are gone, so later pages don't read them again.
    assert sorted(path.name for path in owner_dir.iterdir()) == [
        "head.json",
        "s00000000",
        "s00000003",
    ]


def test_retiring_a_first_segment_probes_a_bounded_number_of_missing_ones(
    local_store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first segment stays alive while many after it fill and empty; when it finally
    # empties, one request skips at most _HEAD_PROBES_PER_CALL missing segments and records
    # how far it got, and later pages carry on from there.
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 1)
    first = local_store.create(ALICE, "First").id
    passing = [local_store.create(ALICE, f"Passing {n}").id for n in range(30)]
    kept = local_store.create(ALICE, "Kept").id
    for space_id in passing:
        local_store.delete(space_id)
    owner_dir = next((tmp_path / "spaces" / "owners").iterdir())
    probes = 0
    real_exists = Path.exists

    def counting_exists(self: Path, *args: object, **kwargs: object) -> bool:
        nonlocal probes
        if self.parent == owner_dir and self.name.startswith("s"):
            probes += 1
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", counting_exists)
    local_store.delete(first)
    assert probes <= local_module._HEAD_PROBES_PER_CALL
    first_after, last = local_store._read_head(owner_dir)
    assert 0 < first_after < last
    # Each page probes no more than the bound, however many pages it takes.
    real_page = local_store.list_owned_page
    most = 0

    def page(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        nonlocal probes, most
        probes = 0
        result = real_page(*args, **kwargs)  # type: ignore[arg-type]
        most = max(most, probes)
        return result

    monkeypatch.setattr(local_store, "list_owned_page", page)
    seen = [space_id for page in _owned_pages(local_store, ALICE, limit=10) for space_id in page]
    assert seen == [kept]
    assert most <= local_module._HEAD_PROBES_PER_CALL


def test_emptied_segments_and_markers_a_deletion_left_dont_count_as_owned(
    local_store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 3)
    made = [local_store.create(ALICE, f"Board {n}").id for n in range(10)]
    # Three segments emptied, and in the newest a deletion that stopped after moving the
    # space away, leaving its marker.
    for space_id in made[:9]:
        local_store.delete(space_id)
    shutil.rmtree(tmp_path / "spaces" / "spaces" / made[9])
    assert local_store.owns_any(ALICE) is False
    owner_dir = next((tmp_path / "spaces" / "owners").iterdir())
    assert sorted(path.name for path in owner_dir.iterdir()) == ["head.json", "s00000003"]
    assert list((owner_dir / "s00000003").iterdir()) == []
    # A new space is owned again.
    local_store.create(ALICE, "Again")
    assert local_store.owns_any(ALICE) is True


def test_two_stores_on_one_directory_never_lose_each_others_owner_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Store B retires an emptied segment while store A, another process on the same
    # directory, starts a new segment for a create: B must not write back the head it read.
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 1)
    store_a = LocalSpaceStore(str(tmp_path / "spaces"))
    store_b = LocalSpaceStore(str(tmp_path / "spaces"))
    first = store_a.create(ALICE, "First").id
    kept = store_a.create(ALICE, "Kept").id
    # A deletion that stopped after removing the space and its marker left s00000000 empty.
    (owner_dir,) = (tmp_path / "spaces" / "owners").iterdir()
    (owner_dir / "s00000000" / first).unlink()
    shutil.rmtree(tmp_path / "spaces" / "spaces" / first)
    real_write_head = LocalSpaceStore._write_head
    created: list[str] = []
    workers: list[threading.Thread] = []

    def write_head(self: LocalSpaceStore, owner_dir: Path, first_n: int, last_n: int) -> None:
        if self is store_b and not workers:
            # A's create starts while B holds the head it is about to rewrite, and gets as far
            # as it can before B writes.
            worker = threading.Thread(
                target=lambda: created.append(store_a.create(ALICE, "Racing").id)
            )
            workers.append(worker)
            worker.start()
            worker.join(timeout=0.5)
        real_write_head(self, owner_dir, first_n, last_n)

    monkeypatch.setattr(LocalSpaceStore, "_write_head", write_head)
    store_b.list_owned_page(ALICE, limit=10)
    workers[0].join(timeout=10)
    assert created
    seen = [space_id for page in _owned_pages(store_a, ALICE, limit=10) for space_id in page]
    assert sorted(seen) == sorted([kept, *created])


def test_an_owner_registration_is_its_own_account(store: SpaceStore) -> None:
    old = store.create(ALICE, "Old", owner_registration="g1")
    store.user_files(ALICE, owner_registration="g1").mkdirs("shelf")
    new = store.create(ALICE, "New", owner_registration="g2")

    assert [g.id for g in store.iter_owned(ALICE, owner_registration="g2")] == [new.id]
    assert store.get(old.id).owner_registration == "g1"
    with pytest.raises(NotFound):
        store.user_files(ALICE, owner_registration="g2").list_paths("shelf")
    store.delete_user_files(ALICE, owner_registration="g2")
    assert store.user_files(ALICE, owner_registration="g1").list_paths("shelf") == []


def test_a_deleted_spaces_files_are_removed_a_bounded_number_at_a_time(
    local_store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_module, "_TRASH_ENTRIES_PER_CALL", 12)
    big = local_store.create(ALICE, "Board")
    files = local_store.space_files(big.id)
    files.mkdirs("data")
    for n in range(40):
        files.create_json(f"data/{n:02d}.json", {"n": n})
    trash = tmp_path / "spaces" / ".trash"

    def left() -> int:
        return sum(len(names) + len(dirs) for _, dirs, names in os.walk(trash))

    # The space is gone at once; its files go a few at a time, with each later deletion.
    assert local_store.delete(big.id) is True
    assert local_store.get(big.id) is None
    assert left() > 0
    while left():
        before = left()
        local_store.delete(local_store.create(ALICE, "Scratch").id)
        assert left() < before


def test_draining_a_huge_trash_directory_reads_only_its_budget_of_entries(
    local_store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One detached space with a huge directory (frontend revisions have no lifetime bound):
    # each step looks at no more entries than its budget, wherever they are in the tree.
    trash = tmp_path / ".trash"
    huge = trash / "tree-1" / "files" / "revisions"
    huge.mkdir(parents=True)
    for n in range(300):
        (huge / f"{n:04d}.json").write_text("{}")
    examined = 0
    real_scandir = os.scandir

    class CountingScandir:
        def __init__(self, path: object) -> None:
            self._it = real_scandir(path)

        def __enter__(self) -> CountingScandir:
            return self

        def __exit__(self, *exc: object) -> None:
            self._it.close()

        def __iter__(self) -> CountingScandir:
            return self

        def __next__(self) -> os.DirEntry[str]:
            nonlocal examined
            entry = next(self._it)
            examined += 1
            return entry

    monkeypatch.setattr(local_module.os, "scandir", CountingScandir)
    steps = 0
    while trash.exists() and any(trash.iterdir()):
        examined = 0
        removed = local_module._drain_trash(trash, budget=20)
        assert removed > 0
        # The budget, plus the levels walked back down after removing a directory.
        assert examined <= 20 + 4
        steps += 1
        assert steps < 100
    assert steps >= 300 // 20
    assert list(trash.iterdir()) == []


def test_a_store_opened_without_maintenance_touches_nothing_until_written(
    tmp_path: Path,
) -> None:
    location = tmp_path / "spaces"
    (location / ".trash" / "left").mkdir(parents=True)
    local = LocalSpaceStore(str(location / "absent"), maintain=False)
    assert not (location / "absent").exists()
    LocalSpaceStore(str(location), maintain=False)
    # Its trash is left for a store that maintains it.
    assert (location / ".trash" / "left").exists()
    files = local.user_files("alice")
    files.mkdirs("pending")
    files.create_json("pending/note.json", {"user_id": "alice"})
    assert files.read_json("pending/note.json") == {"user_id": "alice"}


def test_batch_reads_answer_each_path_as_reading_it_alone_does(
    case: SpaceStoreCase, store: SpaceStore
) -> None:
    files = store.space_files(store.create(ALICE, "Board").id)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"n": 1})
    files.create_json("data/cards/two.json", {"n": 2})

    results = files.read_json_batch(
        ["data/cards/one.json", "data/cards/missing.json", "data/cards/two.json"]
    )
    assert [(result.value, type(result.error)) for result in results] == [
        ({"n": 1}, type(None)),
        (None, NotFound),
        ({"n": 2}, type(None)),
    ]
    # A path the one-at-a-time read refuses is refused the same way.
    results = files.read_json_batch(["../escape.json"])
    assert isinstance(results[0].error, InvalidInput)

    listings = files.list_paths_batch(["data/cards", "data/missing", "../escape"])
    assert [(listing.value, type(listing.error)) for listing in listings] == [
        (["one.json", "two.json"], type(None)),
        (None, NotFound),
        (None, InvalidInput),
    ]

    # A re-created directory — the live generation address — reads back
    # as corrupt data, matching a directory read on either store.
    files.mkdirs("data/swap")
    files.create_json("data/swap/old.json", {"n": 1})
    files.delete_tree("data/swap")
    files.mkdirs("data/swap")
    with pytest.raises(CorruptData, match="found a directory"):
        files.read_json("data/swap")
    batched = files.read_json_batch(["data/swap"])[0]
    assert isinstance(batched.error, CorruptData)

    # A deleted directory answers the same both ways, before the deferred
    # cleanup removes it and after.
    files.delete_tree("data/cards")
    alone_error: Exception | None = None
    try:
        files.read_json("data/cards")
    except Exception as error:  # compared with the batch's below
        alone_error = error
    batched = files.read_json_batch(["data/cards"])[0]
    assert alone_error is not None
    assert type(batched.error) is type(alone_error)
    case.drain_to_completion()
    batched = files.read_json_batch(["data/cards"])[0]
    assert isinstance(batched.error, NotFound)
    with pytest.raises(NotFound):
        files.read_json("data/cards")

    # A malformed pointer under one branch spoils only that branch: a
    # healthy sibling and an invalid path keep their own answers, in both
    # batch reads, as reading each alone does.
    if case.fake is not None:
        files.mkdirs("data/good")
        files.create_json("data/good/x.json", {"n": 1})
        files.mkdirs("data/bad")
        files.create_json("data/bad/x.json", {"n": 2})
        files.delete_tree("data/bad")
        pointer = next(path for path in case.fake.tree() if path.endswith("/.p/data/bad/.ptr"))
        case.fake.write_raw(f"{pointer}/not-a-number", b"")
        with pytest.raises(CorruptData):
            files.read_json("data/bad/x.json")
        reads = files.read_json_batch(["data/good/x.json", "data/bad/x.json", "../escape"])
        assert reads[0].value == {"n": 1}
        assert isinstance(reads[1].error, CorruptData)
        assert isinstance(reads[2].error, InvalidInput)
        listings = files.list_paths_batch(["data/good", "data/bad", "../escape"])
        assert listings[0].value == ["x.json"]
        assert isinstance(listings[1].error, CorruptData)
        assert isinstance(listings[2].error, InvalidInput)


class _Noting(SpaceFiles):
    """The local files, noting the batch calls that reach them."""

    def __init__(self, inner: SpaceFiles) -> None:
        self.inner = inner
        self.supports_delete = inner.supports_delete
        self.batches_reads = inner.batches_reads
        self.batches: list[list[str]] = []

    def exclusive(self, name: str):  # type: ignore[override]
        return self.inner.exclusive(name)

    def read_json(self, path: str) -> dict:
        return self.inner.read_json(path)

    def create_json(self, path: str, value: dict) -> None:
        self.inner.create_json(path, value)

    def read_json_batch(self, paths):
        self.batches.append(list(paths))
        return self.inner.read_json_batch(paths)

    def list_paths(self, path: str) -> list[str]:
        return self.inner.list_paths(path)

    def list_paths_batch(self, paths):
        self.batches.append(list(paths))
        return self.inner.list_paths_batch(paths)

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        return self.inner.list_page(path, after=after, limit=limit)

    def mkdirs(self, path: str) -> None:
        self.inner.mkdirs(path)

    def delete_tree(self, path: str) -> None:
        self.inner.delete_tree(path)


@LOCAL_ONLY
def test_batch_reads_forward_through_a_prefix(store: SpaceStore) -> None:
    files = store.space_files(store.create(ALICE, "Board").id)
    files.mkdirs("code/data/cards")
    files.create_json("code/data/cards/one.json", {"n": 1})
    noted = _Noting(files)
    noted.batches_reads = True  # the capability propagates to the scoped files
    scoped = PrefixedFiles(noted, "code")

    results = scoped.read_json_batch(["data/cards/one.json", "data/cards/missing.json"])
    assert [(result.value, type(result.error)) for result in results] == [
        ({"n": 1}, type(None)),
        (None, NotFound),  # missing at code/data/cards/missing.json, not data/cards
    ]
    listings = scoped.list_paths_batch(["data/cards"])
    assert [(listing.value, type(listing.error)) for listing in listings] == [
        (["one.json"], type(None)),
    ]
    # The batches reached the inner scope with the paths it holds, forwarded —
    # not answered one at a time by the outer scope's own default hooks.
    assert noted.batches == [
        ["code/data/cards/one.json", "code/data/cards/missing.json"],
        ["code/data/cards"],
    ]
    assert scoped.batches_reads is True
    # A path outside the scope is refused per path, as reading it alone is.
    results = scoped.read_json_batch(["../escape.json", "data/cards/one.json"])
    assert isinstance(results[0].error, InvalidInput)
    assert results[1].value == {"n": 1}


class _CountingCapability(_Noting):
    """The local files, counting each time their batching capability is read."""

    def __init__(self, inner: SpaceFiles) -> None:
        self.capability_reads = 0
        super().__init__(inner)

    @property
    def batches_reads(self) -> bool:  # type: ignore[override]
        self.capability_reads += 1
        return self._batches_reads

    @batches_reads.setter
    def batches_reads(self, value: bool) -> None:
        self._batches_reads = value


@LOCAL_ONLY
def test_a_prefix_asks_its_inner_store_for_batching_only_when_read(store: SpaceStore) -> None:
    """PrefixedFiles asks its inner store for batches_reads only when read, not when built."""
    inner = _CountingCapability(store.space_files(store.create(ALICE, "Board").id))
    scoped = PrefixedFiles(inner, "code")
    assert inner.capability_reads == 0

    inner.batches_reads = True
    assert scoped.batches_reads is True
    assert inner.capability_reads == 1
    # Each read asks again, so a change in the inner store shows through.
    inner.batches_reads = False
    assert scoped.batches_reads is False
    assert inner.capability_reads == 2
