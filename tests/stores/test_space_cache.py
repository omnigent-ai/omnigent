"""The owner's file cache and group commit: hits, bounds, isolation, writes and in-flight fills."""

from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.stores.space_store import (
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
)
from omnigent.stores.space_store.cache import _MISS, SpaceCache
from omnigent.stores.space_store.group_commit import GroupCommit
from omnigent.stores.space_store.local import LocalSpaceFiles
from tests._helpers.file_access import record_file_access

SPACE = "a" * 32
SHARED = "shared"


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


def _write_behind_the_cache(scope: LocalSpaceFiles, path: str, value: dict | str) -> None:
    """Changes the stored file behind the cache, as a writer outside the owner does: *value* is
    written as the store's compact JSON, or as the raw text given."""
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    scope._resolve(path).write_text(text)


OWNER_MUTATIONS = [
    # (owner write, what the cache and the store then answer, the listings both then hold)
    pytest.param(
        "create",
        {"data/cards/late.json": {"title": "Late"}},
        {"data/cards": ["late.json", "one.json", "two.json"]},
        id="create-over-a-cached-absence",
    ),
    pytest.param("mkdirs", {}, {"data": ["cards", "notes"]}, id="mkdirs"),
    pytest.param(
        "delete", {"data/cards/two.json": NotFound}, {"data/cards": ["one.json"]}, id="delete"
    ),
]


