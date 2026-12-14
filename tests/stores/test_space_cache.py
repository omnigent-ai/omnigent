"""The owner's file cache and group commit: hits, bounds, isolation, writes and in-flight fills."""

from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from omnigent.stores.space_store import (
    BatchResult,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    SpaceFiles,
)
from omnigent.stores.space_store.cache import _MISS, SpaceCache
from omnigent.stores.space_store.group_commit import GroupCommit
from omnigent.stores.space_store.local import LocalSpaceFiles

SPACE = "a" * 32
SHARED = "shared"


class DelegatingFiles(SpaceFiles):
    """Delegates to *inner*: the store the cache wraps, seen only through its public calls."""

    supports_delete = True

    def __init__(self, inner: SpaceFiles) -> None:
        self.inner = inner

    def read_json(self, path: str) -> dict:
        return self.inner.read_json(path)

    def create_json(self, path: str, value: dict) -> None:
        self.inner.create_json(path, value)

    def list_paths(self, path: str) -> list[str]:
        return self.inner.list_paths(path)

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        return self.inner.list_page(path, after=after, limit=limit)

    def mkdirs(self, path: str) -> None:
        self.inner.mkdirs(path)

    def delete_tree(self, path: str) -> None:
        self.inner.delete_tree(path)

    @contextlib.contextmanager
    def exclusive(self, name: str) -> Iterator[bool]:
        with self.inner.exclusive(name) as held:
            yield held


@pytest.fixture
def scope(tmp_path: Path) -> LocalSpaceFiles:
    root = tmp_path / "scope"
    temporary = tmp_path / "tmp"
    root.mkdir()
    temporary.mkdir()
    return LocalSpaceFiles(root, temporary)


def _cache(**overrides: object) -> SpaceCache:
    options: dict = {"commit": GroupCommit(linger_seconds=0)}
    options.update(overrides)
    return SpaceCache(**options)


def _write(scope: LocalSpaceFiles, path: str, value: dict) -> None:
    scope.mkdirs(path.rsplit("/", 1)[0])
    scope.create_json(path, value)


def _overwrite(scope: LocalSpaceFiles, path: str, value: dict) -> None:
    """Changes the stored file behind the cache, as a write from outside the owner does."""
    scope._resolve(path).write_text(json.dumps(value))


def test_a_read_is_served_from_memory_after_the_first(scope: LocalSpaceFiles) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)

    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
    # The store changes behind the cache; the second read still returns what the first read saw.
    _overwrite(scope, "data/cards/one.json", {"title": "Changed outside"})
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}


def test_a_cached_value_cannot_be_changed_by_its_caller(scope: LocalSpaceFiles) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship", "tags": {"color": "red"}})
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    files.read_json("data/cards/one.json")["title"] = "changed by caller"
    # A shallow copy would still share this nested dictionary with the cache.
    files.read_json("data/cards/one.json")["tags"]["color"] = "changed by caller"

    assert files.read_json("data/cards/one.json") == {"title": "Ship", "tags": {"color": "red"}}


def test_a_missing_file_is_answered_from_the_cache_until_the_owner_creates_it(
    scope: LocalSpaceFiles,
) -> None:
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    scope.mkdirs("data/cards")
    with pytest.raises(NotFound):
        files.read_json("data/cards/late.json")
    # The owner's own create replaces the cached absence.
    files.create_json("data/cards/late.json", {"title": "Late"})

    assert files.read_json("data/cards/late.json") == {"title": "Late"}


def test_listings_are_cached_and_the_owners_writes_update_them(scope: LocalSpaceFiles) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)

    assert files.list_paths("data/cards") == ["one.json"]
    # A file added behind the cache is not listed while the cached listing is held.
    _write(scope, "data/cards/outside.json", {"title": "Outside"})
    assert files.list_paths("data/cards") == ["one.json"]

    # The owner's own create refreshes the listing, which then reads the store again.
    files.create_json("data/cards/two.json", {"title": "Next"})
    assert files.list_paths("data/cards") == ["one.json", "outside.json", "two.json"]
    assert files.read_json("data/cards/two.json") == {"title": "Next"}


def test_list_page_pages_through_a_cached_listing_and_leaves_an_uncached_one_to_the_store(
    scope: LocalSpaceFiles,
) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name})
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)

    uncached, more = files.list_page("data/cards", after=None, limit=2)
    files.list_paths("data/cards")
    first, more_first = files.list_page("data/cards", after=None, limit=2)
    second, more_second = files.list_page("data/cards", after=first[-1], limit=2)

    assert (uncached, more) == (["a.json", "b.json"], True)
    assert (first, more_first) == (["a.json", "b.json"], True)
    assert (second, more_second) == (["c.json"], False)


