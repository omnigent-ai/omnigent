"""The owner's file cache: hits, bounds, isolation, writes and in-flight fills."""

from __future__ import annotations

import contextlib
import io
import json
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.stores.space_store import (
    Conflict,
    CorruptData,
    NotFound,
    SpaceFiles,
)
from omnigent.stores.space_store.cache import _MISS, SpaceCache
from omnigent.stores.space_store.local import LocalSpaceFiles
from tests._helpers.file_access import posix_path
from tests.stores.fake_databricks_files import make_volume_space_store

SPACE = "a" * 32
SHARED = "shared"


@pytest.fixture
def scope(tmp_path: Path) -> LocalSpaceFiles:
    root = tmp_path / "scope"
    temporary = tmp_path / "tmp"
    root.mkdir()
    temporary.mkdir()
    return LocalSpaceFiles(root, temporary)


def _cache(**overrides: Any) -> SpaceCache:
    return SpaceCache(**overrides)


def _write(scope: SpaceFiles, path: str, value: dict) -> None:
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


def test_a_large_file_is_cached_as_the_bytes_it_was_read_from_never_encoded_again(
    scope: LocalSpaceFiles,
) -> None:
    # Retain validated raw bytes, including whitespace, and charge their retained size. The
    # many small containers make the decoded object about five times its JSON, so the memory the
    # cold fill retains, measured against the decoded object's, shows that only the bytes are
    # kept, with room for what other threads allocate meanwhile.
    revision = {
        "html": "<main>" + "x" * 200_000 + "</main>",
        "items": [{} for _ in range(30_000)],
        "sdk_version": 1,
    }
    _write(scope, "state/revisions/r1.json", revision)
    stored = (
        '{"html": '
        + json.dumps(revision["html"])
        + ', "items": '
        + json.dumps(revision["items"])
        + ","
        + " " * 100_000
        + '"sdk_version": 1}'
    )
    _write_behind_the_cache(scope, "state/revisions/r1.json", stored)
    _write(scope, "state/revisions/r2.json", {"html": "<main>Board</main>"})
    _write_behind_the_cache(scope, "state/revisions/r2.json", '{"html": NaN}')
    size = len(stored.encode())
    cache = _cache()
    files = cache.files(scope, SPACE, SHARED)

    retained = _retained_by(lambda: files.read_json("state/revisions/r1.json"))
    with pytest.raises(CorruptData):
        files.read_json("state/revisions/r2.json")
    filled = cache.cached_bytes()
    warm = files.read_json("state/revisions/r1.json")

    held: list[Any] = []
    decoded = _retained_by(lambda: held.append(json.loads(stored)))

    assert warm == revision
    assert size <= filled <= size + 2048  # the file's bytes, and one entry's bookkeeping
    assert decoded > 4 * filled, (decoded, filled)
    # Nearer the bytes than the decoded object: keeping it, alone or beside them, is not.
    assert retained < (filled + decoded) / 2, (retained, filled, decoded)
    assert cache.cached_bytes() == filled  # the hit added nothing; the refused file is not held
    with pytest.raises(CorruptData):
        files.read_json("state/revisions/r2.json")