@pytest.mark.parametrize("read", ["single", "batched"])
def test_a_large_file_is_cached_as_the_bytes_it_was_read_from_never_encoded_again(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    # A revision can hold about a megabyte of HTML. A cold fill keeps the bytes the store read
    # and checked: it encodes nothing, since encoding a whole file holds the interpreter for
    # every thread. The entry is charged the file's size, a hit answers the stored value, and a
    # file the store refuses is neither answered nor cached.
    from types import SimpleNamespace

    from omnigent.stores.space_store import cache as cache_module

    revision = {"html": "<main>" + "x" * 1_000_000 + "</main>", "sdk_version": 1}
    _write(scope, "state/revisions/r1.json", revision)
    _write(scope, "state/revisions/r2.json", {"html": "<main>Board</main>"})
    _write_behind_the_cache(scope, "state/revisions/r2.json", '{"html": NaN}')
    size = scope._resolve("state/revisions/r1.json").stat().st_size
    encodes: list[int] = []

    def dumps(value: Any, **options: Any) -> str:
        encodes.append(1)
        return json.dumps(value, **options)

    monkeypatch.setattr(cache_module, "json", SimpleNamespace(dumps=dumps, loads=json.loads))
    cache = _cache()
    files = cache.files(scope, SPACE, SHARED)

    if read == "single":
        cold = files.read_json("state/revisions/r1.json")
        with pytest.raises(CorruptData):
            files.read_json("state/revisions/r2.json")
    else:
        cold, refused = files.read_json_batch(
            ["state/revisions/r1.json", "state/revisions/r2.json"]
        )
        assert isinstance(refused.error, CorruptData)
        cold = cold.value
    filled = cache.cached_bytes()
    warm = files.read_json("state/revisions/r1.json")

    assert encodes == []
    assert cold == warm == revision
    assert size <= filled <= size + 2048  # the file's bytes, and one entry's bookkeeping
    assert cache.cached_bytes() == filled  # the hit added nothing; the refused file is not held
    with pytest.raises(CorruptData):
        files.read_json("state/revisions/r2.json")


@pytest.mark.parametrize(("mutation", "reads", "listings"), OWNER_MUTATIONS)
def test_an_owners_write_replaces_its_own_cached_entries_and_keeps_its_siblings(
    scope: LocalSpaceFiles, mutation: str, reads: dict, listings: dict
) -> None:
    _write(scope, "data/cards/one.json", {"title": "One"})
    _write(scope, "data/cards/two.json", {"title": "Two"})
    files = _cache().files(scope, SPACE, SHARED)
    files.read_json("data/cards/one.json")
    files.read_json("data/cards/two.json")
    # A listing not yet cached is paged by the store.
    assert files.list_page("data/cards", after=None, limit=1) == (["one.json"], True)
    files.list_paths("data")
    files.list_paths("data/cards")
    with pytest.raises(NotFound):
        files.read_json("data/cards/late.json")
    _write_behind_the_cache(scope, "data/cards/late.json", {"title": "Elsewhere"})
    with pytest.raises(NotFound):  # the cached absence answers, not the store
        files.read_json("data/cards/late.json")
    scope._resolve("data/cards/late.json").unlink()
    # The sibling changes behind the cache: its entry must outlive the owner's write.
    _write_behind_the_cache(scope, "data/cards/one.json", {"title": "Elsewhere"})

    if mutation == "create":
        files.create_json("data/cards/late.json", {"title": "Late"})
    elif mutation == "mkdirs":
        files.mkdirs("data/notes")
    else:
        files.delete_tree("data/cards/two.json")

    assert files.read_json("data/cards/one.json") == {"title": "One"}
    for path, value in reads.items():
        for reader in (files, scope):  # through the cache, and as stored
            if value is NotFound:
                with pytest.raises(NotFound):
                    reader.read_json(path)
            else:
                assert reader.read_json(path) == value
    for path, names in listings.items():
        assert files.list_paths(path) == names == scope.list_paths(path)
        # The cached listing pages as the store does, one name at a time.
        paged, after = [], None
        while True:
            page, more = files.list_page(path, after=after, limit=1)
            paged += page
            if not more:
                break
            after = page[-1]
        assert paged == names


def test_deleting_a_tree_drops_what_was_cached_under_it(
    scope: LocalSpaceFiles, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    files = _cache().files(scope, SPACE, SHARED)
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

    shared = cache.files(scope, SPACE, SHARED)
    viewer = cache.files(other, SPACE, "viewer:key-of-bob")
    other_space = cache.files(second_space, "b" * 32, SHARED)

    assert shared.read_json("data/cards/one.json") == {"owner": "shared"}
    assert viewer.read_json("data/cards/one.json") == {"owner": "viewer"}
    assert other_space.read_json("data/cards/one.json") == {"owner": "second space"}
    # Each cached answer still matches its own store after the others are warm.
    assert shared.read_json("data/cards/one.json") == {"owner": "shared"}


def _one_entry_bytes(scope: LocalSpaceFiles, path: str) -> int:
    probe = _cache()
    probe.files(scope, SPACE, SHARED).read_json(path)
    return probe.cached_bytes()


def test_the_least_recently_used_file_is_evicted_first(scope: LocalSpaceFiles) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name, "pad": "x" * 100})
    unit = _one_entry_bytes(scope, "data/cards/a.json")
    counting = scope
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
        _write_behind_the_cache(
            scope, f"data/cards/{name}.json", {"name": name.upper(), "pad": "x" * 100}
        )
    # a and c are still held, so they keep their old values; b was evicted and refills.
    assert files.read_json("data/cards/a.json")["name"] == "a"
    assert files.read_json("data/cards/c.json")["name"] == "c"
    assert files.read_json("data/cards/b.json")["name"] == "B"

    # A file larger than the whole budget is answered but never retained.
    _write(scope, "data/cards/big.json", {"pad": "x" * (4 * unit)})
    assert files.read_json("data/cards/big.json") == {"pad": "x" * (4 * unit)}
    _write_behind_the_cache(scope, "data/cards/big.json", {"pad": "changed"})
    assert files.read_json("data/cards/big.json") == {"pad": "changed"}

    # Keys count too: two entries with short keys fit a budget, the same values under long keys
    # do not, so the second long-keyed read evicts the first.
    long_directory = "data/" + "d" * 200
    for directory in ("data/s", long_directory):
        for name in ("a", "b"):
            _write(scope, f"{directory}/{name}.json", {"n": name})
    short_entry = _one_entry_bytes(scope, "data/s/a.json")
    keyed = _cache(max_bytes=2 * short_entry + 10, per_space_bytes=10 * short_entry)
    keyed_files = keyed.files(scope, SPACE, SHARED)
    keyed_files.read_json(f"{long_directory}/a.json")
    keyed_files.read_json(f"{long_directory}/b.json")
    _write_behind_the_cache(scope, f"{long_directory}/a.json", {"n": "A"})
    assert keyed_files.read_json(f"{long_directory}/a.json") == {"n": "A"}  # evicted: read again


def _retained_by(work: Callable[[], None]) -> int:
    """The bytes still allocated after *work*, measured with tracemalloc."""
    import gc
    import tracemalloc

    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        work()
        gc.collect()
        return tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()