def test_a_conflicting_create_leaves_the_stored_value_visible(scope: LocalSpaceFiles) -> None:
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}  # warm before the conflict

    with pytest.raises(Conflict):
        files.create_json("data/cards/one.json", {"title": "Other"})
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
    assert scope.read_json("data/cards/one.json") == {"title": "Ship"}


def test_a_create_is_not_cached_so_the_next_read_refills_from_the_store(
    scope: LocalSpaceFiles,
) -> None:
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Ship"})
    # If the create had been cached, the next read would return the created value.
    _overwrite(scope, "data/cards/one.json", {"title": "Stored later"})

    assert files.read_json("data/cards/one.json") == {"title": "Stored later"}


def test_deleting_a_tree_drops_what_was_cached_under_it(
    scope: LocalSpaceFiles, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}  # warm file
    assert files.list_paths("data") == ["cards"]  # warm parent listing

    # The move out of the space commits, then the trash scan that follows fails.
    trash = str(tmp_path / ".trash")
    real_scandir = os.scandir

    def failing_scandir(path="."):  # type: ignore[no-untyped-def]
        if str(path).startswith(trash):
            raise PermissionError("synthetic failure scanning the trash")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", failing_scandir)
    with pytest.raises(PermissionError):
        files.delete_tree("data/cards")
    monkeypatch.setattr(os, "scandir", real_scandir)

    # Cached answers match what storage now holds.
    with pytest.raises(NotFound):
        files.read_json("data/cards/one.json")
    with pytest.raises(NotFound):
        scope.read_json("data/cards/one.json")
    assert files.list_paths("data") == scope.list_paths("data") == []


def test_a_directory_created_by_mkdirs_refreshes_its_parent_listing(
    scope: LocalSpaceFiles,
) -> None:
    scope.mkdirs("data")
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    assert files.list_paths("data") == []

    files.mkdirs("data/cards")
    assert files.list_paths("data") == ["cards"]


def test_scopes_and_spaces_never_share_cached_files(
    scope: LocalSpaceFiles, tmp_path: Path
) -> None:
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = LocalSpaceFiles(other_root, tmp_path / "tmp")
    second_space_root = tmp_path / "second-space"
    second_space_root.mkdir()
    second_space = LocalSpaceFiles(second_space_root, tmp_path / "tmp")
    _write(scope, "data/cards/one.json", {"owner": "shared"})
    _write(other, "data/cards/one.json", {"owner": "viewer"})
    _write(second_space, "data/cards/one.json", {"owner": "second space"})
    cache = _cache()

    shared = cache.files(DelegatingFiles(scope), SPACE, SHARED)
    viewer = cache.files(DelegatingFiles(other), SPACE, "viewer:key-of-bob")
    other_space = cache.files(DelegatingFiles(second_space), "b" * 32, SHARED)

    assert shared.read_json("data/cards/one.json") == {"owner": "shared"}
    assert viewer.read_json("data/cards/one.json") == {"owner": "viewer"}
    assert other_space.read_json("data/cards/one.json") == {"owner": "second space"}
    # Each cached answer still matches its own store after the others are warm.
    assert shared.read_json("data/cards/one.json") == {"owner": "shared"}


def _one_entry_bytes(scope: LocalSpaceFiles, path: str) -> int:
    probe = _cache()
    probe.files(DelegatingFiles(scope), SPACE, SHARED).read_json(path)
    return probe.cached_bytes()


def test_the_least_recently_used_file_is_evicted_first(scope: LocalSpaceFiles) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name, "pad": "x" * 100})
    unit = _one_entry_bytes(scope, "data/cards/a.json")
    counting = DelegatingFiles(scope)
    # Two entries fit in the budget; a third does not.
    cache = _cache(max_bytes=2 * unit + 1, per_space_bytes=10 * unit)
    files = cache.files(counting, SPACE, SHARED)

    files.read_json("data/cards/a.json")
    files.read_json("data/cards/b.json")
    assert files.read_json("data/cards/a.json")["name"] == "a"  # a is now the newest
    assert files.read_json("data/cards/c.json")["name"] == "c"  # evicts b
    assert cache.cached_bytes() <= 2 * unit + 1

    # Same-length values, so each entry weighs the same as the one it replaces.
    for name in ("a", "b", "c"):
        _overwrite(scope, f"data/cards/{name}.json", {"name": name.upper(), "pad": "x" * 100})
    # a and c are still held, so they keep their old values; b was evicted and refills.
    assert files.read_json("data/cards/a.json")["name"] == "a"
    assert files.read_json("data/cards/c.json")["name"] == "c"
    assert files.read_json("data/cards/b.json")["name"] == "B"


