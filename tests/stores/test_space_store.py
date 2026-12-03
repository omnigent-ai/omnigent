"""LocalSpaceStore: space metadata, owner index, create-only files and path safety."""

from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path

import pytest

import omnigent.stores.space_store.local as local_module
from omnigent.stores.space_store import (
    MAX_FILE_BYTES,
    CapacityExceeded,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    is_space_id,
)
from omnigent.stores.space_store.local import LocalSpaceStore

ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest.fixture
def store(tmp_path: Path) -> LocalSpaceStore:
    return LocalSpaceStore(str(tmp_path / "spaces"))


def test_spaces_are_created_listed_renamed_and_deleted_per_owner(
    store: LocalSpaceStore,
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


@pytest.mark.parametrize("space_id", ["", "../x", "A" * 32, "-a", "a" * 65, 7])
def test_malformed_ids_name_no_space(store: LocalSpaceStore, space_id: object) -> None:
    assert store.get(space_id) is None  # type: ignore[arg-type]


def test_a_store_reopened_on_the_same_directory_sees_the_same_spaces(tmp_path: Path) -> None:
    created = LocalSpaceStore(str(tmp_path)).create(ALICE, "Board")
    LocalSpaceStore(str(tmp_path)).space_files(created.id).mkdirs("code")
    assert LocalSpaceStore(str(tmp_path)).get(created.id) == created


def test_files_are_create_only_and_read_back(store: LocalSpaceStore) -> None:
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
    with pytest.raises(NotFound):
        files.list_paths("missing")
    with pytest.raises(NotFound):
        files.read_json("data/missing.json")


def test_mkdirs_reports_a_directory_deleted_mid_call_as_not_found(
    store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = store.space_files(store.create(ALICE, "Board").id)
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


def test_concurrent_creates_of_one_file_have_exactly_one_winner(store: LocalSpaceStore) -> None:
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


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../escape.json", "data/../x.json", "data//x.json", "a\\b", "./x", ""]
)
def test_unsafe_paths_are_refused(store: LocalSpaceStore, path: str) -> None:
    files = store.space_files(store.create(ALICE, "Board").id)
    with pytest.raises(InvalidInput):
        files.read_json(path)
    with pytest.raises(InvalidInput):
        files.mkdirs(path)


def test_a_symlink_cannot_lead_a_scope_outside_itself(
    store: LocalSpaceStore, tmp_path: Path
) -> None:
    space = store.create(ALICE, "Board")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.json").write_text('{"secret": true}')
    root = tmp_path / "spaces" / "spaces" / space.id / "files"
    os.symlink(outside, root / "link")
    with pytest.raises(InvalidInput):
        store.space_files(space.id).read_json("link/secret.json")


def test_corrupt_and_oversized_files_fail_closed(store: LocalSpaceStore, tmp_path: Path) -> None:
    space = store.create(ALICE, "Board")
    files = store.space_files(space.id)
    files.mkdirs("data")
    root = tmp_path / "spaces" / "spaces" / space.id / "files" / "data"
    (root / "bad.json").write_text("{not json")
    (root / "list.json").write_text("[1, 2]")
    (root / "nan.json").write_text('{"n": NaN}')
    for name in ("bad.json", "list.json", "nan.json"):
        with pytest.raises(CorruptData):
            files.read_json(f"data/{name}")
    with pytest.raises(CapacityExceeded):
        files.create_json("data/big.json", {"text": "x" * MAX_FILE_BYTES})
    with pytest.raises(InvalidInput):
        files.create_json("data/inf.json", {"n": float("inf")})


def test_each_user_has_their_own_files(store: LocalSpaceStore) -> None:
    for user in (ALICE, BOB, "../odd/user"):
        store.user_files(user).mkdirs("shelf")
        store.user_files(user).create_json("shelf/pins.json", {"owner": user})
    assert store.user_files(ALICE).read_json("shelf/pins.json") == {"owner": ALICE}
    assert store.user_files("../odd/user").read_json("shelf/pins.json") == {"owner": "../odd/user"}


def test_a_user_id_holding_a_separator_never_names_another_registrations_files(
    store: LocalSpaceStore,
) -> None:
    store.user_files("a", owner_registration="b").mkdirs("shelf")
    store.user_files("a", owner_registration="b").create_json("shelf/pins.json", {"owner": "a"})
    # An ID that spells "a" and "b" joined by a newline is another person's scope.
    with pytest.raises(NotFound):
        store.user_files("a\nb").read_json("shelf/pins.json")


def test_metadata_with_the_wrong_shape_is_corrupt(store: LocalSpaceStore, tmp_path: Path) -> None:
    space = store.create(ALICE, "Board")
    metadata = tmp_path / "spaces" / "spaces" / space.id / "space.json"
    metadata.write_text(json.dumps({"kind": "other", "id": space.id}))
    with pytest.raises(CorruptData):
        store.get(space.id)


def test_writes_after_a_deletion_fail_and_never_bring_its_files_back(
    store: LocalSpaceStore, tmp_path: Path
) -> None:
    space = store.create(ALICE, "Board")
    files = store.space_files(space.id)
    files.mkdirs("data/cards")
    assert store.delete(space.id) is True

    with pytest.raises(NotFound, match="Space not found"):
        files.mkdirs("data/cards/c1")
    with pytest.raises(NotFound, match="Space not found"):
        files.create_json("data/cards/x.json", {"a": 1})
    assert store.rename(space.id, "Renamed") is None
    assert not (tmp_path / "spaces" / "spaces" / space.id).exists()


def test_deletion_racing_renames_and_writes_leaves_nothing_behind(
    store: LocalSpaceStore, tmp_path: Path
) -> None:
    root = tmp_path / "spaces" / "spaces"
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
        assert not (root / space.id).exists(), trial
        assert store.get(space.id) is None


def test_reopening_removes_what_an_interrupted_deletion_left(tmp_path: Path) -> None:
    location = tmp_path / "spaces"
    store = LocalSpaceStore(str(location))
    kept = store.create(ALICE, "Board")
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


def test_reopening_removes_a_create_that_stopped_before_its_owner_marker(tmp_path: Path) -> None:
    location = tmp_path / "spaces"
    store = LocalSpaceStore(str(location))
    stopped = store.create(ALICE, "Half made")
    finished = store.create(ALICE, "Board")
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After the create commits, its sweep repairs another owner's stopped create, whose
    # index another process holds: that repair waits for a later sweep; the create stands.
    from omnigent.stores.space_store import local

    location = tmp_path / "spaces"
    store = LocalSpaceStore(str(location))
    stopped = store.create(BOB, "Half made")
    [marker] = (location / "owners").rglob(stopped.id)
    marker.unlink()
    note = location / ".creating" / stopped.id
    note.touch()
    os.utime(note, (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(local, "_OWNER_INDEX_WAIT_S", 0.05)

    with _hold_owner_index(store, location, BOB):
        board = store.create(ALICE, "Board")

    assert [space.id for space in store.iter_owned(ALICE)] == [board.id]
    assert note.exists()  # Left for a later sweep.
    LocalSpaceStore(str(location))
    assert not note.exists() and store.get(stopped.id) is None


def test_a_delete_succeeds_when_retiring_its_emptied_segment_finds_a_busy_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store import local

    monkeypatch.setattr(local, "_OWNER_SEGMENT_SIZE", 1)
    location = tmp_path / "spaces"
    store = LocalSpaceStore(str(location))
    first = store.create(ALICE, "First")
    second = store.create(ALICE, "Second")
    monkeypatch.setattr(local, "_OWNER_INDEX_WAIT_S", 0.05)

    with _hold_owner_index(store, location, ALICE):
        assert store.delete(first.id) is True

    assert store.get(first.id) is None
    assert [space.id for space in store.iter_owned(ALICE)] == [second.id]


def test_a_start_cleans_up_a_bounded_amount_and_never_lists_every_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store import local

    location = tmp_path / "spaces"
    store = LocalSpaceStore(str(location))
    for _ in range(5):
        store.create(ALICE, "Board")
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


def test_deleting_a_users_files_empties_their_scope(store: LocalSpaceStore) -> None:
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


def test_delete_tree_removes_a_file_or_a_directory_at_once(store: LocalSpaceStore) -> None:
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
    # The emptied path can be used again, even while the trash still holds the old tree.
    files.mkdirs("data/cards/c1")
    files.create_json("data/cards/c1/00000001.json", {"n": 2})
    assert files.read_json("data/cards/c1/00000001.json") == {"n": 2}


def test_delete_tree_detaches_at_once_and_removes_files_a_step_at_a_time(
    store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.stores.space_store import local

    monkeypatch.setattr(local, "_TRASH_ENTRIES_PER_CALL", 5)
    files = store.space_files(store.create(ALICE, "Board").id)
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


def _owned_pages(store: LocalSpaceStore, owner: str, limit: int) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor = None
    while True:
        page, cursor = store.list_owned_page(owner, limit=limit, after=cursor)
        pages.append([space.id for space in page])
        if cursor is None:
            return pages


def test_owned_spaces_page_through_once_and_skip_markers_left_by_a_deletion(
    store: LocalSpaceStore, tmp_path: Path
) -> None:
    made = sorted(store.create(ALICE, f"Board {n}").id for n in range(5))
    # A deletion that stopped before removing its owner marker.
    stale = made[1]
    store.delete(stale)
    (segment,) = (tmp_path / "spaces" / "owners").glob("*/s00000000")
    (segment / stale).touch()
    seen = [space_id for page in _owned_pages(store, ALICE, limit=2) for space_id in page]
    assert seen == [space_id for space_id in made if space_id != stale]
    assert sorted(space.id for space in store.iter_owned(ALICE)) == seen
    with pytest.raises(InvalidInput):
        store.list_owned_page(ALICE, limit=0)
    for cursor in ("../x", "s00000000", "s1/abc", made[0]):
        with pytest.raises(InvalidInput):
            store.list_owned_page(ALICE, limit=2, after=cursor)


def test_a_page_of_owned_spaces_reads_a_bounded_part_of_a_large_account(
    store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 3)
    made = [store.create(ALICE, f"Board {n}").id for n in range(10)]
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
    page, cursor = store.list_owned_page(ALICE, limit=2)
    # Only the first segment's markers: the head names where the segments start and end.
    assert listed == ["s00000000"] and len(page) == 2 and cursor
    listed.clear()

    # Deleting every space in the next two segments leaves them empty: a page lists at
    # most two of them, returns short, and still continues.
    for space_id in made[3:9]:
        store.delete(space_id)
    listed.clear()
    page, cursor = store.list_owned_page(ALICE, limit=2, after=cursor)
    assert len(listed) <= 2 and cursor is not None
    monkeypatch.setattr(local_module.os, "listdir", real_listdir)
    seen = [space_id for page in _owned_pages(store, ALICE, limit=2) for space_id in page]
    assert sorted(seen) == sorted([*made[:3], made[9]])
    # The emptied segments are gone, so later pages don't read them again.
    assert sorted(path.name for path in owner_dir.iterdir()) == [
        "head.json",
        "s00000000",
        "s00000003",
    ]


def test_retiring_a_first_segment_probes_a_bounded_number_of_missing_ones(
    store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first segment stays alive while many after it fill and empty; when it finally
    # empties, one request skips at most _HEAD_PROBES_PER_CALL missing segments and records
    # how far it got, and later pages carry on from there.
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 1)
    first = store.create(ALICE, "First").id
    passing = [store.create(ALICE, f"Passing {n}").id for n in range(30)]
    kept = store.create(ALICE, "Kept").id
    for space_id in passing:
        store.delete(space_id)
    owner_dir = next((tmp_path / "spaces" / "owners").iterdir())
    probes = 0
    real_exists = Path.exists

    def counting_exists(self: Path, *args: object, **kwargs: object) -> bool:
        nonlocal probes
        if self.parent == owner_dir and self.name.startswith("s"):
            probes += 1
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", counting_exists)
    store.delete(first)
    assert probes <= local_module._HEAD_PROBES_PER_CALL
    first_after, last = store._read_head(owner_dir)
    assert 0 < first_after < last
    # Each page probes no more than the bound, however many pages it takes.
    real_page = store.list_owned_page
    most = 0

    def page(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        nonlocal probes, most
        probes = 0
        result = real_page(*args, **kwargs)  # type: ignore[arg-type]
        most = max(most, probes)
        return result

    monkeypatch.setattr(store, "list_owned_page", page)
    seen = [space_id for page in _owned_pages(store, ALICE, limit=10) for space_id in page]
    assert seen == [kept]
    assert most <= local_module._HEAD_PROBES_PER_CALL


def test_emptied_segments_and_markers_a_deletion_left_dont_count_as_owned(
    store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 3)
    made = [store.create(ALICE, f"Board {n}").id for n in range(10)]
    # Three segments emptied, and in the newest a deletion that stopped after moving the
    # space away, leaving its marker.
    for space_id in made[:9]:
        store.delete(space_id)
    shutil.rmtree(tmp_path / "spaces" / "spaces" / made[9])
    assert store.owns_any(ALICE) is False
    owner_dir = next((tmp_path / "spaces" / "owners").iterdir())
    assert sorted(path.name for path in owner_dir.iterdir()) == ["head.json", "s00000003"]
    assert list((owner_dir / "s00000003").iterdir()) == []
    # A new space is owned again.
    store.create(ALICE, "Again")
    assert store.owns_any(ALICE) is True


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


def test_an_owner_registration_is_its_own_account(store: LocalSpaceStore) -> None:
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
    store: LocalSpaceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_module, "_TRASH_ENTRIES_PER_CALL", 12)
    big = store.create(ALICE, "Board")
    files = store.space_files(big.id)
    files.mkdirs("data")
    for n in range(40):
        files.create_json(f"data/{n:02d}.json", {"n": n})
    trash = tmp_path / "spaces" / ".trash"

    def left() -> int:
        return sum(len(names) + len(dirs) for _, dirs, names in os.walk(trash))

    # The space is gone at once; its files go a few at a time, with each later deletion.
    assert store.delete(big.id) is True
    assert store.get(big.id) is None
    assert left() > 0
    while left():
        before = left()
        store.delete(store.create(ALICE, "Scratch").id)
        assert left() < before


def test_draining_a_huge_trash_directory_reads_only_its_budget_of_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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


def test_a_store_opened_without_maintenance_touches_nothing_until_written(tmp_path: Path) -> None:
    location = tmp_path / "spaces"
    (location / ".trash" / "left").mkdir(parents=True)
    store = LocalSpaceStore(str(location / "absent"), maintain=False)
    assert not (location / "absent").exists()
    LocalSpaceStore(str(location), maintain=False)
    # Its trash is left for a store that maintains it.
    assert (location / ".trash" / "left").exists()
    files = store.user_files("alice")
    files.mkdirs("pending")
    files.create_json("pending/note.json", {"user_id": "alice"})
    assert files.read_json("pending/note.json") == {"user_id": "alice"}


def test_a_trashed_space_comes_back_with_its_files_until_its_window_passes(
    store: LocalSpaceStore,
) -> None:
    import time

    space = store.create(ALICE, "Board")
    store.space_files(space.id).mkdirs("data/cards")
    store.space_files(space.id).create_json("data/cards/one.json", {"title": "Ship"})

    assert store.supports_restore is True
    assert store.trash(space.id, keep_until=time.time() + 3600) is True
    # Gone for everyone at once, though its files are kept for a restore.
    assert store.get(space.id) is None
    assert store.trashed(space.id) == space
    assert list(store.iter_owned(ALICE)) == []
    assert store.trash(space.id, keep_until=time.time() + 3600) is False

    assert store.restore(space.id) == space
    assert store.trashed(space.id) is None
    assert store.get(space.id) == space
    assert [item.id for item in store.iter_owned(ALICE)] == [space.id]
    assert store.space_files(space.id).read_json("data/cards/one.json") == {"title": "Ship"}


def test_a_trashed_space_past_its_window_is_not_restored_and_is_purged(
    store: LocalSpaceStore,
) -> None:
    import time

    space = store.create(ALICE, "Board")
    store.space_files(space.id).mkdirs("data")
    assert store.trash(space.id, keep_until=time.time() - 1) is True

    assert store.trashed(space.id) is None
    assert store.restore(space.id) is None
    # Not purged until a purge step runs; then its files and its trash marker go.
    assert [item.id for item in store.purge_trash(now=time.time())] == [space.id]
    assert store.purge_trash(now=time.time()) == []
    assert not (Path(store.storage_location) / ".retained" / space.id).exists()
    assert store.restore(space.id) is None
    with pytest.raises(NotFound):
        store.space_files(space.id).read_json("data/none.json")


def test_purge_keeps_trash_whose_window_is_open_and_retries_refused_ones(
    store: LocalSpaceStore,
) -> None:
    import time

    now = time.time()
    open_window = store.create(ALICE, "Open")
    expired = store.create(ALICE, "Expired")
    store.trash(open_window.id, keep_until=now + 3600)
    store.trash(expired.id, keep_until=now - 1)
    retained = Path(store.storage_location) / ".retained"

    asked: list[str] = []

    def refuse(space_id: str) -> None:
        asked.append(space_id)
        raise OSError("grant store unavailable")

    # A refused purge keeps the space's files, and the open window is never asked about.
    assert store.purge_trash(now=now, before_purge=refuse) == []
    assert asked == [expired.id]
    assert (retained / expired.id).is_dir()

    assert [item.id for item in store.purge_trash(now=now)] == [expired.id]
    assert not (retained / expired.id).exists()
    assert (retained / open_window.id).is_dir()
    assert store.restore(open_window.id) == open_window


def test_a_restored_space_is_listed_again_past_a_segment_its_owner_retired(
    store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    # Two spaces to a segment: the first segment empties while the second one is trashed.
    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 2)
    first, second, third = (store.create(ALICE, name) for name in ("A", "B", "C"))
    store.trash(first.id, keep_until=time.time() + 3600)
    store.trash(second.id, keep_until=time.time() + 3600)
    assert [item.id for item in store.iter_owned(ALICE)] == [third.id]

    assert store.restore(first.id) == first
    assert sorted(item.id for item in store.iter_owned(ALICE)) == sorted([first.id, third.id])
    assert store.restore(second.id) == second
    # Listed by segment, then by ID within one, so compare as sets.
    assert sorted(item.id for item in store.iter_owned(ALICE)) == sorted(
        [first.id, second.id, third.id]
    )


def test_the_base_store_deletes_outright_and_restores_nothing(tmp_path: Path) -> None:
    import time

    from omnigent.stores.space_store import SpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create(ALICE, "Board")
    # A store that doesn't keep trash inherits the defaults: trash is a delete.
    assert SpaceStore.trash(store, space.id, keep_until=time.time() + 3600) is True
    assert store.get(space.id) is None
    assert SpaceStore.trashed(store, space.id) is None
    assert SpaceStore.restore(store, space.id) is None
    assert SpaceStore.purge_trash(store, now=time.time()) == []


def test_a_restored_space_takes_a_segment_with_room_when_its_own_is_full(
    store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setattr(local_module, "_OWNER_SEGMENT_SIZE", 2)
    first, second = store.create(ALICE, "A"), store.create(ALICE, "B")
    store.trash(first.id, keep_until=time.time() + 3600)
    store.trash(second.id, keep_until=time.time() + 3600)
    # The emptied segment fills again before the first space comes back.
    refills = [store.create(ALICE, name) for name in ("C", "D")]

    assert store.restore(first.id) == first
    owner_dir = store._owner_dir(ALICE)
    assert len(os.listdir(owner_dir / "s00000000")) == 2
    assert store._read_record(first.id)[1] == "s00000001"
    assert sorted(item.id for item in store.iter_owned(ALICE)) == sorted(
        [first.id, *(refill.id for refill in refills)]
    )


def test_a_listing_during_a_restore_never_drops_the_space_being_restored(
    store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    space = store.create(ALICE, "Board")
    store.trash(space.id, keep_until=time.time() + 3600)
    listings: list[threading.Thread] = []
    real_replace = os.replace

    def replace_after_a_listing_starts(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        # The space is put back: a listing starts meanwhile, sees the owner's marker and no
        # space yet, and must wait for the restore instead of removing the marker.
        if str(source).endswith(space.id) and "retained" in str(source):
            listing = threading.Thread(target=lambda: list(store.iter_owned(ALICE)))
            listing.start()
            listings.append(listing)
            time.sleep(0.2)
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(local_module.os, "replace", replace_after_a_listing_starts)
    assert store.restore(space.id) == space
    for listing in listings:
        listing.join(timeout=30)
    monkeypatch.setattr(local_module.os, "replace", real_replace)
    assert [item.id for item in store.iter_owned(ALICE)] == [space.id]


def test_a_trash_finishing_after_a_restore_leaves_the_restored_space_listed(
    store: LocalSpaceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    space = store.create(ALICE, "Board")
    real_unlist = store._unlist_trashed

    def restore_before_the_trash_unlists(owner_dir, segment, space_id):  # type: ignore[no-untyped-def]
        # The trash has released its lock; the space is put back before its marker is removed.
        assert store.restore(space_id) == space
        real_unlist(owner_dir, segment, space_id)

    monkeypatch.setattr(store, "_unlist_trashed", restore_before_the_trash_unlists)
    assert store.trash(space.id, keep_until=time.time() + 3600) is True
    assert [item.id for item in store.iter_owned(ALICE)] == [space.id]


def test_a_purge_in_another_instance_waits_for_a_restore_and_never_drops_its_sharing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    location = str(tmp_path / "spaces")
    restoring = LocalSpaceStore(location)
    purging = LocalSpaceStore(location)
    space = restoring.create(ALICE, "Board")
    restoring.trash(space.id, keep_until=time.time() + 3600)
    dropped: list[str] = []
    purges: list[threading.Thread] = []
    real_restorable_segment = restoring._restorable_segment

    def restorable_segment_while_purging(owner_dir, record, segment):  # type: ignore[no-untyped-def]
        # Purge runs in another instance while this restore holds the trashed space. Its window
        # has passed by then, so only the lock keeps it from dropping the space being restored.
        purge = threading.Thread(
            target=lambda: purging.purge_trash(now=time.time() + 7200, before_purge=dropped.append)
        )
        purge.start()
        purges.append(purge)
        time.sleep(0.2)
        return real_restorable_segment(owner_dir, record, segment)

    monkeypatch.setattr(restoring, "_restorable_segment", restorable_segment_while_purging)
    assert restoring.restore(space.id) == space
    for purge in purges:
        purge.join(timeout=30)
    assert dropped == []
    assert [item.id for item in restoring.iter_owned(ALICE)] == [space.id]


def test_a_second_restore_in_another_instance_leaves_the_first_restore_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    location = str(tmp_path / "spaces")
    first = LocalSpaceStore(location)
    second = LocalSpaceStore(location)
    space = first.create(ALICE, "Board")
    first.trash(space.id, keep_until=time.time() + 3600)
    results: list[object] = []
    competing: list[threading.Thread] = []
    real_restorable_segment = first._restorable_segment

    def restorable_segment_while_restoring_again(owner_dir, record, segment):  # type: ignore[no-untyped-def]
        # The second instance tries to restore the same space while this restore holds it.
        restore = threading.Thread(target=lambda: results.append(second.restore(space.id)))
        restore.start()
        competing.append(restore)
        time.sleep(0.2)
        return real_restorable_segment(owner_dir, record, segment)

    monkeypatch.setattr(first, "_restorable_segment", restorable_segment_while_restoring_again)
    assert first.restore(space.id) == space
    for restore in competing:
        restore.join(timeout=30)
    assert results == [None]
    assert [item.id for item in first.iter_owned(ALICE)] == [space.id]


def test_a_refused_purge_keeps_its_space_retryable_past_an_ordinary_trash_drain(
    store: LocalSpaceStore,
) -> None:
    import time

    expired = store.create(ALICE, "Expired")
    store.trash(expired.id, keep_until=time.time() - 1)
    retained = Path(store.storage_location) / ".retained" / expired.id
    asked: list[str] = []

    def refuse_then_drain(space_id: str) -> None:
        asked.append(space_id)
        # An ordinary trash drain runs meanwhile; it must not take a space awaiting its retry.
        store._empty_trash()
        if len(asked) == 1:
            raise OSError("grant store unavailable")

    assert store.purge_trash(now=time.time(), before_purge=refuse_then_drain) == []
    assert retained.is_dir()
    assert [
        item.id for item in store.purge_trash(now=time.time(), before_purge=refuse_then_drain)
    ] == [expired.id]
    assert asked == [expired.id, expired.id]
    assert not retained.exists()


def test_retained_and_owns_trashed_follow_the_window_until_the_purge(
    store: LocalSpaceStore,
) -> None:
    import time

    space = store.create(ALICE, "Board")
    assert store.retained(space.id) is False
    assert store.owns_trashed(ALICE) is False
    store.trash(space.id, keep_until=time.time() + 3600)
    assert store.retained(space.id) is True
    assert store.owns_trashed(ALICE) is True
    assert store.owns_trashed(BOB) is False
    # Past its window it is still kept until the purge, but no longer counts as theirs.
    store.trash(store.create(BOB, "Other").id, keep_until=time.time() - 1)
    assert store.owns_trashed(BOB) is False
    assert store.purge_trash(now=time.time() + 7200) != []
    assert store.retained(space.id) is False
    assert store.owns_trashed(ALICE) is False