def test_the_memory_held_stays_within_the_budget_for_deeply_nested_documents(
    scope: LocalSpaceFiles,
) -> None:
    # Many small containers make a document's Python objects far larger than its JSON: the
    # memory actually retained by the cache, measured, must stay within the budget it enforces.
    document = {"items": [{} for _ in range(8000)]}  # about 24 KB of JSON, 8,002 nodes
    names = [f"data/cards/{index}.json" for index in range(20)]
    for name in names:
        _write(scope, name, document)
    budget = 200_000
    cache = _cache(max_bytes=budget, per_space_bytes=budget)
    files = cache.files(scope, SPACE, SHARED)

    def read_every_document() -> None:
        for name in names:
            assert files.read_json(name) == document

    retained = _retained_by(read_every_document)

    assert retained <= budget * 1.25, retained
    # The cache did hold documents: the newest is answered from memory, not from storage.
    _write_behind_the_cache(scope, names[-1], {"items": []})
    assert files.read_json(names[-1]) == document


def test_scoped_drops_are_charged_and_past_a_bound_the_whole_space_goes(
    scope: LocalSpaceFiles,
) -> None:
    # One cached entry keeps its space's scoped drops; each distinct delete adds one. What they
    # retain, measured, is within what they are charged; the 1,025th drops the whole space, and
    # so does a drop past the space's share or, once no entry is left to evict, the total.
    _write(scope, "data/cards/one.json", {"title": "Ship"})
    cache = _cache(max_bytes=2_000_000, per_space_bytes=2_000_000)
    files = cache.files(scope, SPACE, SHARED)
    files.read_json("data/cards/one.json")
    entry_bytes = cache.cached_bytes()

    def drop_1024() -> None:
        for index in range(1024):
            cache.drop_subtree(SPACE, SHARED, f"data/notes/{index:04d}")

    retained = _retained_by(drop_1024)
    charged = cache.cached_bytes() - entry_bytes
    assert 0 < retained <= charged * 1.25, (retained, charged)
    _write_behind_the_cache(scope, "data/cards/one.json", {"title": "Changed"})
    assert files.read_json("data/cards/one.json") == {"title": "Ship"}  # the entry survives

    cache.drop_subtree(SPACE, SHARED, "data/notes/1024")

    assert cache.cached_bytes() == 0  # the space, its entry and its drops went together
    assert files.read_json("data/cards/one.json") == {"title": "Changed"}

    # A space with a smaller share: its drops never hold more than it.
    budget = 100_000
    cache = _cache(max_bytes=budget, per_space_bytes=budget)
    files = cache.files(scope, SPACE, SHARED)
    files.read_json("data/cards/one.json")
    held: list[int] = []

    def drop_many() -> None:
        for index in range(1024):
            cache.drop_subtree(SPACE, SHARED, f"data/notes/{index:04d}")
            held.append(cache.cached_bytes())

    retained = _retained_by(drop_many)

    assert max(held) <= budget
    assert retained <= budget * 1.25, retained

    # Spaces with fills in flight and nothing cached share a smaller total: a drop that does
    # not fit in it gives way to a whole-space drop, which refuses that space's fill too.
    shared_total = _cache(max_bytes=1000, per_space_bytes=500)
    held.clear()
    with contextlib.ExitStack() as filling:
        fills = {}
        for index in range(8):
            space_id = f"{index:032x}"
            filling.enter_context(shared_total.filling(space_id))
            fills[space_id] = shared_total.begin_fill(space_id)
            shared_total.drop_subtree(space_id, SHARED, "data/notes/gone")
            held.append(shared_total.cached_bytes())
        for space_id, fill in fills.items():
            key = (space_id, SHARED, "data/notes", "f", "gone.json")
            shared_total.put_document(key, {"stale": True}, fill)
            assert shared_total.get(key) is _MISS

    assert 8 * held[0] > 1000  # the drops alone would pass the total
    assert max(held) <= 1000, held