def test_one_space_over_its_share_evicts_only_its_own_files(scope: LocalSpaceFiles) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name, "pad": "x" * 200})
    unit = _one_entry_bytes(scope, "data/cards/a.json")
    cache = _cache(max_bytes=10 * unit, per_space_bytes=2 * unit + 1)
    big = cache.files(DelegatingFiles(scope), SPACE, SHARED)
    small_space = "b" * 32
    small = cache.files(DelegatingFiles(scope), small_space, SHARED)
    small.read_json("data/cards/a.json")

    for name in ("a", "b", "c"):
        assert big.read_json(f"data/cards/{name}.json")["name"] == name

    for name in ("a", "b", "c"):
        _overwrite(scope, f"data/cards/{name}.json", {"name": name.upper(), "pad": "x" * 200})
    # The oversized space kept only its share: its oldest file was evicted and refills from the
    # store, while its newest file is still held with the value it had.
    oversized_again = cache.files(DelegatingFiles(scope), SPACE, SHARED)
    assert oversized_again.read_json("data/cards/a.json")["name"] == "A"
    assert oversized_again.read_json("data/cards/c.json")["name"] == "c"

    # The small space's own entry was not evicted by the oversized space.
    other = cache.files(DelegatingFiles(scope), small_space, SHARED)
    assert other.read_json("data/cards/a.json")["name"] == "a"


def test_a_file_larger_than_the_budget_is_not_cached(scope: LocalSpaceFiles) -> None:
    _write(scope, "data/cards/big.json", {"pad": "x" * 2000})
    cache = _cache(max_bytes=100, per_space_bytes=100)
    files = cache.files(DelegatingFiles(scope), SPACE, SHARED)

    assert files.read_json("data/cards/big.json") == {"pad": "x" * 2000}
    assert cache.cached_bytes() == 0  # the value was too large to retain
    assert files.read_json("data/cards/big.json") == {"pad": "x" * 2000}


def test_dropping_a_space_forgets_all_of_its_files(scope: LocalSpaceFiles) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    cache = _cache()
    counting = DelegatingFiles(scope)
    files = cache.files(counting, SPACE, SHARED)
    files.read_json("data/cards/one.json")

    _replace_behind_the_owners_back(scope, "data/cards/one.json", {"title": "Changed"})
    cache.drop_space(SPACE)
    assert files.read_json("data/cards/one.json") == {"title": "Changed"}


@pytest.mark.parametrize("reader", ["same-wrapper", "other-wrapper"])
def test_a_read_inside_the_store_lock_sees_the_store_not_the_cache(
    scope: LocalSpaceFiles, reader: str
) -> None:
    # Inside the store lock a read goes to the store, whichever wrapper of the space makes it:
    # each service call wraps the space's files afresh, and a write it holds is not yet cached.
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    cache = _cache()
    holder = cache.files(DelegatingFiles(scope), SPACE, SHARED)
    assert holder.read_json("data/cards/one.json") == {"title": "Ship"}

    (scope._root / "data/cards/one.json").write_text(json.dumps({"title": "Reclaimed!"}))
    reading = (
        holder if reader == "same-wrapper" else cache.files(DelegatingFiles(scope), SPACE, SHARED)
    )
    with holder.exclusive("cards"):
        assert reading.read_json("data/cards/one.json") == {"title": "Reclaimed!"}


class _Snapshot:
    """What a patched ``os.scandir`` hands back: the entries the real call already read."""

    def __init__(self, entries: list) -> None:  # type: ignore[type-arg]
        self.entries = entries

    def __enter__(self) -> Iterator:  # type: ignore[type-arg]
        return iter(self.entries)

    def __exit__(self, *exc: object) -> bool:
        return False