@pytest.mark.parametrize(("mutation", "reads", "listings"), OWNER_MUTATIONS)
def test_an_owners_write_replaces_its_own_cached_entries_and_keeps_its_siblings(
    scope: LocalSpaceFiles, tmp_path: Path, mutation: str, reads: dict, listings: dict
) -> None:
    # Another scope of the space (a viewer's) and other spaces hold the same path with values
    # of their own: none shares the owner's entries, before or after its write. One of them is a
    # volume store's, over the Files API, which gives no raw bytes: it is read through, uncached.
    _write(scope, "data/cards/one.json", {"title": "One"})
    _write(scope, "data/cards/two.json", {"title": "Two", "tags": {"color": "red"}})
    cache = _cache()
    files = cache.files(scope, SPACE, SHARED)
    volume, files_api, _ = make_volume_space_store()
    volume_space = volume.create("alice@example.com", "Board").id
    stores: dict[str, SpaceFiles] = {"volume": volume.space_files(volume_space)}
    for name in ("viewer", "second-space"):
        (tmp_path / name).mkdir()
        stores[name] = LocalSpaceFiles(tmp_path / name, tmp_path / "tmp")
    neighbours = {}
    for name, space_id, cache_scope in (
        ("viewer", SPACE, "viewer:key-of-bob"),
        ("second-space", "b" * 32, SHARED),
        ("volume", volume_space, SHARED),
    ):
        _write(stores[name], "data/cards/one.json", {"owner": name})
        neighbours[name] = cache.files(stores[name], space_id, cache_scope)
        assert neighbours[name].read_json("data/cards/one.json") == {"owner": name}
    files.read_json("data/cards/one.json")
    # A caller changing what a cached read answered, deep inside it, changes no later answer.
    files.read_json("data/cards/two.json")  # now cached
    files.read_json("data/cards/two.json")["tags"]["color"] = "changed by caller"
    assert files.read_json("data/cards/two.json") == {"title": "Two", "tags": {"color": "red"}}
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
    for name, neighbour in neighbours.items():
        assert neighbour.read_json("data/cards/one.json") == {"owner": name}
    _write_behind_the_cache(stores["viewer"], "data/cards/one.json", {"owner": "rewritten"})
    (stored,) = [path for path in files_api.tree() if path.endswith("/data/cards/one.json")]
    files_api.write_raw(stored, json.dumps({"owner": "rewritten"}).encode())
    assert neighbours["viewer"].read_json("data/cards/one.json") == {"owner": "viewer"}  # cached
    assert neighbours["volume"].read_json("data/cards/one.json") == {"owner": "rewritten"}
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
        if hold.armed and wanted(posix_path(target)):
            hold.pause(posix_path(target))
        return result

    monkeypatch.setattr(os, "link", link)
    return hold


def _hold_scandir(monkeypatch: pytest.MonkeyPatch, wanted: Callable[[str], bool]) -> _Hold:
    """Hold the first directory scan that matches, after the real scan has read the entries."""
    hold = _Hold()
    real_scandir = os.scandir

    def scandir(path="."):  # type: ignore[no-untyped-def]
        if hold.armed and wanted(posix_path(path)):
            with real_scandir(path) as entries:
                snapshot = list(entries)
            hold.pause(posix_path(path))
            return _Snapshot(snapshot)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return hold