def test_one_space_over_its_share_evicts_only_its_own_files(scope: LocalSpaceFiles) -> None:
    for name in ("a", "b", "c"):
        _write(scope, f"data/cards/{name}.json", {"name": name, "pad": "x" * 200})
    unit = _one_entry_bytes(scope, "data/cards/a.json")
    cache = _cache(max_bytes=10 * unit, per_space_bytes=2 * unit + 1)
    big = cache.files(scope, SPACE, SHARED)
    small_space = "b" * 32
    small = cache.files(scope, small_space, SHARED)
    small.read_json("data/cards/a.json")

    for name in ("a", "b", "c"):
        assert big.read_json(f"data/cards/{name}.json")["name"] == name

    for name in ("a", "b", "c"):
        _write_behind_the_cache(
            scope, f"data/cards/{name}.json", {"name": name.upper(), "pad": "x" * 200}
        )
    # The oversized space kept only its share: its oldest file was evicted and refills from the
    # store, while its newest file is still held with the value it had.
    oversized_again = cache.files(scope, SPACE, SHARED)
    assert oversized_again.read_json("data/cards/a.json")["name"] == "A"
    assert oversized_again.read_json("data/cards/c.json")["name"] == "c"

    # The small space's own entry was not evicted by the oversized space.
    other = cache.files(scope, small_space, SHARED)
    assert other.read_json("data/cards/a.json")["name"] == "a"

    # Dropping a space forgets all of its files and leaves the other space's alone.
    cache.drop_space(SPACE)
    assert oversized_again.read_json("data/cards/c.json")["name"] == "C"
    assert other.read_json("data/cards/a.json")["name"] == "a"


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


