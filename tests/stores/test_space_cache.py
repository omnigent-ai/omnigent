"""The owner's file cache and group commit: hits, revalidation, bounds, isolation and writes."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from omnigent.stores.space_store import Conflict, NotFound, SpaceFiles
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.group_commit import GroupCommit
from omnigent.stores.space_store.local import LocalSpaceFiles

SPACE = "a" * 32
SHARED = "shared"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class CountingFiles(SpaceFiles):
    """Delegates to *inner* and counts the store reads the cache lets through."""

    supports_delete = True

    def __init__(self, inner: SpaceFiles) -> None:
        self.inner = inner
        self.reads = 0
        self.listings = 0

    def read_json(self, path: str) -> dict:
        self.reads += 1
        return self.inner.read_json(path)

    def create_json(self, path: str, value: dict) -> None:
        self.inner.create_json(path, value)

    def list_paths(self, path: str) -> list[str]:
        self.listings += 1
        return self.inner.list_paths(path)

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        return self.inner.list_page(path, after=after, limit=limit)

    def mkdirs(self, path: str) -> None:
        self.inner.mkdirs(path)

    def delete_tree(self, path: str) -> None:
        self.inner.delete_tree(path)

    def fingerprint(self, path: str) -> object | None:
        return self.inner.fingerprint(path)


class NoFingerprintFiles(CountingFiles):
    """A store that cannot tell when its files change, so nothing may be cached."""

    def fingerprint(self, path: str) -> object | None:
        return None


@pytest.fixture
def scope(tmp_path: Path) -> LocalSpaceFiles:
    root = tmp_path / "scope"
    temporary = tmp_path / "tmp"
    root.mkdir()
    temporary.mkdir()
    return LocalSpaceFiles(root, temporary)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _cache(clock: Clock, **overrides: object) -> SpaceCache:
    options: dict = {
        "clock": clock,
        "revalidate_seconds": 60.0,
        "commit": GroupCommit(linger_seconds=0),
    }
    options.update(overrides)
    return SpaceCache(**options)


def _write(scope: LocalSpaceFiles, path: str, value: dict) -> None:
    scope.mkdirs(path.rsplit("/", 1)[0])
    scope.create_json(path, value)


def test_a_trusted_file_is_served_from_memory(scope: LocalSpaceFiles, clock: Clock) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    counting = CountingFiles(scope)
    files = _cache(clock).files(counting, SPACE, SHARED)

    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
    assert counting.reads == 1


def test_a_cached_value_cannot_be_changed_by_its_caller(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache(clock).files(CountingFiles(scope), SPACE, SHARED)
    files.read_json("data/cards/one.json")["title"] = "changed by caller"

    assert files.read_json("data/cards/one.json") == {"title": "Ship"}


def test_a_missing_file_is_not_cached_and_reads_through(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    counting = CountingFiles(scope)
    files = _cache(clock).files(counting, SPACE, SHARED)
    scope.mkdirs("data/cards")
    with pytest.raises(NotFound):
        files.read_json("data/cards/late.json")
    _write(scope, "data/cards/late.json", {"title": "Late"})

    assert files.read_json("data/cards/late.json") == {"title": "Late"}


def test_an_out_of_band_overwrite_is_seen_once_the_trust_window_passes(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache(clock).files(CountingFiles(scope), SPACE, SHARED)
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}

    (scope._root / "data/cards/one.json").write_text(json.dumps({"title": "Edited"}))
    # Within the window the cache may still answer with the old value.
    clock.now += 30
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
    # After it, the fingerprint no longer matches, the group is dropped, and the store answers.
    clock.now += 31
    assert files.read_json("data/cards/one.json") == {"title": "Edited"}


def test_a_store_without_fingerprints_is_never_cached(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    counting = NoFingerprintFiles(scope)
    files = _cache(clock).files(counting, SPACE, SHARED)

    files.read_json("data/cards/one.json")
    files.read_json("data/cards/one.json")
    assert counting.reads == 2


def test_listings_are_cached_and_a_write_updates_them(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    counting = CountingFiles(scope)
    files = _cache(clock).files(counting, SPACE, SHARED)

    assert files.list_paths("data/cards") == ["one.json"]
    assert files.list_paths("data/cards") == ["one.json"]
    assert counting.listings == 1

    files.create_json("data/cards/two.json", {"title": "Next"})
    assert files.list_paths("data/cards") == ["one.json", "two.json"]
    assert files.read_json("data/cards/two.json") == {"title": "Next"}


def test_list_page_pages_through_the_cached_listing(scope: LocalSpaceFiles, clock: Clock) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name})
    files = _cache(clock).files(CountingFiles(scope), SPACE, SHARED)

    first, more = files.list_page("data/cards", after=None, limit=2)
    second, more_after = files.list_page("data/cards", after=first[-1], limit=2)

    assert (first, more) == (["a.json", "b.json"], True)
    assert (second, more_after) == (["c.json"], False)


def test_a_conflicting_create_leaves_the_cached_value_alone(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    files = _cache(clock).files(CountingFiles(scope), SPACE, SHARED)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})

    with pytest.raises(Conflict):
        files.create_json("data/cards/one.json", {"title": "Other"})
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}


def test_a_write_is_cached_under_the_stores_fingerprint(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    counting = CountingFiles(scope)
    files = _cache(clock).files(counting, SPACE, SHARED)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    reads_before = counting.reads

    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
    assert counting.reads == reads_before


def test_deleting_a_tree_drops_what_was_cached_under_it(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache(clock).files(CountingFiles(scope), SPACE, SHARED)
    files.read_json("data/cards/one.json")

    files.delete_tree("data/cards")
    with pytest.raises(NotFound):
        files.read_json("data/cards/one.json")


def test_a_directory_created_by_mkdirs_refreshes_its_parent_listing(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    scope.mkdirs("data")
    files = _cache(clock).files(CountingFiles(scope), SPACE, SHARED)
    assert files.list_paths("data") == []

    files.mkdirs("data/cards")
    assert files.list_paths("data") == ["cards"]


def test_scopes_and_spaces_never_share_cached_files(
    scope: LocalSpaceFiles, clock: Clock, tmp_path: Path
) -> None:
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = LocalSpaceFiles(other_root, tmp_path / "tmp")
    _write(scope, "data/cards/one.json", {"owner": "shared"})
    _write(other, "data/cards/one.json", {"owner": "viewer"})
    cache = _cache(clock)

    shared = cache.files(CountingFiles(scope), SPACE, SHARED)
    viewer = cache.files(CountingFiles(other), SPACE, "viewer:key-of-bob")
    other_space = cache.files(CountingFiles(scope), "b" * 32, SHARED)

    assert shared.read_json("data/cards/one.json") == {"owner": "shared"}
    assert viewer.read_json("data/cards/one.json") == {"owner": "viewer"}
    assert other_space.read_json("data/cards/one.json") == {"owner": "shared"}


def _one_entry_bytes(scope: LocalSpaceFiles, clock: Clock, path: str) -> int:
    probe = _cache(clock)
    probe.files(CountingFiles(scope), SPACE, SHARED).read_json(path)
    return probe.cached_bytes()


def test_the_least_recently_used_file_is_evicted_first(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name, "pad": "x" * 100})
    unit = _one_entry_bytes(scope, clock, "data/cards/a.json")
    counting = CountingFiles(scope)
    # Two entries fit in the budget; a third does not.
    cache = _cache(clock, max_bytes=2 * unit + 1, per_space_bytes=10 * unit)
    files = cache.files(counting, SPACE, SHARED)

    files.read_json("data/cards/a.json")
    files.read_json("data/cards/b.json")
    assert files.read_json("data/cards/a.json") == {"name": "a", "pad": "x" * 100}  # a is newest
    assert files.read_json("data/cards/c.json") == {"name": "c", "pad": "x" * 100}  # evicts b
    assert cache.cached_bytes() <= 2 * unit + 1

    reads = counting.reads
    assert files.read_json("data/cards/a.json")["name"] == "a"
    assert counting.reads == reads
    assert files.read_json("data/cards/b.json")["name"] == "b"
    assert counting.reads == reads + 1


def test_one_space_over_its_share_evicts_only_its_own_files(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name, "pad": "x" * 200})
    unit = _one_entry_bytes(scope, clock, "data/cards/a.json")
    cache = _cache(clock, max_bytes=10 * unit, per_space_bytes=2 * unit + 1)
    big = cache.files(CountingFiles(scope), SPACE, SHARED)
    small_space = "b" * 32
    small = cache.files(CountingFiles(scope), small_space, SHARED)
    small.read_json("data/cards/a.json")

    for name in ("a", "b", "c"):
        assert big.read_json(f"data/cards/{name}.json")["name"] == name

    counting = CountingFiles(scope)
    other = cache.files(counting, small_space, SHARED)
    assert other.read_json("data/cards/a.json")["name"] == "a"
    assert counting.reads == 0


def test_a_file_larger_than_the_budget_is_not_cached(scope: LocalSpaceFiles, clock: Clock) -> None:
    _write(scope, "data/cards/big.json", {"pad": "x" * 2000})
    counting = CountingFiles(scope)
    files = _cache(clock, max_bytes=100, per_space_bytes=100).files(counting, SPACE, SHARED)

    files.read_json("data/cards/big.json")
    files.read_json("data/cards/big.json")
    assert counting.reads == 2


def test_dropping_a_space_forgets_all_of_its_files(scope: LocalSpaceFiles, clock: Clock) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    cache = _cache(clock)
    counting = CountingFiles(scope)
    files = cache.files(counting, SPACE, SHARED)
    files.read_json("data/cards/one.json")

    cache.drop_space(SPACE)
    files.read_json("data/cards/one.json")
    assert counting.reads == 2
    assert cache.cached_bytes() > 0


def test_a_store_fingerprint_detects_an_overwrite_in_place(scope: LocalSpaceFiles) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    before = scope.fingerprint("data/cards")
    (scope._root / "data/cards/one.json").write_text(json.dumps({"title": "Edited!"}))

    assert scope.fingerprint("data/cards") != before


def test_group_commit_runs_each_operation_and_returns_its_own_result() -> None:
    commit = GroupCommit(linger_seconds=0.05)
    results: dict[int, int] = {}

    def submit(number: int) -> None:
        results[number] = commit.run(lambda: number * 10)

    threads = [threading.Thread(target=submit, args=(number,)) for number in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert results == {number: number * 10 for number in range(8)}


def test_group_commit_fails_only_the_caller_whose_operation_failed() -> None:
    commit = GroupCommit(linger_seconds=0.2)
    started = threading.Event()
    release = threading.Event()

    def holds_the_flush() -> None:
        started.set()
        release.wait(10)

    holder = threading.Thread(target=commit.run, args=(holds_the_flush,))
    holder.start()
    assert started.wait(10)

    outcomes: dict[str, str] = {}

    def taken() -> None:
        raise Conflict("taken")

    def submit(name: str, operation: Callable[[], str]) -> None:
        try:
            outcomes[name] = commit.run(operation)
        except Conflict:
            outcomes[name] = "conflict"

    writers = [
        threading.Thread(target=submit, args=("one", lambda: "one")),
        threading.Thread(target=submit, args=("bad", taken)),
        threading.Thread(target=submit, args=("two", lambda: "two")),
    ]
    for writer in writers:
        writer.start()
    release.set()
    for thread in [holder, *writers]:
        thread.join(timeout=10)

    assert outcomes == {"one": "one", "two": "two", "bad": "conflict"}


def test_writes_that_arrive_during_a_flush_share_the_next_one_and_run_together() -> None:
    commit = GroupCommit(linger_seconds=0.2)
    started = threading.Event()
    release = threading.Event()

    def holds_the_flush() -> str:
        started.set()
        release.wait(10)
        return "held"

    holder = threading.Thread(target=commit.run, args=(holds_the_flush,))
    holder.start()
    assert started.wait(10)

    # Both operations pass the barrier only if the batch runs them at the same time.
    arrived = threading.Barrier(2, timeout=10)
    results: list[str] = []

    def write(name: str) -> None:
        def operation() -> str:
            arrived.wait()
            return name

        results.append(commit.run(operation))

    writers = [threading.Thread(target=write, args=(name,)) for name in ("a", "b")]
    for writer in writers:
        writer.start()
    release.set()
    for thread in [holder, *writers]:
        thread.join(timeout=10)

    assert sorted(results) == ["a", "b"]


class Interleaved(CountingFiles):
    """Lets a test order a reader's listing against a writer's cache update.

    The reader thread pauses after the store has answered its listing. The thread named "writer"
    pauses inside its own fingerprint call, which runs after its create and its invalidation.
    """

    def __init__(self, inner: SpaceFiles) -> None:
        super().__init__(inner)
        self.pause_reader = False
        self.reader_paused = threading.Event()
        self.reader_resume = threading.Event()
        self.pause_writer = False
        self.writer_paused = threading.Event()
        self.writer_resume = threading.Event()

    def list_paths(self, path: str) -> list[str]:
        names = super().list_paths(path)
        if self.pause_reader:
            self.pause_reader = False
            self.reader_paused.set()
            self.reader_resume.wait(10)
        return names

    def fingerprint(self, path: str) -> object | None:
        if self.pause_writer and threading.current_thread().name == "writer":
            self.pause_writer = False
            self.writer_paused.set()
            self.writer_resume.wait(10)
        return super().fingerprint(path)


def test_a_slow_listing_cannot_restore_state_a_write_has_superseded(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    interleaved = Interleaved(scope)
    files = _cache(clock).files(interleaved, SPACE, SHARED)
    interleaved.pause_reader = True
    interleaved.pause_writer = True
    answers: list[list[str]] = []
    reader = threading.Thread(target=lambda: answers.append(files.list_paths("data/cards")))
    reader.start()
    assert interleaved.reader_paused.wait(10)
    # The reader holds ["one.json"]. The writer creates and invalidates, then pauses.
    writer = threading.Thread(
        name="writer",
        target=files.create_json,
        args=("data/cards/two.json", {"title": "Next"}),
    )
    writer.start()
    assert interleaved.writer_paused.wait(10)

    # The reader's fill lands between the writer's invalidation and the writer's own cache update.
    interleaved.reader_resume.set()
    reader.join(10)
    interleaved.writer_resume.set()
    writer.join(10)

    assert files.list_paths("data/cards") == ["one.json", "two.json"]


def test_a_listing_too_large_to_fingerprint_is_read_from_the_store_every_time(
    scope: LocalSpaceFiles, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.stores.space_store.local as local_module

    monkeypatch.setattr(local_module, "_FINGERPRINT_MAX_CHILDREN", 2)
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name})
    counting = CountingFiles(scope)
    files = _cache(clock).files(counting, SPACE, SHARED)

    assert files.read_json("data/cards/a.json") == {"name": "a"}
    assert files.read_json("data/cards/a.json") == {"name": "a"}
    assert counting.reads == 2


def test_a_read_inside_the_store_lock_sees_the_store_not_the_cache(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache(clock).files(CountingFiles(scope), SPACE, SHARED)
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}  # cached and trusted

    (scope._root / "data/cards/one.json").write_text(json.dumps({"title": "Reclaimed!"}))
    with files.exclusive("cards"):
        assert files.read_json("data/cards/one.json") == {"title": "Reclaimed!"}


def test_a_fill_in_flight_during_an_uncached_write_is_rejected(
    scope: LocalSpaceFiles, clock: Clock
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    interleaved = Interleaved(scope)
    cache = _cache(clock)
    files = cache.files(interleaved, SPACE, SHARED)
    interleaved.pause_reader = True
    answers: list[list[str]] = []
    reader = threading.Thread(target=lambda: answers.append(files.list_paths("data/cards")))
    reader.start()
    assert interleaved.reader_paused.wait(10)

    # An uncached write lands while the cached read is in flight; the owner drops what it may fill.
    assert cache.holds_or_filling(SPACE)
    scope.create_json("data/cards/two.json", {"title": "Next"})
    cache.drop_space(SPACE)
    interleaved.reader_resume.set()
    reader.join(10)

    assert files.list_paths("data/cards") == ["one.json", "two.json"]


def test_epochs_are_not_kept_for_spaces_that_hold_nothing(clock: Clock) -> None:
    cache = _cache(clock)
    for number in range(1000):
        cache.drop_space(f"{number:032x}")

    assert cache.holds_or_filling(f"{0:032x}") is False
    assert cache._epochs == {}