def _hold_missing_open(monkeypatch: pytest.MonkeyPatch, wanted: Callable[[str], bool]) -> _Hold:
    """Hold a read of a file that is missing, after the store has reported it missing."""
    hold = _Hold()
    real_open = io.open

    def opened(file, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
        if hold.armed and "b" in mode and wanted(posix_path(file)):
            try:
                return real_open(file, mode, *args, **kwargs)
            except FileNotFoundError:
                hold.pause(posix_path(file))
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
    try:
        assert hold.reached.wait(10)
        # The reader holds ["one.json"]; the owner's write invalidates before the reader fills.
        files.create_json("data/cards/two.json", {"title": "Next"})
    finally:
        hold.release.set()
        reader.join(10)

    assert not reader.is_alive()
    assert answers == [["one.json"]]  # what the slow listing read, before the write
    assert files.list_paths("data/cards") == ["one.json", "two.json"]


def test_epochs_are_not_kept_for_spaces_that_hold_nothing() -> None:
    # Drops and invalidations of spaces the cache holds nothing for leave nothing behind. One
    # epoch kept per space retains about 130 bytes each; this bound allows 16.
    cache = _cache()

    def churn(first: int) -> None:
        for number in range(first, first + 1000):
            space = f"{number:032x}"
            cache.drop_space(space)
            cache.invalidate(space, "shared", "data/cards", "one.json")
            cache.drop_subtree(space, "shared", "data/cards")

    churn(0)  # whatever the cache sets up once
    retained = _retained_by(lambda: churn(1000))

    assert cache.holds_or_filling(f"{1000:032x}") is False
    assert retained < 1000 * 16, retained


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
    if drop != "drop_space":

        class ProbedPath(str):
            def __del__(self) -> None:
                _ProbesTheLockWhenFreed()

        cache.drop_subtree(SPACE, SHARED, ProbedPath("data/removed"))
        assert not lock_free_while_freed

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
    assert lock_free_while_freed == ([True] if drop == "drop_space" else [True, True])
    assert cache.get(key) is not _MISS
    _write_behind_the_cache(scope, "data/cards/a.json", {"name": "A"})
    _write_behind_the_cache(scope, "data/cards/b.json", {"name": "B"})
    assert files.read_json("data/cards/a.json") == {"name": "A"}  # nothing survived the drop
    survived = {"name": "b"} if drop == "drop_space" else {"name": "B"}
    assert other.read_json("data/cards/b.json") == survived


def test_reset_yields_during_scoped_drop_reclamation(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.stores.space_store import cache as cache_module

    cache = _cache()
    freed = 0
    progress: list[int] = []

    class CountedPath(str):
        def __del__(self) -> None:
            nonlocal freed
            freed += 1

    # Enough records across spaces to span a release batch, without overflowing a space.
    count = cache_module._RELEASE_CHUNK + 1
    for index in range(count):
        space = f"{index // cache_module._MAX_SCOPED_DROPS:032x}"
        with cache.filling(space):
            cache.put_document((space, SHARED, "data", "f", "a.json"), {}, cache.begin_fill(space))
            cache.drop_subtree(space, SHARED, CountedPath(f"removed/{index}"))
    assert freed == 0
    monkeypatch.setattr(
        cache_module,
        "time",
        SimpleNamespace(
            sleep=lambda _: progress.append(freed), monotonic=cache_module.time.monotonic
        ),
    )
    cache.drop_all()
    assert freed == count
    assert any(0 < completed < count for completed in progress)


def test_a_whole_space_drop_of_a_large_space_never_serves_an_entry_it_has_not_yet_evicted(
    scope: LocalSpaceFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Eviction runs a chunk per lock hold. Between chunks, an entry from before the drop is a
    # miss, and one filled after the drop is served and kept.
    from omnigent.stores.space_store import cache as cache_module

    cache = _cache()
    old_keys = [
        (SPACE, SHARED, "data/cards", "f", f"{index}.json")
        for index in range(cache_module._RELEASE_CHUNK + 2)
    ]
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

    monkeypatch.setattr(
        cache_module,
        "time",
        SimpleNamespace(sleep=between_chunks, monotonic=cache_module.time.monotonic),
    )
    cache.drop_space(SPACE)

    assert seen_between_chunks and all(seen == (True, True) for seen in seen_between_chunks)
    assert not any(old_key in cache._entries for old_key in old_keys)
    assert json.loads(cache.get(fresh)) == {"old": False}  # type: ignore[arg-type]
    assert not cache._space_drops  # the drop's marker is gone once its entries are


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


def test_a_read_inside_a_store_lock_goes_to_the_store_through_any_wrapper(
    scope: LocalSpaceFiles,
) -> None:
    # A lock holder must see the latest writes: inside a store lock a read or a listing goes to
    # the store, through whichever wrapper of the space makes it (each service call wraps the
    # files afresh), while the cache still holds the older answers outside it.
    _write(scope, "data/cards/b.json", {"name": "B"})
    scope.mkdirs("data/notes")
    cache = _cache()
    files = cache.files(scope, SPACE, SHARED)
    assert files.read_json("data/cards/b.json") == {"name": "B"}
    assert files.list_paths("data/notes") == []
    _write_behind_the_cache(scope, "data/cards/b.json", {"name": "b"})
    _write(scope, "data/notes/late.json", {"title": "Late"})  # behind the cache too
    another = cache.files(scope, SPACE, SHARED)

    with files.exclusive("records"):
        held = another.read_json("data/cards/b.json")
        held_listing = another.list_paths("data/notes")

    assert held == {"name": "b"}
    assert held_listing == ["late.json"]
    assert files.read_json("data/cards/b.json") == {"name": "B"}  # outside it, the cached answer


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
    retained = cache.cached_bytes()

    cache.drop_subtree(SPACE, SHARED, "cards/7")

    # The drop removed nothing from memory yet: it recorded one generation, charged as one small
    # record whatever the number of entries it covers.
    assert 0 < cache.cached_bytes() - retained < 1024
    # A covered entry is a miss, and the lookup is what frees it.
    for key in covered:
        assert cache.get(key) is _MISS
    assert cache.cached_bytes() < retained
    # Entries outside the path, including one whose name only starts with it, are still served.
    assert cache.get((SPACE, SHARED, "cards/8", "f", "record.json")) == held
    assert cache.get((SPACE, SHARED, "cards/70", "f", "record.json")) == held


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
        if armed["on"] and "b" in mode and posix_path(file).endswith(file_name):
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