def _held_linger(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Hold every batch leader's linger until the returned event is set, so a batch admits
    exactly the callers a test sends it, however slowly they arrive."""
    from types import SimpleNamespace

    from omnigent.stores.space_store import group_commit

    over = threading.Event()
    monkeypatch.setattr(group_commit, "time", SimpleNamespace(sleep=lambda _: over.wait(10)))
    return over


@pytest.mark.parametrize("drop", ["drop_all", "set_epoch", "drop_space"])
def test_a_cache_wide_or_whole_space_drop_refuses_fills_in_flight_and_frees_entries_off_the_lock(
    scope: LocalSpaceFiles, drop: str
) -> None:
    for name in ("a", "b"):
        _write(scope, f"data/cards/{name}.json", {"name": name})
    cache = _cache()
    files = cache.files(scope, SPACE, SHARED)
    other = cache.files(scope, "b" * 32, SHARED)
    other.read_json("data/cards/b.json")
    other_bytes = cache.cached_bytes()
    files.read_json("data/cards/a.json")
    lock_free_while_freed: list[bool] = []

    class _ProbesTheLockWhenFreed:
        """A cached value that, when the cache frees it, asks from another thread whether the
        cache's lock can be taken."""

        def __del__(self) -> None:
            def probe() -> None:
                taken = cache._lock.acquire(timeout=2)
                lock_free_while_freed.append(taken)
                if taken:
                    cache._lock.release()

            prober = threading.Thread(target=probe)
            prober.start()
            prober.join()

    cache.put(
        (SPACE, SHARED, "data/cards", "f", "probe.json"),
        _ProbesTheLockWhenFreed(),
        cache.begin_fill(SPACE),
    )
    key = (SPACE, SHARED, "data/cards", "f", "late.json")
    with cache.filling(SPACE):
        in_flight = cache.begin_fill(SPACE)
        if drop == "drop_all":
            cache.drop_all()
        elif drop == "set_epoch":
            cache.set_epoch(cache.epoch_value + 1)
        else:
            cache.drop_space(SPACE)
        # A whole-space drop keeps the other space's entry; a cache-wide one keeps nothing.
        assert cache.cached_bytes() == (other_bytes if drop == "drop_space" else 0)
        cache.put_document(key, {"name": "stale"}, in_flight)
        assert cache.get(key) is _MISS  # the fill started before the drop is refused
        cache.put_document(key, {"name": "fresh"}, cache.begin_fill(SPACE))
    assert lock_free_while_freed == [True]  # entries were freed with the lock released
    assert cache.get(key) is not _MISS
    _write_behind_the_cache(scope, "data/cards/a.json", {"name": "A"})
    _write_behind_the_cache(scope, "data/cards/b.json", {"name": "B"})
    assert files.read_json("data/cards/a.json") == {"name": "A"}  # nothing survived the drop
    survived = {"name": "b"} if drop == "drop_space" else {"name": "B"}
    assert other.read_json("data/cards/b.json") == survived


def test_a_whole_space_drop_of_a_large_space_never_serves_an_entry_it_has_not_yet_evicted(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Eviction runs a chunk per lock hold. Between chunks, an entry from before the drop is a
    # miss, and one filled after the drop is served and kept.
    from omnigent.stores.space_store import cache as cache_module

    monkeypatch.setattr(cache_module, "_RELEASE_CHUNK", 2)
    cache = _cache()
    old_keys = [(SPACE, SHARED, "data/cards", "f", f"{index}.json") for index in range(5)]
    for old_key in old_keys:
        cache.put_document(old_key, {"old": True}, cache.begin_fill(SPACE))
    fresh = (SPACE, SHARED, "data/cards", "f", "fresh.json")
    seen_between_chunks: list[tuple[bool, bool]] = []
    real_sleep = cache_module.time.sleep

    def between_chunks(seconds: float) -> None:
        if fresh not in cache._entries:
            cache.put_document(fresh, {"old": False}, cache.begin_fill(SPACE))
        remaining_old = [old_key for old_key in old_keys if old_key in cache._entries]
        if remaining_old:  # a lookup of a not yet evicted entry evicts it instead
            seen_between_chunks.append(
                (cache.get(remaining_old[-1]) is _MISS, cache.get(fresh) is not _MISS)
            )
        real_sleep(seconds)

    monkeypatch.setattr(cache_module.time, "sleep", between_chunks)
    cache.drop_space(SPACE)

    assert seen_between_chunks and all(seen == (True, True) for seen in seen_between_chunks)
    assert not any(old_key in cache._entries for old_key in old_keys)
    assert json.loads(cache.get(fresh)) == {"old": False}  # type: ignore[arg-type]
    assert not cache._space_drops  # the drop's marker is gone once its entries are


@pytest.mark.parametrize("store", ["local", "batching"])
def test_only_a_store_that_batches_its_calls_writes_through_a_batch(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    # While a flush is held, a write over a store that batches its calls (a remote one) joins
    # the next batch and waits with it; a write over the local store, whose calls are cheap,
    # never joins one, so it does not wait out a linger.
    class _Batching(LocalSpaceFiles):
        batches_reads = True

    inner = scope if store == "local" else _Batching(scope._root, scope._tmp_dir)
    inner.mkdirs("data/cards")
    commit = GroupCommit(linger_seconds=2.0)
    linger_over = _held_linger(monkeypatch)
    started, release = threading.Event(), threading.Event()

    def holds_the_flush() -> None:
        started.set()
        release.wait(10)

    holder = threading.Thread(target=commit.run, args=(holds_the_flush,))
    holder.start()
    assert started.wait(10)
    files = _cache(commit=commit).files(inner, SPACE, SHARED)
    writer = threading.Thread(
        target=files.create_json, args=("data/cards/one.json", {"title": "Ship"})
    )
    try:
        writer.start()
        if store == "local":
            writer.join(10)
            assert not writer.is_alive() and _batch_size(commit) == 0
        else:
            deadline = time.monotonic() + 10
            while _batch_size(commit) < 1 and time.monotonic() < deadline:
                time.sleep(0.001)
            assert _batch_size(commit) == 1 and writer.is_alive()  # waiting in the batch
    finally:
        linger_over.set()
        release.set()
        writer.join(10)
        holder.join(10)

    assert scope.read_json("data/cards/one.json") == {"title": "Ship"}


def test_a_batch_fails_only_the_callers_whose_own_write_fails_under_their_own_deadline(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Four writers join one batch behind a held flush: two plain creates, one of a file that
    # exists, and one made under a fence whose deadline has passed. The pool runs them all, each
    # under its own caller's fence, and only the conflicting and the expired write fail.
    from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence

    scope.mkdirs("data/cards")
    scope.create_json("data/cards/taken.json", {"by": "earlier"})
    commit = GroupCommit(linger_seconds=2.0)
    linger_over = _held_linger(monkeypatch)
    started = threading.Event()
    release = threading.Event()

    def holds_the_flush() -> None:
        started.set()
        release.wait(10)

    holder = threading.Thread(target=commit.run, args=(holds_the_flush,))
    holder.start()
    assert started.wait(10)

    outcomes: dict[str, str] = {}
    # The two plain creates must run at the same time: the barrier times out (and both fail)
    # unless the batch runs its members together.
    together = threading.Barrier(2, timeout=10)

    def submit(name: str, path: str, expired: bool = False) -> None:
        fence = write_fence(-1.0) if expired else contextlib.nullcontext()

        def operation() -> None:
            if name in ("one", "two"):
                together.wait()
            scope.create_json(path, {"by": name})

        try:
            with fence:
                commit.run(operation)
            outcomes[name] = "written"
        except Conflict:
            outcomes[name] = "conflict"
        except WriteDeadlineExceeded:
            outcomes[name] = "past-deadline"

    writers = [
        threading.Thread(target=submit, args=("one", "data/cards/one.json")),
        threading.Thread(target=submit, args=("taken", "data/cards/taken.json")),
        threading.Thread(target=submit, args=("late", "data/cards/late.json", True)),
        threading.Thread(target=submit, args=("two", "data/cards/two.json")),
    ]
    for writer in writers:
        writer.start()
    # All four are admitted to the batch that waits behind the held flush before it is released.
    deadline = time.monotonic() + 10
    while _batch_size(commit) < 4 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert _batch_size(commit) == 4
    linger_over.set()  # the batch closes with all four
    release.set()
    for thread in [holder, *writers]:
        thread.join(timeout=10)

    assert outcomes == {
        "one": "written",
        "two": "written",
        "taken": "conflict",
        "late": "past-deadline",
    }
    assert scope.read_json("data/cards/one.json") == {"by": "one"}
    assert scope.read_json("data/cards/two.json") == {"by": "two"}
    assert scope.read_json("data/cards/taken.json") == {"by": "earlier"}
    with pytest.raises(NotFound):
        scope.read_json("data/cards/late.json")


def test_writes_past_the_batch_bound_run_in_further_batches_and_all_land(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Five writers arrive one at a time while a flush is held, with at most two per batch: the
    # open batch never holds more than two, a third writer opens the next one, and every write
    # lands once.
    scope.mkdirs("data/cards")
    commit = GroupCommit(linger_seconds=2.0, max_batch=2)
    linger_over = _held_linger(monkeypatch)
    started, release = threading.Event(), threading.Event()

    def holds_the_flush() -> None:
        started.set()
        release.wait(10)

    holder = threading.Thread(target=commit.run, args=(holds_the_flush,))
    holder.start()
    assert started.wait(10)

    def write(index: int) -> None:
        commit.run(lambda: scope.create_json(f"data/cards/{index}.json", {"n": index}))

    writers: list[threading.Thread] = []
    open_sizes: list[int] = []
    for index, expected in enumerate([1, 2, 1, 2, 1]):
        writer = threading.Thread(target=write, args=(index,))
        writers.append(writer)
        writer.start()
        # This writer is admitted once the open batch, read under the batch's own lock, holds
        # the number this order of arrivals gives.
        deadline = time.monotonic() + 10
        while _batch_size(commit) != expected and time.monotonic() < deadline:
            time.sleep(0.001)
        open_sizes.append(_batch_size(commit))
    linger_over.set()  # every batch closes with the writers it admitted
    for writer in writers:
        writer.join(timeout=10)
    release.set()
    holder.join(timeout=10)

    assert open_sizes == [1, 2, 1, 2, 1]  # never past the bound; the third writer opened anew
    assert [scope.read_json(f"data/cards/{index}.json") for index in range(5)] == [
        {"n": index} for index in range(5)
    ]

    # Lone writes run their flushes on their own callers' threads, and still share the pool's
    # bound: six at once, with two workers, never run more than two operations together.
    bounded = GroupCommit(linger_seconds=0, workers=2)
    counted = threading.Lock()
    running, peak = [0], [0]

    def slow_create(index: int) -> None:
        with counted:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)  # long enough for the other callers to arrive meanwhile
        scope.create_json(f"data/cards/bounded-{index}.json", {"n": index})
        with counted:
            running[0] -= 1

    callers = [
        threading.Thread(target=bounded.run, args=(lambda index=index: slow_create(index),))
        for index in range(6)
    ]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(10)
    assert peak[0] == 2, peak
    assert len(scope.list_paths("data/cards")) == 5 + 6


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
    files = cache.files(scope, SPACE, SHARED)
    files.read_json("data/cards/a.json")
    files.read_json("data/cards/b.json")  # evicts a, the space's only entry
    # The store changes behind the cache: the retained entry answers with its old value, and
    # the evicted one is read again.
    _write_behind_the_cache(scope, "data/cards/a.json", {"name": "A", "pad": "x" * 100})
    _write_behind_the_cache(scope, "data/cards/b.json", {"name": "B", "pad": "x" * 100})

    again = cache.files(scope, SPACE, SHARED)
    assert again.read_json("data/cards/b.json")["name"] == "b"
    assert again.read_json("data/cards/a.json")["name"] == "A"
    cache.drop_space(SPACE)
    assert cache.cached_bytes() == 0


def test_a_batched_read_answers_hits_from_memory_and_sends_only_misses_to_the_store(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(scope, "data/cards/a.json", {"name": "a"})
    _write(scope, "data/cards/b.json", {"name": "b"})
    _write(scope, "data/cards/broken.json", {"name": "broken"})
    _write(scope, "data/tags/one.json", {"title": "Ship", "tags": {"color": "red"}})
    scope.mkdirs("data/notes")
    cache = _cache()
    files = cache.files(scope, SPACE, SHARED)
    files.read_json("data/cards/a.json")
    # The store changes behind the cache: a hit answers with the old value, a miss with the new.
    _write_behind_the_cache(scope, "data/cards/a.json", {"name": "A"})
    _write_behind_the_cache(scope, "data/cards/b.json", {"name": "B"})
    _write_behind_the_cache(scope, "data/cards/broken.json", "{not json")
    opened, listed = record_file_access(monkeypatch, scope._root, relative=True)

    paths = ["data/cards/a.json", "data/cards/b.json", "data/cards/gone.json"]
    results = files.read_json_batch([*paths, "data/cards/broken.json"])

    assert [r.value for r in results[:2]] == [{"name": "a"}, {"name": "B"}]
    assert isinstance(results[2].error, NotFound)
    assert isinstance(results[3].error, CorruptData)  # one path's failure leaves the rest
    # Only the misses reached the store's files: the hit never did.
    assert "data/cards/a.json" not in opened
    assert {"data/cards/b.json", "data/cards/broken.json"} <= set(opened)
    opened.clear()
    # The batch cached what it read, but not the failure: b answers from memory, and the
    # repaired file is read again.
    _write_behind_the_cache(scope, "data/cards/b.json", {"name": "b"})
    _write_behind_the_cache(scope, "data/cards/broken.json", {"name": "fixed"})
    opened.clear()  # the writes behind the cache opened files too
    again = files.read_json_batch(["data/cards/b.json", "data/cards/broken.json"])
    assert [r.value for r in again] == [{"name": "B"}, {"name": "fixed"}]
    assert set(opened) == {"data/cards/broken.json"}
    # A path that breaks the path contract fails its own slot only, and is never looked up.
    opened.clear()
    mixed = files.read_json_batch(["data/cards/b.json", "../outside.json", "data/cards/a.json"])
    assert isinstance(mixed[1].error, InvalidInput)
    assert [mixed[0].value, mixed[2].value] == [{"name": "B"}, {"name": "a"}]
    assert opened == []  # both valid paths answer from memory
    # A caller that changes what it was given changes nothing the cache holds, from the read
    # that fills it or from a hit, nested values included (a shallow copy would share them).
    files.read_json_batch(["data/tags/one.json"])[0].value["title"] = "changed by caller"
    files.read_json_batch(["data/tags/one.json"])[0].value["tags"]["color"] = "changed by caller"
    assert files.read_json("data/tags/one.json") == {"title": "Ship", "tags": {"color": "red"}}

    # Listings are batched the same way, and a listing answered by the batch is cached.
    listed_now = files.list_paths_batch(["data/cards", "data/notes"])
    assert [r.value for r in listed_now] == [["a.json", "b.json", "broken.json"], []]
    _write(scope, "data/notes/late.json", {"name": "late"})
    listed.clear()
    opened.clear()
    assert files.list_paths_batch(["data/notes"])[0].value == []
    assert listed == []  # answered from memory

    # Inside a store lock a read goes to the store, batched or single, through whichever
    # wrapper of the space makes it (each service call wraps the files afresh), so a lock
    # holder sees the latest writes.
    opened.clear()
    another_wrapper = cache.files(scope, SPACE, SHARED)
    with files.exclusive("records"):
        held = files.read_json_batch(["data/cards/b.json"])
        held_listing = files.list_paths_batch(["data/notes"])
        single = another_wrapper.read_json("data/cards/b.json")
    assert held[0].value == {"name": "b"}
    assert held_listing[0].value == ["late.json"]
    assert single == {"name": "b"}
    assert "data/cards/b.json" in opened and "data/notes" in listed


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
    from collections import OrderedDict

    class Walked(OrderedDict):
        """A cache table that counts every traversal of it."""

        walks = 0

        def __iter__(self) -> Iterator:  # type: ignore[type-arg]
            Walked.walks += 1
            return super().__iter__()

        def items(self):  # type: ignore[no-untyped-def]
            Walked.walks += 1
            return super().items()

        def keys(self):  # type: ignore[no-untyped-def]
            Walked.walks += 1
            return super().keys()

        def values(self):  # type: ignore[no-untyped-def]
            Walked.walks += 1
            return super().values()

    cache = SpaceCache()
    held = json.dumps({"title": "x" * 200}, separators=(",", ":")).encode("utf-8")
    covered = [
        (SPACE, SHARED, "cards/7", "f", "record.json"),
        (SPACE, SHARED, "cards/7/history", "f", "v1.json"),
        (SPACE, SHARED, "cards/7/history", "f", "v2.json"),
    ]
    others = [(SPACE, SHARED, f"cards/{index}", "f", "record.json") for index in range(5000)]
    others.remove(covered[0])
    for key in [*others, *covered]:
        cache.put(key, held, cache.begin_fill(SPACE))
    cache._entries = Walked(cache._entries)
    cache._space_entries[SPACE] = Walked(cache._space_entries[SPACE])
    retained = cache.cached_bytes()

    cache.drop_subtree(SPACE, SHARED, "cards/7")

    # The drop walked no table and removed nothing from memory yet: it recorded one generation,
    # charged as one small record whatever the number of entries it covers.
    assert Walked.walks == 0
    assert 0 < cache.cached_bytes() - retained < 1024
    # A covered entry is a miss, and the lookup is what frees it.
    for key in covered:
        assert cache.get(key) is _MISS
    assert cache.cached_bytes() < retained
    # Entries outside the path, including one whose name only starts with it, are still served.
    assert cache.get((SPACE, SHARED, "cards/8", "f", "record.json")) == held
    assert cache.get((SPACE, SHARED, "cards/70", "f", "record.json")) == held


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


class FakeClock:
    """Monotonic seconds that only move when a test advances them."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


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
    # A create that is not interrupted is not cached either: the next read reads the store.
    files.mkdirs("data/cards")
    files.create_json("data/cards/one.json", {"title": "Again"})
    _write_behind_the_cache(
        store.space_files(space.id), "data/cards/one.json", {"title": "Stored later"}
    )
    assert files.read_json("data/cards/one.json") == {"title": "Stored later"}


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


def test_an_entry_written_behind_the_owners_back_is_stale_until_the_max_age(
    scope: LocalSpaceFiles,
) -> None:
    clock = FakeClock()
    files = _cache(max_age_seconds=60, clock=clock).files(scope, SPACE, SHARED)
    path = "data/cards/one.json"
    _write(scope, path, {"title": "v1"})
    assert files.read_json(path) == {"title": "v1"}  # warm: the owner's cache now holds it
    _write_behind_the_cache(scope, path, {"title": "v2"})

    clock.advance(59)
    assert files.read_json(path) == {"title": "v1"}  # a hit does not extend its lifetime
    clock.advance(1)
    assert files.read_json(path) == {"title": "v2"}


def test_a_read_that_pauses_past_the_max_age_before_inserting_is_not_served_afterwards(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(scope, "data/cards/one.json", {"title": "v1"})
    clock = FakeClock()
    taken, resume = _hold_the_next_read_after_its_bytes(monkeypatch, "data/cards/one.json")
    files = _cache(max_age_seconds=60, clock=clock).files(scope, SPACE, SHARED)
    returned: list[dict] = []
    reader = threading.Thread(
        target=lambda: returned.append(files.read_json("data/cards/one.json"))
    )
    reader.start()
    try:
        # The file's bytes are read; the read is held before the cache inserts what it read.
        assert taken.wait(10)
        # The store changes while the old snapshot is held, and the snapshot ages past the max age.
        _write_behind_the_cache(scope, "data/cards/one.json", {"title": "v2"})
        clock.advance(61)
    finally:
        resume.set()
        reader.join(10)

    assert returned == [{"title": "v1"}]  # the paused read itself returns what it read
    assert files.read_json("data/cards/one.json") == {"title": "v2"}