class _Hold:
    """Pauses one filesystem call, after the real call has returned, until *release* is set."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.release = threading.Event()
        self.path: str | None = None
        self.armed = True

    def pause(self, path: str) -> None:
        self.armed = False
        self.path = path
        self.reached.set()
        self.release.wait(10)


def _hold_link(monkeypatch: pytest.MonkeyPatch, wanted: Callable[[str], bool]) -> _Hold:
    """Hold the first os.link (a create's commit) whose target matches, after it committed."""
    hold = _Hold()
    real_link = os.link

    def link(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        result = real_link(source, target, *args, **kwargs)
        if hold.armed and wanted(os.fspath(target)):
            hold.pause(os.fspath(target))
        return result

    monkeypatch.setattr(os, "link", link)
    return hold


def _hold_scandir(monkeypatch: pytest.MonkeyPatch, wanted: Callable[[str], bool]) -> _Hold:
    """Hold the first directory scan that matches, after the real scan has read the entries."""
    hold = _Hold()
    real_scandir = os.scandir

    def scandir(path="."):  # type: ignore[no-untyped-def]
        if hold.armed and wanted(str(path)):
            with real_scandir(path) as entries:
                snapshot = list(entries)
            hold.pause(str(path))
            return _Snapshot(snapshot)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return hold


def _hold_missing_open(monkeypatch: pytest.MonkeyPatch, wanted: Callable[[str], bool]) -> _Hold:
    """Hold a read of a file that is missing, after the store has reported it missing."""
    hold = _Hold()
    real_open = io.open

    def opened(file, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
        if hold.armed and "b" in mode and wanted(os.fspath(file)):
            try:
                return real_open(file, mode, *args, **kwargs)
            except FileNotFoundError:
                hold.pause(os.fspath(file))
                raise
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(io, "open", opened)
    return hold


def test_a_slow_listing_cannot_restore_state_a_write_has_superseded(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    hold = _hold_scandir(monkeypatch, lambda path: path.endswith("/data/cards"))
    files = _cache().files(scope, SPACE, SHARED)
    answers: list[list[str]] = []
    reader = threading.Thread(target=lambda: answers.append(files.list_paths("data/cards")))
    reader.start()
    assert hold.reached.wait(10)

    # The reader holds ["one.json"]; the owner's write invalidates before the reader fills.
    files.create_json("data/cards/two.json", {"title": "Next"})
    hold.release.set()
    reader.join(10)

    assert files.list_paths("data/cards") == ["one.json", "two.json"]


def test_epochs_are_not_kept_for_spaces_that_hold_nothing() -> None:
    cache = _cache()
    for number in range(1000):
        space = f"{number:032x}"
        cache.drop_space(space)
        cache.invalidate(space, "shared", "data/cards", "one.json")
        cache.drop_subtree(space, "shared", "data/cards")

    assert cache.holds_or_filling(f"{0:032x}") is False
    assert cache._epochs == {}  # the bound is the property under test
    assert cache._drops == {}


def _batch_size(commit: GroupCommit) -> int:
    """How many callers are admitted to the batch that is open now, leader included."""
    with commit._lock:  # the batch's admission lock: the only place a follower becomes visible
        return len(commit._open or [])


def test_group_commit_fails_only_the_caller_whose_operation_failed() -> None:
    commit = GroupCommit(linger_seconds=2.0)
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
    # All three are admitted to the batch that waits behind the held flush before it is released.
    deadline = time.monotonic() + 10
    while _batch_size(commit) < 3 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert _batch_size(commit) == 3
    release.set()
    for thread in [holder, *writers]:
        thread.join(timeout=10)

    assert outcomes == {"one": "one", "two": "two", "bad": "conflict"}


def test_writes_that_arrive_during_a_flush_share_the_next_one_and_run_together() -> None:
    commit = GroupCommit(linger_seconds=2.0)
    started = threading.Event()
    release = threading.Event()

    def holds_the_flush() -> str:
        started.set()
        release.wait(10)
        return "held"

    holder = threading.Thread(target=commit.run, args=(holds_the_flush,))
    holder.start()
    assert started.wait(10)

    # Both followers must run at the same time: the barrier times out (and their writes fail)
    # unless they share one batch.
    arrived = threading.Barrier(2, timeout=10)
    results: list[str] = []
    errors: list[BaseException] = []

    def write(name: str) -> None:
        def operation() -> str:
            arrived.wait()
            return name

        try:
            results.append(commit.run(operation))
        except BaseException as error:  # the outcome under test is the error, not a hang
            errors.append(error)

    writers = [threading.Thread(target=write, args=(name,)) for name in ("a", "b")]
    for writer in writers:
        writer.start()
    # Both are admitted to the batch behind the held flush before it is released.
    deadline = time.monotonic() + 10
    while _batch_size(commit) < 2 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert _batch_size(commit) == 2
    release.set()
    for thread in [holder, *writers]:
        thread.join(timeout=10)

    assert errors == []
    assert sorted(results) == ["a", "b"]


@pytest.mark.parametrize("budget", ["per-space", "global"])
def test_an_insert_that_evicts_a_spaces_only_entry_stays_reachable(
    scope: LocalSpaceFiles, budget: str
) -> None:
    for name in ("a", "b"):
        _write(scope, f"data/cards/{name}.json", {"name": name, "pad": "x" * 100})
    unit = _one_entry_bytes(scope, "data/cards/a.json")
    # One entry fits, in the space's share or in the whole cache; the other budget holds both.
    if budget == "per-space":
        cache = _cache(max_bytes=10 * unit, per_space_bytes=unit + 1)
    else:
        cache = _cache(max_bytes=unit + 1, per_space_bytes=10 * unit)
    files = cache.files(DelegatingFiles(scope), SPACE, SHARED)
    files.read_json("data/cards/a.json")
    files.read_json("data/cards/b.json")  # evicts a, the space's only entry
    # The store changes behind the cache: the retained entry answers with its old value, and
    # the evicted one is read again.
    _overwrite(scope, "data/cards/a.json", {"name": "A", "pad": "x" * 100})
    _overwrite(scope, "data/cards/b.json", {"name": "B", "pad": "x" * 100})

    again = cache.files(DelegatingFiles(scope), SPACE, SHARED)
    assert again.read_json("data/cards/b.json")["name"] == "b"
    assert again.read_json("data/cards/a.json")["name"] == "A"
    cache.drop_space(SPACE)
    assert cache.cached_bytes() == 0


class NativeBatchFiles(DelegatingFiles):
    """A store that answers several reads in one call, as a remote store does. Each answer comes
    from the real local files; the calls it receives are recorded at this store boundary."""

    batches_reads = True

    def __init__(self, inner: SpaceFiles) -> None:
        super().__init__(inner)
        self.batches: list[tuple[str, list[str]]] = []

    def read_json_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        self.batches.append(("read", list(paths)))
        return SpaceFiles.read_json_batch(self, paths)

    def list_paths_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        self.batches.append(("list", list(paths)))
        return SpaceFiles.list_paths_batch(self, paths)


@pytest.mark.parametrize("native", [False, True], ids=["one-at-a-time", "native-batch"])
def test_a_batched_read_answers_hits_from_memory_and_sends_only_misses_to_the_store(
    scope: LocalSpaceFiles, native: bool
) -> None:
    _write(scope, "data/cards/a.json", {"name": "a"})
    _write(scope, "data/cards/b.json", {"name": "b"})
    _write(scope, "data/cards/broken.json", {"name": "broken"})
    scope.mkdirs("data/notes")
    inner = NativeBatchFiles(scope) if native else DelegatingFiles(scope)
    files = _cache().files(inner, SPACE, SHARED)
    assert files.batches_reads is native
    files.read_json("data/cards/a.json")
    # The store changes behind the cache: a hit answers with the old value, a miss with the new.
    _overwrite(scope, "data/cards/a.json", {"name": "A"})
    _overwrite(scope, "data/cards/b.json", {"name": "B"})
    scope._resolve("data/cards/broken.json").write_text("{not json")

    paths = ["data/cards/a.json", "data/cards/b.json", "data/cards/gone.json"]
    results = files.read_json_batch([*paths, "data/cards/broken.json"])

    assert [r.value for r in results[:2]] == [{"name": "a"}, {"name": "B"}]
    assert isinstance(results[2].error, NotFound)
    assert isinstance(results[3].error, CorruptData)  # one path's failure leaves the rest
    if native:  # only the misses reached the store, in one call
        assert inner.batches == [("read", [*paths[1:], "data/cards/broken.json"])]
    # The batch cached what it read, but not the failure: b answers from memory, and the
    # repaired file is read again.
    _overwrite(scope, "data/cards/b.json", {"name": "b"})
    _overwrite(scope, "data/cards/broken.json", {"name": "fixed"})
    again = files.read_json_batch(["data/cards/b.json", "data/cards/broken.json"])
    assert [r.value for r in again] == [{"name": "B"}, {"name": "fixed"}]

    # Listings are batched the same way, and a listing answered by the batch is cached.
    listed = files.list_paths_batch(["data/cards", "data/notes"])
    assert [r.value for r in listed] == [["a.json", "b.json", "broken.json"], []]
    _write(scope, "data/notes/late.json", {"name": "late"})
    assert files.list_paths_batch(["data/notes"])[0].value == []

    # Inside a store lock a batch reads the store, so a lock holder sees the latest writes.
    with files.exclusive("records"):
        held = files.read_json_batch(["data/cards/b.json"])
        held_listing = files.list_paths_batch(["data/notes"])
    assert held[0].value == {"name": "b"}
    assert held_listing[0].value == ["late.json"]


def test_deleting_one_file_drops_its_cached_contents(scope: LocalSpaceFiles) -> None:
    _write(scope, "data/claims/one.json", {"claim": 1})
    _write(scope, "data/claims/two.json", {"claim": 2})
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    files.read_json("data/claims/one.json")
    files.read_json("data/claims/two.json")

    files.delete_tree("data/claims/one.json")

    with pytest.raises(NotFound):
        files.read_json("data/claims/one.json")
    assert files.read_json("data/claims/two.json") == {"claim": 2}


def test_a_committed_create_replaces_a_cached_absence_even_when_its_fill_is_rejected(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope.mkdirs("data/cards")
    hold = _hold_missing_open(monkeypatch, lambda path: path.endswith("/data/cards/late.json"))
    files = _cache().files(scope, SPACE, SHARED)
    outcome: list[BaseException | dict] = []

    def reader() -> None:
        try:
            files.read_json("data/cards/late.json")
        except NotFound as error:
            outcome.append(error)

    thread = threading.Thread(target=reader)
    thread.start()
    assert hold.reached.wait(10)
    # The create commits and invalidates while the reader still holds its pre-write epoch.
    files.create_json("data/cards/late.json", {"title": "Late"})
    hold.release.set()
    thread.join(10)

    # The reader's absence fill was refused by the epoch, so the created file is what is read.
    assert isinstance(outcome[0], NotFound)
    assert files.read_json("data/cards/late.json") == {"title": "Late"}


def test_a_subtree_drop_costs_one_recorded_generation_however_many_entries_are_cached() -> None:
    cache = SpaceCache()
    for index in range(5000):
        cache.put(
            (SPACE, "shared", f"cards/{index}", "f", "record.json"),
            {"n": index},
            cache.begin_fill(SPACE),
        )
    retained = cache.cached_bytes()

    cache.drop_subtree(SPACE, "shared", "cards/7")

    # The drop removed nothing from memory yet: it recorded one generation.
    assert cache.cached_bytes() == retained
    # A covered entry is a miss, and the lookup is what frees it.
    assert cache.get((SPACE, "shared", "cards/7", "f", "record.json")) is _MISS
    assert cache.cached_bytes() < retained
    # Entries outside the path are still served.
    assert cache.get((SPACE, "shared", "cards/8", "f", "record.json")) == {"n": 8}


def test_a_submission_failure_settles_every_caller_and_runs_the_submitted_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.stores.space_store import group_commit
    from omnigent.stores.space_store.group_commit import _Slot

    class FailingSecondSubmit(concurrent.futures.ThreadPoolExecutor):
        """A real thread pool whose second submission fails, as when no thread can start."""

        def __init__(self, *args: Any, **keywords: Any) -> None:
            super().__init__(*args, **keywords)
            self.submitted = 0

        def submit(self, function, *args, **keywords):  # type: ignore[no-untyped-def]
            if self.submitted == 1:
                raise RuntimeError("no thread could be started")
            self.submitted += 1
            return super().submit(function, *args, **keywords)

    monkeypatch.setattr(group_commit, "ThreadPoolExecutor", FailingSecondSubmit)
    commit = GroupCommit(workers=2)
    slots = [_Slot(lambda: 1), _Slot(lambda: 2), _Slot(lambda: 3)]

    commit._execute(slots)

    assert all(slot.done.is_set() for slot in slots)
    assert slots[0].result == 1
    assert isinstance(slots[1].error, RuntimeError) and isinstance(slots[2].error, RuntimeError)


def test_a_batched_write_runs_under_its_callers_deadline() -> None:
    from omnigent.stores.space_store.deadline import (
        WriteDeadlineExceeded,
        check_write_fence,
        write_fence,
    )
    from omnigent.stores.space_store.group_commit import _Slot

    commit = GroupCommit(workers=2)
    # Both callers are queued in a batch from a thread with no fence: the pool runs them, and the
    # fence each was created under must still apply to its own write.
    with write_fence(-1.0):
        expired = _Slot(check_write_fence)
    open_slot = _Slot(lambda: "written")

    commit._execute([expired, open_slot])

    assert isinstance(expired.error, WriteDeadlineExceeded)
    assert open_slot.result == "written"


class FakeClock:
    """Monotonic seconds that only move when a test advances them."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _replace_behind_the_owners_back(scope: LocalSpaceFiles, path: str, value: dict) -> None:
    """A write that bypasses the owner's cache: the store itself changes the file."""
    scope.delete_tree(path)
    scope.create_json(path, value)


def test_a_delete_during_a_paused_create_leaves_neither_cached_nor_stored_data(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope.mkdirs("data/cards")
    hold = _hold_link(monkeypatch, lambda path: path.endswith("/data/cards/one.json"))
    files = _cache().files(scope, SPACE, SHARED)
    creator = threading.Thread(
        target=files.create_json, args=("data/cards/one.json", {"title": "Ship"})
    )
    creator.start()
    assert hold.reached.wait(10)

    files.delete_tree("data/cards/one.json")
    hold.release.set()
    creator.join(10)

    assert not creator.is_alive()
    with pytest.raises(NotFound):
        files.read_json("data/cards/one.json")
    with pytest.raises(NotFound):
        scope.read_json("data/cards/one.json")


def test_a_claim_deleted_during_its_paused_create_is_not_read_back_from_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    hold = _hold_link(monkeypatch, lambda path: "/.capacity/" in path)
    files = _cache().files(store.space_files(space.id), space.id, SHARED)
    documents = ImmutableDocumentStore(files, "state", limits=StoreLimits())
    outcome: list[object] = []

    def create() -> None:
        try:
            outcome.append(
                documents.create("settings", "current", {"a": 1}, "o1", "alice@example.com")
            )
        except Exception as error:  # the test asserts on it below
            outcome.append(error)

    creator = threading.Thread(target=create)
    creator.start()
    assert hold.reached.wait(10)
    assert hold.path is not None
    # The store's own path for the claim: relative to the space, under the document root.
    claim = "state/.capacity/" + hold.path.split("/.capacity/", 1)[1]

    # The reclaim of an abandoned claim: the claim is deleted while its creator is paused.
    files.delete_tree(claim)
    hold.release.set()
    creator.join(10)

    assert not creator.is_alive()
    # The creator finds its reservation reclaimed and asks for a retry instead of writing.
    assert len(outcome) == 1 and isinstance(outcome[0], Conflict), outcome
    with pytest.raises(NotFound):
        files.read_json(claim)
    with pytest.raises(NotFound):
        store.space_files(space.id).read_json(claim)


def test_an_entry_is_weighed_with_its_key_as_well_as_its_value() -> None:
    cache = _cache()
    epoch = cache.begin_fill(SPACE)
    cache.put((SPACE, SHARED, "a", "f", "one.json"), {"title": "x"}, epoch)
    before = cache.cached_bytes()

    long_directory = "d" * 4000
    cache.put((SPACE, SHARED, long_directory, "f", "one.json"), {"title": "x"}, epoch)

    # The key's strings count at the same factor as retained value bytes.
    assert cache.cached_bytes() - before >= len(long_directory) * 3


def _hold_the_next_read_after_its_bytes(
    monkeypatch: pytest.MonkeyPatch, file_name: str
) -> tuple[threading.Event, threading.Event]:
    """Hold the next binary read of *file_name* once the file's bytes have been read, at the
    filesystem boundary. Returns (taken, resume): *taken* is set while the read is held."""
    real_open = io.open
    taken = threading.Event()
    resume = threading.Event()
    armed = {"on": True}

    class HeldRead:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def __enter__(self) -> HeldRead:
            self._handle.__enter__()
            return self

        def __exit__(self, *exc_info: object) -> object:
            return self._handle.__exit__(*exc_info)

        def read(self, *args: Any) -> bytes:
            data = self._handle.read(*args)
            if armed["on"]:
                armed["on"] = False
                taken.set()
                resume.wait(10)
            return data

    def opened(file: Any, mode: str = "r", *args: Any, **keywords: Any) -> Any:
        handle = real_open(file, mode, *args, **keywords)
        if armed["on"] and "b" in mode and os.fspath(file).endswith(file_name):
            return HeldRead(handle)
        return handle

    monkeypatch.setattr(io, "open", opened)
    return taken, resume


def _outcome(read) -> object:  # type: ignore[no-untyped-def]
    """What a read answers: its value, or ``"absent"`` when the file is missing."""
    try:
        return read()
    except NotFound:
        return "absent"


@pytest.mark.parametrize("scope_name", [SHARED, "viewer:key-of-bob"], ids=["shared", "viewer"])
@pytest.mark.parametrize("kind", ["value", "absence", "listing"])
def test_an_entry_written_behind_the_owners_back_is_stale_until_the_max_age(
    scope: LocalSpaceFiles, scope_name: str, kind: str
) -> None:
    clock = FakeClock()
    files = _cache(max_age_seconds=60, clock=clock).files(scope, SPACE, scope_name)
    path = "data/cards/one.json"
    if kind == "value":
        _write(scope, path, {"title": "v1"})
        read = lambda: files.read_json(path)  # noqa: E731
        stale = {"title": "v1"}
        change = lambda: _replace_behind_the_owners_back(scope, path, {"title": "v2"})  # noqa: E731
        fresh = {"title": "v2"}
    elif kind == "absence":
        scope.mkdirs("data/cards")
        read = lambda: files.read_json(path)  # noqa: E731
        stale = "absent"
        change = lambda: scope.create_json(path, {"title": "new"})  # noqa: E731
        fresh = {"title": "new"}
    else:
        _write(scope, path, {"title": "v1"})
        read = lambda: files.list_paths("data/cards")  # noqa: E731
        stale = ["one.json"]
        change = lambda: scope.create_json("data/cards/two.json", {"title": "v2"})  # noqa: E731
        fresh = ["one.json", "two.json"]

    assert _outcome(read) == stale  # warm: the owner's cache now holds this answer
    change()

    clock.advance(59)
    assert _outcome(read) == stale
    clock.advance(1)
    assert _outcome(read) == fresh


def test_a_read_that_pauses_past_the_max_age_before_inserting_is_not_served_afterwards(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(scope, "data/cards/one.json", {"title": "v1"})
    clock = FakeClock()
    taken, resume = _hold_the_next_read_after_its_bytes(monkeypatch, "data/cards/one.json")
    files = _cache(max_age_seconds=60, clock=clock).files(DelegatingFiles(scope), SPACE, SHARED)
    returned: list[dict] = []
    reader = threading.Thread(
        target=lambda: returned.append(files.read_json("data/cards/one.json"))
    )
    reader.start()
    try:
        # The file's bytes are read; the read is held before the cache inserts what it read.
        assert taken.wait(10)
        # The store changes while the old snapshot is held, and the snapshot ages past the max age.
        _replace_behind_the_owners_back(scope, "data/cards/one.json", {"title": "v2"})
        clock.advance(61)
    finally:
        resume.set()
        reader.join(10)

    assert returned == [{"title": "v1"}]  # the paused read itself returns what it read
    assert files.read_json("data/cards/one.json") == {"title": "v2"}


INVALID_PATHS = [
    "/data/cards/one.json",
    "data//cards/one.json",
    "data/cards/",
    "data/./cards/one.json",
    "data/../data/cards/one.json",
    "",
]


@pytest.mark.parametrize("path", INVALID_PATHS)
def test_an_invalid_path_is_refused_before_any_lookup_or_write(
    scope: LocalSpaceFiles, path: str
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache().files(DelegatingFiles(scope), SPACE, SHARED)
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}  # warm: hits are possible
    # The store changes behind the cache, so a cache hit shows as the old value.
    _overwrite(scope, "data/cards/one.json", {"title": "Changed outside"})
    stored_before = sorted(p.relative_to(scope._root) for p in scope._root.rglob("*"))

    with pytest.raises(InvalidInput):
        files.read_json(path)
    with pytest.raises(InvalidInput):
        files.list_paths(path)
    with pytest.raises(InvalidInput):
        files.list_page(path, after=None, limit=10)
    with pytest.raises(InvalidInput):
        files.create_json(path, {"title": "Rogue"})
    with pytest.raises(InvalidInput):
        files.delete_tree(path)
    with pytest.raises(InvalidInput):
        files.mkdirs(path)
    # Batches answer the valid path and give the invalid one its own error.
    [valid, refused] = files.read_json_batch(["data/cards/one.json", path])
    assert valid.value == {"title": "Ship"}  # from memory
    assert isinstance(refused.error, InvalidInput)
    [_listed, refused_listing] = files.list_paths_batch(["data/cards", path])
    assert isinstance(refused_listing.error, InvalidInput)

    # Nothing was written or removed, and the valid path is still answered from memory.
    assert sorted(p.relative_to(scope._root) for p in scope._root.rglob("*")) == stored_before
    assert scope.read_json("data/cards/one.json") == {"title": "Changed outside"}
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}
