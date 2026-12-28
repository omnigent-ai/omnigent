"""DatabricksVolumeSpaceStore: volume and coordination mechanics."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

import omnigent.stores.space_store.databricks_volume as volume_module
from omnigent.stores.space_store import (
    Busy,
    CapacityExceeded,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    SpaceStore,
)
from omnigent.stores.space_store.databricks_volume import AdvisoryLocks
from tests.stores.fake_databricks_files import (
    VOLUME_ROOT,
    VOLUME_URI,
    FakeDatabricksFiles,
    FakeWorkspaceClient,
    InProcessLocks,
    make_volume_space_store,
)

ALICE = "alice@example.com"


@pytest.fixture(autouse=True)
def _real_locks_on_postgres(request: pytest.FixtureRequest):  # type: ignore[no-untyped-def]
    """On the PostgreSQL lane, every store this module's helpers make takes
    real advisory locks; the in-process double runs everywhere else."""
    from tests.stores import fake_databricks_files as fake_module

    if "coordination" in request.fixturenames:
        yield  # The case chooses its own coordination.
        return
    import sqlalchemy

    # The worker's database decides it, so the default SQLite lane sets up nothing.
    worker_uri = request.getfixturevalue("_worker_db_uri")
    if not worker_uri or sqlalchemy.engine.make_url(worker_uri).get_backend_name() != "postgresql":
        yield
        return
    fake_module.LOCK_DATABASE[:] = [worker_uri]
    try:
        yield
    finally:
        fake_module.LOCK_DATABASE.clear()
        while fake_module.LOCK_ENGINES:
            fake_module.LOCK_ENGINES.pop().dispose()


# Workers this test started, with the gates that release them.
_WORKERS: list[tuple[threading.Thread, tuple[threading.Event, ...]]] = []


def _start(target: Callable[[], object], *gates: threading.Event) -> threading.Thread:
    """Start a worker that teardown releases through *gates* and joins, so a
    failed assertion never leaves it parked or running into the next test."""
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    _WORKERS.append((thread, gates))
    return thread


def _volume_store(**options: Any) -> volume_module.DatabricksVolumeSpaceStore:
    """A volume store that teardown closes."""
    from tests.stores import fake_databricks_files as fake_module

    store = volume_module.DatabricksVolumeSpaceStore(VOLUME_URI, **options)
    fake_module.OPEN_STORES.append(store)
    return store


@pytest.fixture(autouse=True)
def _released_at_teardown():  # type: ignore[no-untyped-def]
    """Release and join every worker the test started; the stores' conftest
    then closes every store it made."""
    yield
    workers, _WORKERS[:] = list(_WORKERS), []
    for _, gates in workers:
        for gate in gates:
            gate.set()
    for thread, _ in workers:
        thread.join(10)


def _space_with_files(store: SpaceStore, count: int) -> str:
    space = store.create(ALICE, "Board")
    files = store.space_files(space.id)
    files.mkdirs("data")
    for number in range(count):
        files.create_json(f"data/{number:02d}.json", {"n": number})
    return space.id


def _holder(
    store: volume_module.DatabricksVolumeSpaceStore, scope: str, segments: tuple[str, ...]
) -> tuple[threading.Event, threading.Thread]:
    """Another request removing *segments*' tree, holding its locks until released."""
    arrived, release = threading.Event(), threading.Event()

    def hold() -> None:
        with store._hold_exclusive_dir(scope, segments, query_name="file_delete") as held:
            assert held
            arrived.set()
            release.wait(10)

    thread = _start(hold, release)
    assert arrived.wait(10)
    return release, thread


# ── Construction ───────────────────────────────────────────


def _real_lock_stores(db_uri: str, *, count: int = 1, maintain: bool = True):  # type: ignore[no-untyped-def]
    """Stores over real advisory locks, one Files API fake shared; the
    caller disposes the returned engine. Skips without Postgres."""
    from tests.stores.fake_databricks_files import FakeDatabricksFiles, FakeWorkspaceClient

    engine = _postgres_engine(db_uri)
    files = FakeDatabricksFiles()
    stores = [
        _volume_store(
            engine=engine,
            workspace_client=FakeWorkspaceClient(files),
            maintain=maintain,
        )
        for _ in range(count)
    ]
    return (stores, files, engine) if count > 1 else (stores[0], files, engine)


def test_construction_touches_no_storage() -> None:
    from sqlalchemy import create_engine

    from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore

    # No coordination, or a non-PostgreSQL one, is refused at construction:
    # the store coordinates through PostgreSQL advisory locks.
    with pytest.raises(ValueError, match="database or lock coordinator"):
        DatabricksVolumeSpaceStore("dbfs:/Volumes/test/main/spaces")
    with pytest.raises(ValueError, match="PostgreSQL advisory locks"):
        _volume_store(engine=create_engine("sqlite:///:memory:"))
    with pytest.raises(ValueError, match="PostgreSQL advisory locks"):
        DatabricksVolumeSpaceStore("dbfs:/Volumes/test/main/spaces", db_uri="sqlite:///:memory:")
    _, files, _ = make_volume_space_store(maintain=True)
    assert files.calls == []
    # Constructed without maintenance: no call until something is written,
    # and a deletion notes its cleanup but drains nothing.
    store, quiet_files, _ = make_volume_space_store(maintain=False)
    assert quiet_files.calls == []
    kept = store.user_files("alice@example.com")
    kept.mkdirs("shelf/pins")
    kept.create_json("shelf/pins/all.json", {"items": []})
    store.delete_user_files("alice@example.com")
    written = [path for path in quiet_files.tree() if path.endswith("all.json")]
    assert written, "the scope's files must still be there, undrained"
    # A store handed a database URI builds its engine on the first lock
    # operation: construction connects to neither storage nor database.
    quiet = FakeDatabricksFiles()
    db_store = _volume_store(
        db_uri="postgresql+psycopg://user:pass@example.invalid/omnigent",
        workspace_client=FakeWorkspaceClient(quiet),
        maintain=False,
    )
    assert quiet.calls == []
    assert db_store._engine is None and db_store._coordinator is None


def test_close_stops_the_wave_threads_and_a_later_call_starts_them_again() -> None:
    store, _, _ = make_volume_space_store(maintain=False)
    first, second = store.create(ALICE, "Board"), store.create(ALICE, "Report")
    assert store.get_many([first.id, second.id]).keys() == {first.id, second.id}
    executor = store._executor
    assert executor is not None
    store.close()
    assert store._executor is None and executor._shutdown
    assert store.get_many([first.id, second.id]).keys() == {first.id, second.id}
    store.close()


def test_close_releases_the_lock_pool_it_built_and_leaves_a_passed_one_open(db_uri: str) -> None:
    given = _postgres_engine(db_uri)
    try:
        # The store builds its own pool from the database URI; closing it
        # closes that pool's connections.
        own = _volume_store(
            db_uri=db_uri,
            workspace_client=FakeWorkspaceClient(FakeDatabricksFiles()),
            maintain=False,
        )
        own.create(ALICE, "Board")
        assert own._engine is not None
        pool = own._engine.pool
        assert pool.checkedin() >= 1, "a lock session ran and returned its connection"
        own.close()
        assert pool.checkedin() == 0 and own._engine is None

        # A pool the caller passed in keeps its connections and still serves.
        borrowed = _volume_store(
            engine=given,
            workspace_client=FakeWorkspaceClient(FakeDatabricksFiles()),
            maintain=False,
        )
        borrowed.create(ALICE, "Board")
        idle = given.pool.checkedin()
        assert idle >= 1
        borrowed.close()
        assert given.pool.checkedin() == idle and borrowed._engine is given
        with given.connect() as connection:
            assert connection.exec_driver_sql("select 1").scalar() == 1
    finally:
        given.dispose()


# ── Files API collisions ───────────────────────────────────


@pytest.mark.parametrize("fault", ["lost", "persisted", "collision", "lost-then-unreported"])
def test_an_sdk_logger_failure_is_answered_by_the_file_it_left(fault: str) -> None:
    # Some SDK versions raise a TypeError from the request logger around an
    # upload; what the path holds afterwards decides the answer. A lost upload
    # is retried; one the store kept is this upload's own success; a collision
    # met at the SDK boundary (the pre-existence probe missed) is a Conflict;
    # a retry that stores the file and then times out is settled the same way.
    store, files_api, _ = make_volume_space_store(upload_conflict_raises=TypeError)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    if fault == "collision":
        handle.create_json("data/x.json", {"n": 1})
        files_api.missed_probes.append("/data/x.json")
        with pytest.raises(Conflict):
            handle.create_json("data/x.json", {"n": 2})
        assert handle.read_json("data/x.json") == {"n": 1}, "the winner's file stands"
        assert files_api.missed_probes == [], "the probe missed"
        return
    if fault == "lost":
        files_api.lost_uploads = 1
    elif fault == "persisted":
        files_api.unreported_uploads = 1
    else:
        files_api.lost_uploads = files_api.unreported_uploads = 1
        files_api.unreported_error = TimeoutError("the retry's response was lost")
    handle.create_json("data/x.json", {"n": 2})
    assert handle.read_json("data/x.json") == {"n": 2}
    assert files_api.lost_uploads == files_api.unreported_uploads == 0, "the fault fired"


def test_a_file_and_a_directory_cannot_be_created_at_one_path_together(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both kinds of creation take the target's key exclusively, so a file
    # and a directory at one logical path serialize: whichever commits first
    # decides the path's kind, and the other is refused — never both.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    store, files, engine = _real_lock_stores(db_uri, maintain=False)
    try:
        space = store.create(ALICE, "Board")
        handle = store.space_files(space.id)
        handle.mkdirs("docs")
        arrived, resume = threading.Event(), threading.Event()
        real_upload = files.upload
        target_path = f"{VOLUME_ROOT}/spaces/{space.id}/files/docs/item"

        def gated_upload(file_path: str, contents: object, *, overwrite: bool = False) -> None:
            if file_path == target_path:
                arrived.set()  # The existence checks passed; the upload is held.
                resume.wait(10)
            real_upload(file_path, contents, overwrite=overwrite)

        files.upload = gated_upload

        def creator() -> None:
            handle.create_json("docs/item", {"kind": "file"})

        thread = _start(creator, resume)
        assert arrived.wait(10)
        with pytest.raises(Busy, match="busy"):
            handle.mkdirs("docs/item")
        resume.set()
        thread.join(10)
        files.upload = real_upload
        assert handle.list_paths("docs") == ["item"]
        with pytest.raises(InvalidInput, match="in the way"):
            handle.mkdirs("docs/item")
    finally:
        engine.dispose()


def test_listings_come_back_name_sorted() -> None:
    # The Files API lists files before directories, neither group by name.
    # The entries consumed per call equal the directory's physical entries:
    # every provider entry is read to sort the answer, and the pointer
    # probes are one per distinct entry name (not per historical deletion).
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    handle.create_json("data/m.json", {})
    handle.create_json("data/a.json", {})
    handle.mkdirs("data/zdir")
    handle.create_json("data/b.json", {})
    files.reset_calls()
    assert handle.list_paths("data") == ["a.json", "b.json", "m.json", "zdir"]
    assert files.listed_entries == 4  # the physical entries, nothing hidden
    # After an unrelated deletion the scope has a pointer tree, so the
    # listing resolves from pointers; the optimistic content read stands
    # when resolution picks the same directory — one content listing, not
    # two, and the entries consumed still match the physical directory.
    handle.mkdirs("gone")
    handle.delete_tree("gone")
    files.reset_calls()
    assert handle.list_paths("data") == ["a.json", "b.json", "m.json", "zdir"]
    content_lists = [
        call for call in files.calls if call.startswith("list:") and call.endswith("/files/data")
    ]
    assert len(content_lists) == 1
    assert files.listed_entries == 4
    files.reset_calls()
    page, more = handle.list_page("data", after="a.json", limit=2)
    assert page == ["b.json", "m.json"] and more
    # A page reads the whole physical directory (the provider is unsorted),
    # the same cost as list_paths; the pointer probes stay one per name.
    assert files.listed_entries == 4


# ── Races, placed with the fake's call gates ──────────────


def test_a_rename_racing_a_delete_cannot_resurrect_the_space(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The rename holds the scope's shared lock from before its read to after
    # its write, so a delete in between answers busy instead of sliding in.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    store, files_api, engine = _real_lock_stores(db_uri, maintain=False)
    try:
        space = store.create(ALICE, "Board")
        arrived, resume = files_api.gate_calls(f"spaces/{space.id}/space.json")
        gated_once = {"seen": False}

        def first_reader_only(path: str) -> None:
            for substring, gate_arrived, gate_resume in list(files_api._gates):
                if substring in path and not gated_once["seen"]:
                    gated_once["seen"] = True
                    files_api._gates.remove((substring, gate_arrived, gate_resume))
                    gate_arrived.set()
                    gate_resume.wait(10)

        files_api._gated = first_reader_only  # type: ignore[method-assign]
        renamed: dict[str, object] = {}

        def renamer() -> None:
            renamed["result"] = store.rename(space.id, "Back")

        thread = _start(renamer, resume)
        assert arrived.wait(10)
        with pytest.raises(Busy, match="busy"):
            store.delete(space.id)
        resume.set()
        thread.join(10)
        assert renamed["result"] is not None
        # The delete that waited out goes on to remove the renamed space.
        assert store.delete(space.id) is True
        _drain_all(store)
        assert store.get(space.id) is None
    finally:
        engine.dispose()


def test_a_page_racing_a_create_keeps_the_new_spaces_marker(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A create between its marker and its metadata must not have its marker
    # repaired away, or its owner would never see the new space — not even
    # when the create is slow past the marker grace period: the create holds
    # the owner lock across its whole publication, and a page's repair takes
    # that lock and rechecks the metadata first. Age is only the trigger.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.5)
    store, files_api, engine = _real_lock_stores(db_uri, maintain=False)
    try:
        existing = store.create(ALICE, "Existing")
        arrived, resume = files_api.gate_calls("files")
        gated_once = {"seen": False}

        def first_creator_only(path: str) -> None:
            for substring, gate_arrived, gate_resume in list(files_api._gates):
                if substring in path and not gated_once["seen"] and path.endswith("/files"):
                    gated_once["seen"] = True
                    files_api._gates.remove((substring, gate_arrived, gate_resume))
                    gate_arrived.set()
                    gate_resume.wait(10)

        files_api._gated = first_creator_only  # type: ignore[method-assign]
        created: dict[str, object] = {}

        def creator() -> None:
            created["space"] = store.create(ALICE, "New")

        thread = _start(creator, resume)
        assert arrived.wait(10)
        # Age the paused create's marker far past the grace, so the page must
        # take the owner lock and recheck rather than skip a young marker.
        paused = [
            entry
            for path, entry in files_api.tree().items()
            if "/owners/" in path
            and not entry.is_directory
            and volume_module._valid_space_id(path.rsplit("/", 1)[-1])
            and not path.endswith(f"/{existing.id}")
        ]
        assert len(paused) == 1, "the paused create's marker"
        paused[0].last_modified_ms = 1
        assert [space.name for space in store.list_owned_page(ALICE, limit=10)[0]] == ["Existing"]
        resume.set()
        thread.join(10)
        space = created["space"]
        assert store.get(space.id) is not None
        # Owner pages order by marker name, not creation.
        names = sorted(entry.name for entry in store.list_owned_page(ALICE, limit=10)[0])
        assert names == ["Existing", "New"]
    finally:
        engine.dispose()


def test_a_page_of_owned_spaces_lists_at_most_two_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The head names where the owner's marker segments start and end, so a
    # page lists only the segments it reads — at most two — and a page over
    # emptied segments comes back short and still continues.
    monkeypatch.setattr(volume_module, "_OWNER_SEGMENT_SIZE", 3)
    store, files, _ = make_volume_space_store(maintain=False)
    made = [store.create(ALICE, f"Board {n}").id for n in range(10)]
    owner_dir = f"{VOLUME_ROOT}/{store._owner_dir(ALICE, None)}"

    def segment_listings() -> list[str]:
        return [
            call.rsplit("/", 1)[-1]
            for call in files.calls
            if call.startswith(f"list:{owner_dir}/s")
        ]

    def children() -> list[str]:
        return sorted(
            path.rsplit("/", 1)[-1]
            for path in files.tree()
            if path.startswith(f"{owner_dir}/") and "/" not in path[len(owner_dir) + 1 :]
        )

    assert children() == ["head.json", "s00000000", "s00000001", "s00000002", "s00000003"]
    files.reset_calls()
    page, cursor = store.list_owned_page(ALICE, limit=2)
    assert segment_listings() == ["s00000000"] and len(page) == 2 and cursor
    for space_id in made[3:9]:
        store.delete(space_id)
    files.reset_calls()
    page, cursor = store.list_owned_page(ALICE, limit=2, after=cursor)
    assert len(segment_listings()) <= 2 and cursor is not None
    seen = []
    cursor = None
    for _ in range(20):
        page, cursor = store.list_owned_page(ALICE, limit=2, after=cursor)
        seen.extend(space.id for space in page)
        if cursor is None:
            break
    else:
        raise AssertionError("the owner pages never ended")
    assert sorted(seen) == sorted([*made[:3], made[9]])
    # The emptied segments are gone, so later pages don't list them again.
    assert children() == ["head.json", "s00000000", "s00000003"]


def test_retiring_a_first_segment_probes_a_bounded_number_of_missing_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first segment stays while many after it fill and empty; when it
    # finally empties, one request skips at most _HEAD_PROBES_PER_CALL
    # missing segments and records how far it got, and pages carry on.
    monkeypatch.setattr(volume_module, "_OWNER_SEGMENT_SIZE", 1)
    store, files, _ = make_volume_space_store(maintain=False)
    first = store.create(ALICE, "First").id
    passing = [store.create(ALICE, f"Passing {n}").id for n in range(30)]
    kept = store.create(ALICE, "Kept").id
    for space_id in passing:
        store.delete(space_id)
    owner_dir = store._owner_dir(ALICE, None)
    prefix = f"get_directory_metadata:{VOLUME_ROOT}/{owner_dir}/s"

    def probes() -> int:
        return sum(1 for call in files.calls if call.startswith(prefix))

    files.reset_calls()
    store.delete(first)
    assert probes() <= volume_module._HEAD_PROBES_PER_CALL
    first_after, last, _ = store._read_head(owner_dir)
    assert 0 < first_after < last
    seen: list[str] = []
    most = 0
    cursor = None
    for _ in range(50):
        files.reset_calls()
        page, cursor = store.list_owned_page(ALICE, limit=10, after=cursor)
        most = max(most, probes())
        seen.extend(space.id for space in page)
        if cursor is None:
            break
    else:
        raise AssertionError("the owner pages never ended")
    assert seen == [kept]
    assert most <= volume_module._HEAD_PROBES_PER_CALL


def test_an_empty_owner_listing_never_waits_behind_the_owner_index(coordination: dict) -> None:
    # The newest segment is never retired — nothing can follow it — so an
    # empty owner page must not take the owner index at all: a GET answers
    # at once while a create holds the lock, not with a busy error.
    store, _ = _store_on(coordination, maintain=False)
    space = store.create(ALICE, "Board")
    assert store.delete(space.id) is True
    _drain_all(store)
    assert store.list_owned_page(ALICE, limit=10) == ([], None)

    owner_dir = store._owner_dir(ALICE, None)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with store._name_lock(owner_dir, "index", query_name="hold", timeout_s=10):
            held.set()
            release.wait(10)

    thread = _start(holder, release)
    assert held.wait(10)
    try:
        # The emptied segment is the newest one: the page skips its
        # retirement instead of waiting for the lock.
        assert store.list_owned_page(ALICE, limit=10) == ([], None)
    finally:
        release.set()
        thread.join(10)
    assert store.owns_any(ALICE) is False


def test_a_delete_that_fails_keeps_the_space_and_drops_its_intent() -> None:
    # The cleanup note (the intent) is recorded inside the lock, before the
    # metadata delete commits it; a Files API failure at the commit leaves the
    # space standing, and the drain drops the intent because the metadata
    # still exists. The faults are the volume's, injected at the SDK boundary.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    metadata_path = store._join("spaces", space.id, "space.json")
    real_delete = files.delete

    def refusing_delete(file_path: str) -> None:
        if file_path == metadata_path:
            raise RuntimeError("the volume refused the delete")
        real_delete(file_path)

    files.delete = refusing_delete
    with pytest.raises(RuntimeError):
        store.delete(space.id)
    files.delete = real_delete
    assert store.get(space.id) is not None
    # The intent note stands until the drain drops it: the metadata exists.
    assert [path for path in files.tree() if "/.trash/" in path]
    _drain_all(store)
    assert store.get(space.id) is not None
    assert not [path for path in files.tree() if "/.trash/" in path]
    assert any(path.endswith("space.json") for path in files.tree())

    # A failure to record the intent itself fails the delete before it
    # commits: the delete is not acknowledged, and the space's files stay
    # live, because nothing would ever clean up a tree no note names.
    handle = store.space_files(space.id)
    handle.mkdirs("docs")
    handle.create_json("docs/a.json", {"n": 1})
    real_upload = files.upload

    def refusing_note(file_path: str, contents: object, *, overwrite: bool = False) -> None:
        if "/.trash/" in file_path:
            raise RuntimeError("the volume refused the cleanup note")
        return real_upload(file_path, contents, overwrite=overwrite)

    files.upload = refusing_note
    with pytest.raises(RuntimeError):
        store.delete(space.id)
    with pytest.raises(RuntimeError):
        handle.delete_tree("docs")
    files.upload = real_upload
    assert store.get(space.id) is not None
    assert handle.read_json("docs/a.json") == {"n": 1}
    assert not [path for path in files.tree() if "/.trash/" in path]


def test_drain_notes_are_held_one_instance_at_a_time(db_uri: str) -> None:
    # Replicas share the volume; a note one holds is skipped, not raced.
    (store, other), _files, engine = _real_lock_stores(db_uri, count=2, maintain=False)
    try:
        space_id = _space_with_files(store, 2)
        assert store.delete(space_id) is True
        notes = [name for name, _, _ in store._list_directory(store._join(".trash"))]

        held = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with other._name_lock(
                ".trash", f"note/{notes[0]}", query_name="drain_trash_note", timeout_s=0
            ) as got:
                assert got
                held.set()
                release.wait(10)

        thread = _start(holder, release)
        assert held.wait(10)
        # The other store's step leaves the held note's files entirely alone:
        # the note stands and so does every byte of the content it covers.
        left = list(store._list_directory(store._join(".trash")))
        before_tree = dict(_files.tree())
        other._drain_step()
        assert sorted(
            name for name, _, _ in store._list_directory(store._join(".trash"))
        ) == sorted(name for name, _, _ in left)
        assert _files.tree() == before_tree, "the held note's content is untouched"
        # Released, the note drains: the retired content and the note go.
        release.set()
        thread.join(10)
        _drain_all(store)
        assert not [name for name, _, _ in store._list_directory(store._join(".trash"))]
        assert not [
            path
            for path in _files.tree()
            if f"/spaces/{space_id}/" in path and "/.trash/" not in path
        ]
    finally:
        engine.dispose()


def test_incomplete_notes_do_not_starve_a_later_small_one() -> None:
    # Eight pending notes whose trees exceed one step's shared budget still
    # leave a later small note room in the same step.
    store, files, _ = make_volume_space_store(maintain=False)
    owner = store.create(ALICE, "Boards")
    small = store.create(ALICE, "Small")
    for number in range(8):
        handle = store.space_files(store.create(ALICE, f"Wide {number}").id)
        handle.mkdirs("data")
        for entry in range(6):
            handle.create_json(f"data/{entry:02d}.json", {"n": entry})
    light = store.space_files(small.id)
    light.mkdirs("data")
    light.create_json("data/one.json", {"n": 1})
    for space_id in [s.id for s in store.iter_owned(ALICE) if s.id not in (owner.id, small.id)]:
        assert store.delete(space_id) is True
    assert store.delete(small.id) is True

    # Bounded progress for the small note: each wide tree now costs one
    # more removal than its files alone (its directories are budgeted too),
    # so the wide notes take two steps and the third reaches the small
    # one and finishes it — its own share is larger than its tree.
    assert store._drain_step()
    assert [path for path in files.tree() if f"/spaces/{small.id}/" in path]
    assert store._drain_step()
    assert store._drain_step()
    assert not [path for path in files.tree() if f"/spaces/{small.id}/" in path]
    steps = 3
    while store._drain_step():
        steps += 1
        assert steps < 100
    assert not [path for path in files.tree() if "/.trash/" in path]


def test_a_resurrected_user_scope_keeps_its_new_files_through_the_drain() -> None:
    # Generations fence the drain: a resurrected scope's writes go to the new
    # generation, and the drain of the old one can never address them — not
    # even a replacement of the same logical path the doomed tree held.
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.user_files(ALICE)
    handle.mkdirs("shelf/pins")
    handle.create_json("shelf/pins/all.json", {"items": ["old"]})
    doomed = f"{VOLUME_ROOT}/users/{store._user_dir_name(ALICE, None)}"

    store.delete_user_files(ALICE)
    with pytest.raises(NotFound):
        handle.list_paths("shelf")

    # The drain's selection step — a listing of the doomed record directory —
    # runs while the scope is reborn and the same path replaced.
    listing = store._list_directory(f"{doomed}/shelf/pins")
    assert any(name == "all.json" for name, _, _ in listing)
    handle.mkdirs("shelf/pins")
    handle.create_json("shelf/pins/all.json", {"items": ["new"]})
    handle.create_json("shelf/pins/other.json", {"items": [1]})
    assert handle.read_json("shelf/pins/all.json") == {"items": ["new"]}

    _drain_all(store)
    # The new generation's files survive; nothing of the doomed scope does.
    assert handle.read_json("shelf/pins/all.json") == {"items": ["new"]}
    assert handle.read_json("shelf/pins/other.json") == {"items": [1]}
    assert doomed not in files.tree()
    assert not [path for path in files.tree() if path.startswith(f"{doomed}/")]

    # A second deletion of the resurrected scope: its note names the
    # generation-one root, and it commits and drains the same way.
    store.delete_user_files(ALICE)
    with pytest.raises(NotFound):
        handle.list_paths("shelf")
    handle.mkdirs("shelf")
    handle.create_json("shelf/after.json", {"items": ["third"]})
    assert handle.read_json("shelf/after.json") == {"items": ["third"]}
    _drain_all(store)
    assert not [
        path
        for path, entry in files.tree().items()
        if "/.trash/" in path and not entry.is_directory
    ], "every note drained"
    retired = f"{doomed}.g1"
    assert not [path for path in files.tree() if path == retired or path.startswith(f"{retired}/")]
    assert handle.read_json("shelf/after.json") == {"items": ["third"]}


# ── exclusive() and busy writers ───────────────────────────


def test_a_writer_locked_out_of_a_deleting_directory_answers_busy(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Writers and deletions take the directory's key and answer busy when
    # another deletion holds it; reads hold no locks, so they answer from the
    # tree while the deletion is in flight. A lock left untaken fails the
    # caller's answer for every deletion scope — directory, whole space and
    # user scope — never reporting done work.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    store, _, engine = _real_lock_stores(db_uri, maintain=False)
    try:
        space = store.create(ALICE, "Board")
        handle = store.space_files(space.id)
        handle.mkdirs("data")
        handle.create_json("data/x.json", {"n": 1})
        release, thread = _holder(store, handle._scope, ("data",))

        with pytest.raises(Busy, match="busy"):
            handle.create_json("data/y.json", {"n": 2})
        with pytest.raises(Busy, match="busy"):
            handle.delete_tree("data")
        assert handle.read_json("data/x.json") == {"n": 1}
        assert handle.list_paths("data") == ["x.json"]
        release.set()
        thread.join(10)
        handle.create_json("data/y.json", {"n": 2})
        assert handle.read_json("data/y.json") == {"n": 2}

        # The scope root's key is what a space deletion takes.
        release, thread = _holder(store, handle._scope, ())
        with pytest.raises(Busy, match="busy"):
            store.delete(space.id)
        assert store.get(space.id) is not None
        release.set()
        thread.join(10)
        user = store.user_files(ALICE)
        user.mkdirs("shelf")
        user.create_json("shelf/pins.json", {"items": []})
        release, thread = _holder(store, user._scope, ())
        with pytest.raises(Busy, match="busy"):
            store.delete_user_files(ALICE)
        release.set()
        thread.join(10)
        # Nothing was deleted while the lock was out.
        assert user.read_json("shelf/pins.json") == {"items": []}
    finally:
        engine.dispose()


def test_delete_tree_holds_its_lock_session_for_its_commit_only(db_uri: str) -> None:
    # A deletion is O(1): the session it opens closes when the pointer commit
    # lands, and no drain ever runs under it — the note drains later, fenced
    # by its generation. Real pool connections count the sessions.
    store, files, engine = _real_lock_stores(db_uri, maintain=False)
    try:
        handle = store.space_files(store.create(ALICE, "Board").id)
        handle.mkdirs("data/big")
        for number in range(20):
            handle.create_json(f"data/big/{number:03d}.json", {"n": number})

        # Count the pool's open connections: the deletion's session closes
        # when its commit lands, and the drain's own sessions open after.
        from sqlalchemy import event

        open_count = {"n": 0, "max": 0}

        @event.listens_for(engine, "checkout")
        def _out(conn, record, proxy):  # type: ignore[no-untyped-def]
            open_count["n"] += 1
            open_count["max"] = max(open_count["max"], open_count["n"])

        @event.listens_for(engine, "checkin")
        def _back(conn, record):  # type: ignore[no-untyped-def]
            open_count["n"] -= 1

        handle.delete_tree("data/big")
        assert open_count["n"] == 0, "the deletion's session closed with its commit"
        with pytest.raises(NotFound):
            handle.read_json("data/big/000.json")
        _drain_all(store)
        assert open_count["n"] == 0
        # The doomed generation's files are gone; the pointer record
        # survives by design, as the fence that keeps a re-created
        # directory in its own tree.
        assert not [
            path
            for path, entry in files.tree().items()
            if "/data/big" in path and not entry.is_directory and "/.p/" not in path
        ]
    finally:
        engine.dispose()


def _drain_all(store: volume_module.DatabricksVolumeSpaceStore) -> None:
    """Drain until no cleanup note is pending, bounded, over the store's own fake.

    A step can advance a frontier or settle a note without removing an entry,
    so completion is the empty queue, not a step that removed nothing.
    """
    from tests.stores.fake_databricks_files import SpaceStoreCase

    fake = store._client.files
    fake = getattr(fake, "_inner", fake)  # a pausing wrapper's own fake
    SpaceStoreCase(kind="volume", store=store, fake=fake).drain_to_completion()


def _kept_notes(files: FakeDatabricksFiles) -> set[str]:
    """The rejected cleanup notes moved out of the queue, by note name."""
    return {
        path.rsplit("/", 1)[-1]
        for path, entry in files.tree().items()
        if "/.trash-kept/" in path and not entry.is_directory
    }


@pytest.fixture(params=["in_process", "postgres"])
def coordination(request: pytest.FixtureRequest):  # type: ignore[no-untyped-def]
    """Store constructor arguments for a contention case: the in-process lock
    double, or real advisory locks when the Postgres test database is set."""
    if request.param == "in_process":
        yield {"lock_coordinator": InProcessLocks()}
        return
    worker_uri = request.getfixturevalue("_worker_db_uri")
    if not worker_uri:
        pytest.skip("advisory locks need the Postgres test database")
    engine = _postgres_engine(worker_uri)
    try:
        yield {"engine": engine}
    finally:
        engine.dispose()


def _store_on(
    coordination: dict, *, maintain: bool = True, files: FakeDatabricksFiles | None = None
) -> tuple[volume_module.DatabricksVolumeSpaceStore, FakeDatabricksFiles]:
    """A volume store over the fake Files API on *coordination*'s locks."""
    files = files if files is not None else FakeDatabricksFiles()
    store = _volume_store(
        workspace_client=FakeWorkspaceClient(files), maintain=maintain, **coordination
    )
    return store, files


def _postgres_engine(db_uri: str):  # type: ignore[no-untyped-def]
    import sqlalchemy

    if sqlalchemy.engine.make_url(db_uri).get_backend_name() != "postgresql":
        pytest.skip("advisory locks need the Postgres test database")
    # The store's own deployments hold one session per in-flight operation; the
    # engine the tests stand in for it needs as many connections.
    return sqlalchemy.create_engine(
        db_uri, pool_size=volume_module._LOCK_POOL_SIZE, max_overflow=0, pool_timeout=15
    )


def test_advisory_locks_exclude_and_release_on_a_real_postgres(db_uri: str) -> None:
    engine = _postgres_engine(db_uri)
    try:
        from omnigent.db.utils import make_named_managed_session_maker

        locks = AdvisoryLocks(
            make_named_managed_session_maker(engine, query_name_prefix="omnigent.test.space_store")
        )
        key = f"space-store-test-{time.time_ns()}"
        held = threading.Event()
        release = threading.Event()

        def holder() -> None:
            lease = locks.open_lease("lock")
            try:
                assert lease.acquire([(key, True)], timeout_s=10)
                held.set()
                release.wait(10)
            finally:
                lease.close()

        thread = _start(holder, release)
        assert held.wait(10)
        contender = locks.open_lease("lock")
        try:
            assert contender.acquire([(key, True)], timeout_s=0.2) is False
        finally:
            # A timed-out lock_timeout statement aborts the transaction, so a
            # failed lease is closed — exactly what the store does with it.
            contender.close()
        for exclusive in (True, False):
            # A zero timeout tries without waiting: Postgres's
            # lock_timeout=0 would mean no timeout at all, so this uses
            # pg_try_ instead and answers at once.
            contender = locks.open_lease("lock")
            try:
                started = time.monotonic()
                assert contender.acquire([(key, exclusive)], timeout_s=0) is False
                assert time.monotonic() - started < 1
            finally:
                contender.close()
        release.set()
        thread.join(10)
        # Released with the lease's end, and two shared holders coexist.
        lease = locks.open_lease("lock")
        try:
            assert lease.acquire([(key, False)], timeout_s=0.2)
            both = threading.Barrier(2, timeout=10)

            def reader() -> None:
                shared = locks.open_lease("lock")
                try:
                    assert shared.acquire([(key, False)], timeout_s=5)
                    both.wait()
                finally:
                    shared.close()

            thread = _start(reader)
            both.wait()
            thread.join(10)
        finally:
            lease.close()

        # A timed-out nested acquisition keeps the outer critical section:
        # the savepoint rolls the aborted statement back, so the session's
        # earlier locks stay held and the session stays usable.
        from omnigent.stores.space_store.databricks_volume import (
            _LOCK_NS,
            _lock_material,
        )
        from tests.stores.fake_databricks_files import (
            FakeDatabricksFiles,
            FakeWorkspaceClient,
        )

        files = FakeDatabricksFiles()
        store_a = _volume_store(engine=engine, workspace_client=FakeWorkspaceClient(files))
        store_b = _volume_store(engine=engine, workspace_client=FakeWorkspaceClient(files))
        key_a = _lock_material(store_a._root, _LOCK_NS, "test", "a")
        key_b = _lock_material(store_a._root, _LOCK_NS, "test", "b")
        held_b, release_b = threading.Event(), threading.Event()

        def holder_b() -> None:
            with store_b._hold([(key_b, True)], query_name="hold_b", timeout_s=10) as got:
                assert got
                held_b.set()
                release_b.wait(10)

        thread_b = _start(holder_b, release_b)
        assert held_b.wait(10)

        with store_a._hold([(key_a, True)], query_name="hold_a", timeout_s=10) as outer:
            assert outer
            with store_a._hold([(key_b, True)], query_name="try_b", timeout_s=0.2) as nested:
                assert nested is False  # B holds it; the statement times out
            # B cannot take A before A's scope ends: the savepoint kept the
            # outer lock held through the aborted statement.
            with store_b._hold([(key_a, True)], query_name="probe_a", timeout_s=0) as probe:
                assert probe is False
            # The cache answers for the still-held outer key, and a fresh
            # acquisition in the same session works.
            with store_a._hold([(key_a, True)], query_name="reenter_a", timeout_s=10) as again:
                assert again is True
            fresh_key = _lock_material(store_a._root, _LOCK_NS, "test", "c")
            with store_a._hold([(fresh_key, True)], query_name="fresh_c", timeout_s=10) as fresh:
                assert fresh is True
                probe_c = store_b._hold([(fresh_key, True)], query_name="probe_c", timeout_s=0)
                with probe_c as probe:
                    assert probe is False
            # The inner block's lock ended with that block; A's is still held.
            with store_b._hold([(fresh_key, True)], query_name="take_c", timeout_s=0) as taken:
                assert taken is True
            with store_b._hold([(key_a, True)], query_name="probe_a", timeout_s=0) as probe:
                assert probe is False
        # With A's scope closed, B can take A.
        with store_b._hold([(key_a, True)], query_name="take_a", timeout_s=10) as got:
            assert got
        release_b.set()
        thread_b.join(10)
    finally:
        engine.dispose()


def test_concurrent_locked_writes_share_one_pool_of_sessions(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each thread holds one connection for its whole record-lock-plus-write,
    # however deep the nesting inside it, so the lock pool serves them all —
    # and when every writer's release piggybacks a drain over a pending-note
    # backlog whose downloads are held, cleanup's own admission keeps pool
    # connections for foreground writes instead of holding them all while
    # waiting for one more of its own.
    monkeypatch.setattr(volume_module, "_LOCK_POOL_TIMEOUT_S", 3)
    engine = _postgres_engine(db_uri)
    try:
        from concurrent.futures import ThreadPoolExecutor

        from tests.stores.fake_databricks_files import FakeDatabricksFiles

        serving = {"on": False}
        files_api = FakeDatabricksFiles()
        store = _volume_store(
            engine=engine,
            workspace_client=FakeWorkspaceClient(files_api),
            maintain=lambda: serving["on"],
        )
        doomed = [
            store.create(ALICE, f"Wide {number}").id
            for number in range(volume_module._LOCK_POOL_SIZE)
        ]
        for space_id in doomed:
            handle = store.space_files(space_id)
            handle.mkdirs("data")
            handle.create_json("data/x.json", {"n": 1})
            assert store.delete(space_id) is True  # one pending note each

        space = store.create(ALICE, "Board")
        files = store.space_files(space.id)
        files.mkdirs("data")
        barrier = threading.Barrier(volume_module._LOCK_POOL_SIZE, timeout=10)
        # Hold the admitted drains' note downloads until every writer has
        # released its lock: at most the admission cap park here, and the
        # rest of the pool stays open to foreground work.
        # Hold them in their second session: the check of a doomed space's
        # metadata runs under the fresh lease opened beside the note's.
        admitted = volume_module._DRAIN_CONCURRENCY
        held = threading.Event()
        resume = threading.Event()
        parked = {"count": 0}
        parked_lock = threading.Lock()
        ungated = files_api._gated

        def gate_validation(path: str) -> None:
            if path.endswith("/space.json") and any(f"/{sid}/" in path for sid in doomed):
                with parked_lock:
                    parked["count"] += 1
                    if parked["count"] >= admitted:
                        held.set()
                resume.wait(30)
            ungated(path)

        files_api._gated = gate_validation  # type: ignore[method-assign]
        arrived = held

        def writer(number: int) -> None:
            with files.exclusive(f"records/r{number}") as got:
                assert got
                barrier.wait()
                files.create_json(f"data/r{number}.json", {"n": number})

        serving["on"] = True
        pool = ThreadPoolExecutor(max_workers=volume_module._LOCK_POOL_SIZE)
        try:
            mapped = pool.map(writer, range(volume_module._LOCK_POOL_SIZE))
            assert arrived.wait(30), "the admitted drains reached their downloads"
            # A foreground write completes while cleanup holds connections:
            # admission left it more than the checkout timeout's worth of pool.
            files.create_json("data/foreground.json", {"n": 0})
        finally:
            resume.set()
            pool.shutdown()
        assert list(mapped) == [None] * volume_module._LOCK_POOL_SIZE
        assert len(files.list_paths("data")) == volume_module._LOCK_POOL_SIZE + 1

        # The backlog finishes, bounded: a stalled cleanup fails here.
        _drain_all(store)

        # Nested record-lock-plus-writes work rides one connection per
        # thread, however deep the nesting inside it: the lease the outer
        # lock opened serves every hold and write inside.
        from sqlalchemy import event

        by_thread: dict[int, int] = {}

        @event.listens_for(engine, "checkout")
        def _count(conn, record, proxy):  # type: ignore[no-untyped-def]
            key = threading.get_ident()
            by_thread[key] = by_thread.get(key, 0) + 1

        with files.exclusive("records/nested") as outer:
            assert outer
            with files.exclusive("records/nested") as inner:
                assert inner
                files.create_json("data/inside.json", {"n": 1})
        event.remove(engine, "checkout", _count)
        assert sum(by_thread.values()) == 1, "nested holds share the thread's lease"
        assert files.read_json("data/inside.json") == {"n": 1}
    finally:
        engine.dispose()


# ── Batched reads ─────────────────────────────────────────


def test_a_batch_reads_its_paths_together_under_one_session(coordination: dict) -> None:
    # A window's calls are all in flight at once — none proceeds before every
    # other has arrived — and reads are lock-free: on real advisory locks the
    # whole batch checks out no database connection.
    store, files_api = _store_on(coordination, maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data/cards")
    for number in range(3):
        handle.create_json(f"data/cards/c{number}.json", {"n": number})
    arrived, resume = files_api.gate_calls("cards/c", count=3)
    engine = coordination.get("engine")
    checkouts: list[object] = []

    def checkout(*_args: object) -> None:
        checkouts.append(_args)

    if engine is not None:
        from sqlalchemy import event

        event.listen(engine.pool, "checkout", checkout)

    results: list = []

    def reader() -> None:
        results.append(
            handle.read_json_batch([f"data/cards/c{number}.json" for number in range(3)])
        )

    thread = _start(reader, resume)
    assert arrived.wait(5), "the batch's reads never flew together"
    resume.set()
    thread.join(10)
    assert [(result.value, result.error) for result in results[0]] == [
        ({"n": number}, None) for number in range(3)
    ]
    listings = handle.list_paths_batch(["data/cards", "data/missing"])
    assert [(listing.value, type(listing.error)) for listing in listings] == [
        ([f"c{number}.json" for number in range(3)], type(None)),
        (None, NotFound),
    ]
    if engine is not None:
        event.remove(engine.pool, "checkout", checkout)
        assert checkouts == [], "the batch reads checked out no database connection"

    # The document store's bulk listing reads its pages through these batch
    # hooks, so a page's record downloads fly together: eight at once.
    from omnigent.spaces.documents import ImmutableDocumentStore

    documents = ImmutableDocumentStore(store.space_files(store.create(ALICE, "Deck").id), "data")
    for number in range(12):
        documents.create(
            "decks", f"c{number:02d}", {"title": f"Card {number}"}, f"o{number}", ALICE
        )
    arrived, resume = files_api.gate_calls("/data/decks/", count=8)
    listed: list = []

    def lister() -> None:
        listed.append(documents.list("decks", limit=100, bulk=True))

    thread = _start(lister, resume)
    assert arrived.wait(10), "the window's downloads never flew together"
    resume.set()
    thread.join(10)
    assert [item.id for item in listed[0].items] == [f"c{number:02d}" for number in range(12)]


def test_a_batch_racing_a_committed_delete_answers_what_the_tree_is_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Reads hold no locks, so a batch reads alongside a deletion; when the
    # pointer commits between the batch's resolution and its reads, the
    # post-check makes each covered path read once more — its fresh
    # resolution answers what the tree is now — and a path moved again
    # answers NotFound. An invalid path still reports its own refusal.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    from omnigent.stores.space_store import InvalidInput

    store, files_api, _ = make_volume_space_store(maintain=False)
    dead = store.create(ALICE, "Dead")
    dead_files = store.space_files(dead.id)
    dead_files.mkdirs("data/cards")
    dead_files.create_json("data/cards/one.json", {"n": 1})
    assert store.delete(dead.id) is True
    # A whole-space delete refuses every path of a batch, read or listing:
    # the batch's liveness path answers the scope, not each file.
    reads = dead_files.read_json_batch(["data/cards/one.json", "data/missing.json", "data/cards"])
    assert [type(result.error) for result in reads] == [NotFound, NotFound, NotFound]
    listings = dead_files.list_paths_batch(["data/cards", "data"])
    assert all(isinstance(listing.error, NotFound) for listing in listings)

    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    handle.create_json("data/a.json", {"n": 1})
    handle.create_json("data/b.json", {"n": 2})
    # Gate the batch's file downloads; while they wait, delete the directory.
    arrived, resume = files_api.gate_calls("data/a.json", count=1)
    batched: list = []

    def reader() -> None:
        batched.append(handle.read_json_batch(["data/a.json", "data/b.json", "../escape.json"]))

    thread = _start(reader, resume)
    assert arrived.wait(10)
    handle.delete_tree("data")
    resume.set()
    thread.join(10)
    results = batched[0]
    assert isinstance(results[2].error, InvalidInput)
    assert all(isinstance(result.error, NotFound) for result in results[:2])
    # After the deletion, writes into the tree stay refused until a mkdirs
    # materializes the new generation, and then a create works at once.
    with pytest.raises(NotFound):
        handle.create_json("data/c.json", {"n": 3})
    handle.mkdirs("data")
    handle.create_json("data/c.json", {"n": 3})
    assert handle.read_json("data/c.json") == {"n": 3}
    assert handle.read_json_batch(["data/c.json"])[0].value == {"n": 3}


def test_an_oversized_file_is_refused_without_reading_its_whole_body() -> None:
    # A file past the size limit — corrupt, or written around the store — is
    # refused after reading at most one byte beyond the limit, and its
    # download stream is closed, so it never sits whole in memory.
    import io

    from omnigent.stores.space_store import MAX_FILE_BYTES

    class CountingStream(io.BytesIO):
        consumed = 0

        def read(self, size: int | None = -1) -> bytes:
            data = super().read(size)
            self.consumed += len(data)
            return data

    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("data")
    oversized = b"{" + b" " * (3 * MAX_FILE_BYTES) + b"}"
    files.write_raw(f"{VOLUME_ROOT}/spaces/{space.id}/files/data/big.json", oversized)
    head = f"{VOLUME_ROOT}/{store._owner_dir(ALICE, None)}/head.json"
    streams: list[CountingStream] = []
    real_download = files.download

    def counting_download(file_path: str):  # type: ignore[no-untyped-def]
        response = real_download(file_path)
        response.contents = CountingStream(response.contents.getvalue())
        streams.append(response.contents)
        return response

    files.download = counting_download  # type: ignore[method-assign]
    with pytest.raises(CorruptData):
        handle.read_json("data/big.json")
    big = streams[-1]
    assert big.consumed <= MAX_FILE_BYTES + 1 and big.closed
    files.write_raw(head, oversized)  # the owner index, read without a decoder
    with pytest.raises(CorruptData):
        store.list_owned_page(ALICE, limit=10)
    assert all(stream.consumed <= MAX_FILE_BYTES + 1 and stream.closed for stream in streams)


def test_independent_record_creates_in_one_collection_all_land(
    monkeypatch: pytest.MonkeyPatch, coordination: dict
) -> None:
    # A create's directory and order-slot locks end with their own operation,
    # so creates of different records in one collection never wait out each
    # other's whole record write.
    from omnigent.spaces.documents import ImmutableDocumentStore

    class SlowFiles(FakeDatabricksFiles):
        delay_s = 0.0

        def _gated(self, path: str) -> None:
            time.sleep(self.delay_s)
            super()._gated(path)

    # Each operation's own locks last a few delayed calls, well inside the
    # wait; a lock held for a whole record write lasts many times longer.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 1.0)
    files_api = SlowFiles()
    store, _ = _store_on(coordination, files=files_api)
    documents = ImmutableDocumentStore(store.space_files(store.create(ALICE, "Board").id), "data")
    documents.create("cards", "seed", {"title": "Seed"}, "o-seed", ALICE)
    files_api.delay_s = 0.04  # From here each call takes a while, as it does remotely.
    start = threading.Barrier(3)
    failures: list[BaseException] = []

    def create(number: int) -> None:
        start.wait(10)
        try:
            value = {"title": f"Card {number}"}
            documents.create("cards", f"c{number}", value, f"o{number}", ALICE)
        except BaseException as error:
            failures.append(error)

    threads = [_start(lambda number=number: create(number)) for number in range(3)]
    for thread in threads:
        thread.join(60)
    assert failures == []
    files_api.delay_s = 0.0
    listed = documents.list("cards", limit=100).items
    assert sorted(item.id for item in listed) == ["c0", "c1", "c2", "seed"]


def test_a_failed_directory_delete_keeps_its_files_and_its_fence() -> None:
    # The pointer upload fails at the SDK boundary after the note is written:
    # the files stay live, and the drain drops the note instead of removing
    # them — the plan is validated under the deletion's lock first.
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("docs")
    handle.create_json("docs/a.json", {"n": 1})
    handle.create_json("docs/b.json", {"n": 2})
    real_upload = files.upload

    def refusing_pointer_upload(path, contents, *, overwrite=False):  # type: ignore[no-untyped-def]
        if "/.p/" in path:
            raise RuntimeError("the volume refused the pointer upload")
        return real_upload(path, contents, overwrite=overwrite)

    files.upload = refusing_pointer_upload
    with pytest.raises(RuntimeError):
        handle.delete_tree("docs")
    files.upload = real_upload
    assert handle.read_json("docs/a.json") == {"n": 1}
    assert handle.list_paths("docs") == ["a.json", "b.json"]
    # The intent note exists and is dropped by the drain; the files survive.
    assert [path for path in files.tree() if "/.trash/" in path]
    _drain_all(store)
    assert handle.read_json("docs/a.json") == {"n": 1}
    assert handle.list_paths("docs") == ["a.json", "b.json"]
    assert not [path for path in files.tree() if "/.trash/" in path]
    # The deletion fence was never uploaded: a later delete still works.
    handle.delete_tree("docs")
    with pytest.raises(NotFound):
        handle.read_json("docs/a.json")


def test_a_failed_user_scope_delete_keeps_its_files_and_its_fence() -> None:
    # A failed user-scope deletion: the scope's files and its previous
    # deletion fences (the pointer tree, which lives outside the content)
    # survive the drain.
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.user_files(ALICE)
    handle.mkdirs("shelf")
    handle.create_json("shelf/old.json", {"x": 1})
    store.delete_user_files(ALICE)  # the scope's first deletion commits
    handle.mkdirs("shelf")
    handle.create_json("shelf/new.json", {"x": 2})
    real_upload = files.upload

    def refusing_pointer_upload(path, contents, *, overwrite=False):  # type: ignore[no-untyped-def]
        if "/users/.p/" in path:
            raise RuntimeError("the volume refused the pointer upload")
        return real_upload(path, contents, overwrite=overwrite)

    files.upload = refusing_pointer_upload
    with pytest.raises(RuntimeError):
        store.delete_user_files(ALICE)
    files.upload = real_upload
    assert handle.read_json("shelf/new.json") == {"x": 2}
    _drain_all(store)
    # The live generation's file survives; the first deletion's fence keeps
    # the old plain root's files unreachable.
    assert handle.read_json("shelf/new.json") == {"x": 2}
    with pytest.raises(NotFound):
        handle.read_json("shelf/old.json")
    assert not [path for path in files.tree() if "/.trash/" in path]


def test_a_concurrent_drain_keeps_an_in_flight_space_deletes_note(db_uri: str) -> None:
    # A second instance drains between the note's creation and the metadata
    # removal: the delete holds the scope-root lock, so the drain's check
    # finds it busy and leaves the note pending — the committed delete still
    # cleans up, instead of losing its only note.
    (store, other), files, engine = _real_lock_stores(db_uri, count=2, maintain=False)
    try:
        space_id = _space_with_files(store, 2)
        # Gate the metadata delete itself — after the note upload, before the
        # commit — at the SDK boundary.
        arrived, resume = threading.Event(), threading.Event()
        metadata_path = store._join("spaces", space_id, "space.json")
        real_delete = files.delete

        def gated_delete(file_path: str) -> None:
            if file_path == metadata_path:
                arrived.set()
                resume.wait(10)
            real_delete(file_path)

        files.delete = gated_delete
        outcome: dict[str, object] = {}

        def deleter() -> None:
            outcome["deleted"] = store.delete(space_id)

        thread = _start(deleter, resume)
        assert arrived.wait(10)
        assert other._drain_step() == 0  # the in-flight delete's note stays
        assert [path for path in files.tree() if "/.trash/" in path]
        resume.set()
        thread.join(10)
        files.delete = real_delete
        assert outcome["deleted"] is True
        _drain_all(other)
        assert not [path for path in files.tree() if f"/spaces/{space_id}/" in path]
        assert not [path for path in files.tree() if "/.trash/" in path]
    finally:
        engine.dispose()


def test_a_single_file_read_racing_a_space_delete_answers_nothing_stale() -> None:
    # A whole-scope delete commits by removing the metadata, and its drain
    # can remove the pointer tree between a read's liveness answer and its
    # pointer probe. The reused optimistic download is fenced against that,
    # so the read never answers bytes the scope's own generation replaced.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("docs")
    handle.create_json("docs/x.json", {"current": False})
    handle.delete_tree("docs")
    handle.mkdirs("docs")
    handle.create_json("docs/x.json", {"current": True})
    assert handle.read_json("docs/x.json") == {"current": True}

    pointer_path = f"{VOLUME_ROOT}/spaces/{space.id}/.p/docs/.ptr"
    paused, proceed = threading.Event(), threading.Event()
    real_list_page = files.list_page

    def gated_list_page(directory: str, **kwargs):  # type: ignore[no-untyped-def]
        if directory == pointer_path:
            paused.set()  # The wave's other answers are already in.
            proceed.wait(10)
        return real_list_page(directory, **kwargs)

    files.list_page = gated_list_page  # type: ignore[method-assign]
    read: list = []

    def reader() -> None:
        try:
            read.append(("read", handle.read_json("docs/x.json")))
        except NotFound as error:
            read.append(("not_found", error))

    thread = _start(reader, proceed)
    assert paused.wait(10)
    files.list_page = real_list_page  # type: ignore[method-assign]
    assert store.delete(space.id) is True
    _drain_all(store)
    assert not [p for p, e in files.tree().items() if f"/spaces/{space.id}/" in p]
    proceed.set()
    thread.join(10)
    # The old plain bytes were obsolete before the read began; the fence
    # answers NotFound instead of standing them in for the current file.
    assert read[0][0] == "not_found"


def test_a_descendant_delete_cannot_recreate_storage_after_the_space_is_gone(db_uri: str) -> None:
    # A child deletion holds the shared scope-root and ancestor locks with
    # its exclusive target, so a whole-space deletion waits for it: the
    # child's pointer cannot be published after that deletion's cleanup
    # already removed the scope's storage.
    store, files, engine = _real_lock_stores(db_uri, maintain=False)
    try:
        space = store.create(ALICE, "Board")
        handle = store.space_files(space.id)
        handle.mkdirs("docs")
        handle.create_json("docs/a.json", {"n": 1})
        handle.create_json("keep.json", {"n": 2})
        pointer_path = f"{VOLUME_ROOT}/spaces/{space.id}/.p/docs/.ptr"
        paused, proceed = threading.Event(), threading.Event()
        real_upload = files.upload

        def gated_upload(file_path: str, contents: object, *, overwrite: bool = False) -> None:
            if file_path.startswith(f"{pointer_path}/"):
                paused.set()  # The intent is durable; the marker is not yet.
                proceed.wait(10)
            real_upload(file_path, contents, overwrite=overwrite)

        files.upload = gated_upload

        def child_deleter() -> None:
            handle.delete_tree("docs")

        child_thread = _start(child_deleter, proceed)
        assert paused.wait(10)
        outcome: dict[str, object] = {}

        def space_deleter() -> None:
            outcome["deleted"] = store.delete(space.id)

        space_thread = _start(space_deleter)
        space_thread.join(1.5)
        # The whole-space delete waits: the child's shared scope-root hold
        # excludes it, so nothing is removed while the child is uncommitted.
        assert store.get(space.id) is not None
        proceed.set()
        child_thread.join(10)
        space_thread.join(10)
        files.upload = real_upload
        assert outcome["deleted"] is True
        _drain_all(store)
        # No physical storage for the space survives, pointer mirror included.
        assert not [p for p, e in files.tree().items() if f"/spaces/{space.id}/" in p]
    finally:
        engine.dispose()


def test_an_accepted_pointer_leaf_path_never_poisons_an_ancestor() -> None:
    # The pointer leaf's own name, the mirror tree's segment and a generation
    # suffix are reserved: an accepted path using one could alias pointer or
    # generation storage, so every operation refuses it and stores nothing,
    # while a lookalike name lives and deletes cleanly.
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    user = store.user_files("other@example.com")
    before = files.tree()
    for reserved in (
        "a/.ptr",
        "a/.ptr/x.json",
        ".ptr",
        "a/.p",
        "a/.p/x.json",
        ".p",
        "a/item.g1",
        "item.g12",
    ):
        for operation in (
            lambda: handle.mkdirs(reserved),  # noqa: B023 - run at once
            lambda: handle.create_json(f"{reserved}/x.json", {"n": 1}),  # noqa: B023
            lambda: handle.read_json(f"{reserved}/x.json"),  # noqa: B023
            lambda: user.mkdirs(reserved),  # noqa: B023
        ):
            with pytest.raises(InvalidInput):
                operation()
    assert files.tree() == before, "no refused operation stored anything"
    handle.mkdirs("a/@ptr")
    handle.create_json("a/@ptr/x.json", {"n": 1})
    handle.delete_tree("a/@ptr")
    handle.delete_tree("a")
    handle.mkdirs("a/@ptr")
    assert handle.list_paths("a") == ["@ptr"]

    user = store.user_files("other@example.com")
    user.mkdirs("@ptr")
    user.create_json("@ptr/x.json", {"n": 1})
    user.delete_tree("@ptr")
    store.delete_user_files("other@example.com")
    user.mkdirs("shelf")
    assert user.list_paths("shelf") == []


def test_nested_deletes_then_recreation_keep_their_own_trees() -> None:
    # Deleting a child creates its pointer slot as a directory; the parent's
    # own pointer file sits beside it, so the ancestor's deletion still
    # commits, and each re-created directory lives in its own generation.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("docs/x")
    handle.create_json("docs/x/a.json", {"n": 1})
    handle.create_json("docs/other.json", {"n": 2})

    handle.delete_tree("docs/x")
    # The deleted child is gone as a directory; the sibling remains.
    with pytest.raises(NotFound):
        handle.list_paths("docs/x")
    assert handle.list_paths("docs") == ["other.json"]
    # A read of the unchanged sibling after a delete in the scope downloads
    # the file once: the optimistic result is reused when resolution picks
    # the same physical path. The covering pointers download in the same
    # wave, each read once; they are not the file's second read.
    files.reset_calls()
    assert handle.read_json("docs/other.json") == {"n": 2}
    downloads = [
        call for call in files.calls if call.startswith("download:") and "/.p/" not in call
    ]
    assert downloads == [f"download:{VOLUME_ROOT}/spaces/{space.id}/files/docs/other.json"]
    # A re-created directory at the detached slot lists beside the
    # untouched file, and its own listing answers from its generation.
    handle.mkdirs("docs/x")
    handle.create_json("docs/x/a.json", {"n": 3})
    assert handle.read_json("docs/x/a.json") == {"n": 3}
    assert handle.list_paths("docs") == ["other.json", "x"]
    assert handle.list_paths("docs/x") == ["a.json"]
    handle.delete_tree("docs")
    with pytest.raises(NotFound):
        handle.list_paths("docs")

    handle.mkdirs("docs/x")
    handle.create_json("docs/x/a.json", {"n": 4})
    assert handle.read_json("docs/x/a.json") == {"n": 4}
    assert handle.list_paths("docs") == ["x"]
    assert handle.list_paths("docs/x") == ["a.json"]

    # A child deleted again after the ancestor's re-creation: its note names
    # content inside the ancestor's own generation, whose ancestors carry
    # generation suffixes of their own. It still commits and still drains.
    handle.delete_tree("docs/x")
    with pytest.raises(NotFound):
        handle.list_paths("docs/x")
    assert handle.list_paths("docs") == []
    handle.mkdirs("docs/x")
    handle.create_json("docs/x/a.json", {"n": 5})
    assert handle.read_json("docs/x/a.json") == {"n": 5}

    # The doomed trees drain away — the ancestor's, both children's, however
    # many generations their paths carry — and the re-created generation
    # survives.
    _drain_all(store)
    assert handle.read_json("docs/x/a.json") == {"n": 5}
    assert not [
        path
        for path, entry in files.tree().items()
        if "/.trash/" in path and not entry.is_directory
    ], "every note drained"
    live_root = f"{VOLUME_ROOT}/spaces/{space.id}/files/docs"
    surviving = sorted(
        path for path in files.tree() if path.startswith(live_root) and "/.p/" not in path
    )
    assert surviving == [
        f"{live_root}.g1",
        f"{live_root}.g1/x.g2",
        f"{live_root}.g1/x.g2/a.json",
    ], surviving


def test_a_stale_snapshot_cannot_roll_a_pointer_back_to_deleted_data(
    monkeypatch: pytest.MonkeyPatch, coordination: dict
) -> None:
    # A delete resolves a directory, pauses before the
    # lock, and two other deletes meanwhile move the directory through two
    # generations. The slow delete resolves the CURRENT pointer under the lock,
    # so it cannot publish generation 1 over generation 2 — deleted data
    # would reappear and acknowledged writes vanish.
    store, files = _store_on(coordination, maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("docs")
    handle.create_json("docs/y.json", {"n": 1})
    handle.create_json("docs/keep.json", {"n": 0})
    # Gate B's pre-lock resolution; A and C then delete and re-create docs.
    arrived, resume = files.gate_calls("docs", count=1)
    outcomes: dict[str, object] = {}

    def slow_delete() -> None:
        outcomes["slow"] = handle.delete_tree("docs")

    thread = _start(slow_delete, resume)
    assert arrived.wait(10)
    # Drop the gate so A's and C's calls run; B's paused call waits on resume.
    files._gates.clear()
    # A deletes docs and re-creates it at generation 1 with its own writer.
    handle.delete_tree("docs")
    handle.mkdirs("docs")
    handle.create_json("docs/y.json", {"n": 2})
    # C does the same, moving the live tree to generation 2.
    handle.delete_tree("docs")
    handle.mkdirs("docs")
    handle.create_json("docs/z.json", {"n": 3})
    resume.set()
    thread.join(10)
    # The slow delete ran with a fresh resolution and committed last, so it
    # removed the live generation-2 tree — the pointer only ever moved
    # forward. A rollback would publish generation 1 over 2: A's deleted
    # y.json would become readable again while the live z.json vanished.
    with pytest.raises(NotFound):
        handle.read_json("docs/z.json")
    with pytest.raises(NotFound):
        handle.read_json("docs/y.json")  # A's generation stays deleted
    # The pointer advanced to 3, so a fresh write lands in its own tree.
    handle.mkdirs("docs")
    handle.create_json("docs/fresh.json", {"n": 4})
    assert handle.read_json("docs/fresh.json") == {"n": 4}

    # A writer mid-write holds the directory shared, so a deletion waits it
    # out and answers busy; once that write ends the deletion proceeds, even
    # while the writer still holds its record lock.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    arrived, resume = files.gate_calls("docs/held.json")
    written, release = threading.Event(), threading.Event()

    def writer() -> None:
        with handle.exclusive("records/hold") as got:
            assert got
            handle.create_json("docs/held.json", {"n": 5})
            written.set()
            release.wait(10)

    writer_thread = _start(writer, resume, release)
    assert arrived.wait(10)
    with handle.exclusive("records/other") as got:
        assert got
        handle.create_json("docs/mine.json", {"n": 6})
        with pytest.raises(Busy, match="busy"):
            handle.delete_tree("docs")
    resume.set()
    assert written.wait(10)
    handle.delete_tree("docs")
    release.set()
    writer_thread.join(10)
    for name in ("held", "mine"):
        with pytest.raises(NotFound):
            handle.read_json(f"docs/{name}.json")
    # Below this thread's own live shared hold, a deletion is refused at
    # once: the upgrade would have to exclude that very hold.
    handle.mkdirs("docs")
    with store._hold_shared_chain(handle._scope, ["docs"], query_name="test") as held:
        assert held
        started = time.monotonic()
        with pytest.raises(Busy, match="busy"):
            handle.delete_tree("docs")
        assert time.monotonic() - started < 0.1


class _PausingFiles:
    """The fake Files API seen by one store, pausing its first pointer write."""

    def __init__(self, inner: FakeDatabricksFiles) -> None:
        self._inner = inner
        self.paused, self.resume = threading.Event(), threading.Event()
        self._fired = False

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    def _pause(self, path: str) -> None:
        if not self._fired and "/.p/" in path and ".ptr" in path:
            self._fired = True
            self.paused.set()
            assert self.resume.wait(30), "the paused deletion was never resumed"

    def get_metadata(self, file_path: str) -> None:
        self._pause(file_path)
        return self._inner.get_metadata(file_path)

    def upload(self, file_path: str, contents: object, *, overwrite: bool = False) -> None:
        self._pause(file_path)
        return self._inner.upload(file_path, contents, overwrite=overwrite)


@pytest.mark.parametrize("scope", ["dir", "user"])
def test_a_deletion_whose_session_dropped_cannot_roll_a_generation_back(
    db_uri: str, scope: str
) -> None:
    # Deletion A reads the generation under its lock, then pauses before it
    # publishes; its database session is terminated, releasing its locks.
    # Another instance deletes, re-creates and writes twice. When A resumes,
    # its stale commit must not bring the deleted content back or hide the
    # newer content: the live generation never decreases.
    import sqlalchemy

    engine_b = _postgres_engine(db_uri)
    engine_a = sqlalchemy.create_engine(
        db_uri, connect_args={"application_name": "stale-space-deleter"}
    )
    files = FakeDatabricksFiles()
    pausing = _PausingFiles(files)
    client_a = FakeWorkspaceClient(files)
    client_a.files = pausing  # type: ignore[assignment]
    store_a = _volume_store(engine=engine_a, workspace_client=client_a, maintain=False)
    store_b = _volume_store(
        engine=engine_b, workspace_client=FakeWorkspaceClient(files), maintain=False
    )
    try:
        if scope == "dir":
            space = store_b.create(ALICE, "Board")
            handle_a, handle_b = store_a.space_files(space.id), store_b.space_files(space.id)
            path = "docs"
            pointer = f"{VOLUME_ROOT}/spaces/{space.id}/.p/docs/.ptr"

            def delete_a() -> None:
                handle_a.delete_tree(path)

            def delete_b() -> None:
                handle_b.delete_tree(path)

            def tree() -> volume_module.SpaceFiles:
                return handle_b
        else:
            user_key = store_b._user_dir_name(ALICE, None)
            path = "shelf"
            pointer = f"{VOLUME_ROOT}/users/.p/{user_key}/.ptr"

            def delete_a() -> None:
                store_a.delete_user_files(ALICE)

            def delete_b() -> None:
                store_b.delete_user_files(ALICE)

            def tree() -> volume_module.SpaceFiles:
                return store_b.user_files(ALICE)

        tree().mkdirs(path)
        tree().create_json(f"{path}/original.json", {"n": 0})
        outcome: list[object] = []

        def stale_deletion() -> None:
            try:
                delete_a()
                outcome.append("acknowledged")
            except Exception as error:  # The stale outcome is not the claim.
                outcome.append(error)

        thread = _start(stale_deletion, pausing.resume)
        assert pausing.paused.wait(10), "deletion A never reached its pointer write"
        with engine_b.connect() as connection:
            terminated = connection.execute(
                sqlalchemy.text(
                    "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"
                    " WHERE application_name = 'stale-space-deleter'"
                )
            ).scalar_one()
        assert terminated >= 1, "deletion A's session was terminated"
        for number in (1, 2):
            delete_b()
            tree().mkdirs(path)
            tree().create_json(f"{path}/written{number}.json", {"n": number})
        pausing.resume.set()
        thread.join(30)
        assert outcome, "deletion A finished"

        live = tree()
        assert live.read_json(f"{path}/written2.json") == {"n": 2}, "newer content stays"
        for gone in ("original", "written1"):
            with pytest.raises(NotFound):
                live.read_json(f"{path}/{gone}.json")
        assert store_b._read_generation(pointer) == 2, "the live generation never decreased"
    finally:
        engine_a.dispose()
        engine_b.dispose()


def test_a_malformed_pointer_fails_closed_for_reads_and_cleanup() -> None:
    # A pointer marker that names no generation is corruption, not
    # absence: reads answer CorruptData instead of the retired content, the
    # live sibling still reads, and the drain keeps its note — it never
    # removes an unproven generation and never crashes the step.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("docs")
    handle.create_json("docs/a.json", {"n": 1})
    handle.create_json("top.json", {"n": 2})
    handle.delete_tree("docs")
    pointer = f"{VOLUME_ROOT}/spaces/{space.id}/.p/docs/.ptr"
    files.write_raw(f"{pointer}/not-a-number", b"")
    with pytest.raises(CorruptData, match="not a positive number"):
        handle.read_json("docs/a.json")
    # A sibling outside the corrupted pointer's directory still reads.
    assert handle.read_json("top.json") == {"n": 2}
    with pytest.raises(CorruptData):
        handle.list_paths("docs")
    # The drain neither crashes nor finishes the note: the malformed
    # pointer proves nothing, so the doomed tree stays and the note is kept
    # aside, bytes intact.
    queued = {p.rsplit("/", 1)[-1] for p, e in files.tree().items() if "/.trash/" in p}
    removed = store._drain_step()
    assert removed == 0
    assert _kept_notes(files) == queued, "the note is kept aside"
    assert [p for p in files.tree() if "docs/a.json" in p and "/.p/" not in p]

    # Zero and negative generations are the same corruption: the store
    # writes pointers at one and above, so no valid tree sits under them.
    # Each rides a fresh deletion's own note, so each is validated anew.
    for number, value in enumerate((b"0", b"-1")):
        handle.mkdirs(f"more{number}")
        handle.create_json(f"more{number}/a.json", {"n": number})
        handle.delete_tree(f"more{number}")
        more_pointer = f"{VOLUME_ROOT}/spaces/{space.id}/.p/more{number}/.ptr"
        files.write_raw(f"{more_pointer}/{value.decode()}", b"")
        with pytest.raises(CorruptData, match="not a positive number"):
            handle.read_json(f"more{number}/a.json")
        kept_before = _kept_notes(files)
        assert store._drain_step() == 0, "nothing is removed under an invalid generation"
        assert len(_kept_notes(files) - kept_before) == 1, value
        assert [p for p in files.tree() if f"more{number}/a.json" in p and "/.p/" not in p]

    # A corrupt commit record — another deletion's pointer marker naming no
    # generation — is the same: its note is kept aside and its tree stands.
    twin = store.create("harald@example.com", "Twin")
    twin_files = store.space_files(twin.id)
    twin_files.mkdirs("data/notes")
    twin_files.create_json("data/notes/b.json", {"n": 2})
    twin_files.delete_tree("data/notes")
    twin_pointer = f"{VOLUME_ROOT}/spaces/{twin.id}/.p/data/notes/.ptr"
    files.write_raw(f"{twin_pointer}/not-a-number", b"")
    assert store._drain_step() == 0
    assert len(_kept_notes(files)) == 4
    assert [p for p in files.tree() if f"/spaces/{twin.id}/files/data/notes/b.json" in p]
    assert [p for p in files.tree() if "docs/a.json" in p and "/.p/" not in p]


def test_a_directory_only_frontier_drains_one_entry_at_a_time() -> None:
    # A tree of empty directories only: every removal is a directory, so
    # each must be budgeted like a file — a one-removal step takes at most
    # one entry, the frontier resumes between a child and its parent, and
    # the drain still completes.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Empty Tree")
    handle = store.space_files(space.id)
    handle.mkdirs("parent")
    for number in range(12):
        handle.mkdirs(f"parent/c{number:02d}")
    assert store.delete(space.id) is True

    def held() -> list[str]:
        # The tree's directories and its note: the note leaves with the
        # root's removal, so the flat case below starts with a clean trash.
        content = [path for path in files.tree() if f"/spaces/{space.id}" in path]
        notes = [
            path
            for path, entry in files.tree().items()
            if "/.trash/" in path and not entry.is_directory
        ]
        return content + notes

    steps = 0
    while held():
        before = len(held())
        removed = store._drain_step(budget=1, reads=128, notes=8)
        assert removed <= 1, "a directory removal must cost the budget"
        # The completed note leaves for free beside its last removal.
        assert len(held()) >= before - 2
        steps += 1
        assert steps < 100, "the drain made no progress"
    assert steps >= 14  # the root, its twelve children and the space root
    assert not [path for path in files.tree() if f"/spaces/{space.id}" in path]

    # A flat directory holding exactly the file allowance: the step removes
    # exactly that many files — never one more for the directory — and the
    # emptied directory itself waits on the frontier for the next step.
    space = store.create(ALICE, "Flat")
    handle = store.space_files(space.id)
    handle.mkdirs("flat")
    for number in range(5):
        handle.create_json(f"flat/{number}.json", {"n": number})
    handle.delete_tree("flat")
    removed = store._drain_step(budget=5, reads=128, notes=8)
    assert removed == 5, "the file allowance is exact, the directory waits"
    doomed = f"{VOLUME_ROOT}/spaces/{space.id}/files/flat"
    assert doomed in files.tree()  # the emptied directory still stands
    assert not [
        path for path, entry in files.tree().items() if doomed in path and not entry.is_directory
    ]
    removed = store._drain_step(budget=5, reads=128, notes=8)
    assert removed >= 1
    assert not [path for path in files.tree() if doomed in path]


def test_a_wide_directory_frontier_drains_across_bounded_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A flat directory and more child directories than one step's budgets:
    # each step removes at most its allowance, files and emptied directories
    # alike, the traversal saves its frontier in the note, and both the
    # content and the note are eventually gone.
    monkeypatch.setattr(volume_module, "_DRAIN_REMOVALS_PER_STEP", 16)
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Frontier")
    handle = store.space_files(space.id)
    handle.mkdirs("data/flat")
    for number in range(300):
        handle.create_json(f"data/flat/{number:03d}.json", {"n": number})
    handle.mkdirs("data/cards")
    for record in range(150):
        handle.mkdirs(f"data/cards/r{record:03d}")
        handle.create_json(f"data/cards/r{record:03d}/00000001.json", {"n": record})
    assert store.delete(space.id) is True

    def held() -> list[str]:
        content = [path for path, entry in files.tree().items() if f"/spaces/{space.id}/" in path]
        notes = [
            path
            for path, entry in files.tree().items()
            if "/.trash/" in path and not entry.is_directory
        ]
        return content + notes

    removed: list[int] = []
    steps = 0
    note_deletes: list[str] = []
    files.reset_calls()
    while True:
        before = len(held())
        store._drain_step()
        removed.append(before - len(held()))
        assert len(files.calls) <= volume_module._DRAIN_READS_PER_STEP
        note_deletes.extend(
            call for call in files.calls if call.startswith("delete:") and "/.trash/" in call
        )
        files.reset_calls()
        steps += 1
        if not held():
            break
        assert steps < 300, "the drain made no progress"
    assert steps > 1  # the budgets really bounded each step
    assert 0 < max(removed) <= 16  # the removal allowance, directories included
    # A completed note is deleted exactly once, as the traces collected
    # across the loop show.
    assert len(set(note_deletes)) == len(note_deletes), note_deletes

    # A chain deeper than one step's call budget: every step saves its
    # frontier into the note, so the next resumes inside the tree, and the
    # loop bound catches a step that would restart at the root forever.
    chain_space = store.create(ALICE, "Chain")
    chain = store.space_files(chain_space.id)
    branch = "/".join(f"d{number:02d}" for number in range(18))
    chain.mkdirs(f"docs/{branch}")
    chain.create_json(f"docs/{branch}/leaf.json", {"n": 1})
    chain.delete_tree("docs")

    def chain_left() -> list[str]:
        return [
            p
            for p in files.tree()
            if f"/spaces/{chain_space.id}/files/docs" in p and "/.p/" not in p
        ]

    steps = 0
    resumed = False
    while chain_left():
        store._drain_step(budget=10, reads=6, notes=1)
        steps += 1
        assert steps < 120, "the drain made no progress"
        notes = [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]
        if notes and chain_left():
            plan = json.loads(store._download(notes[0]))
            resumed = resumed or len(plan.get("frontier") or []) > 1
    assert resumed, "a partial step saved its frontier into the note"
    assert steps > 1, "the chain was deeper than one step"

    # Deep and wide together: a frontier too long for the reader keeps only
    # its deepest entry, so every note written back stays readable, and the
    # rebuilt ancestors' re-listing finds the dropped siblings.
    monkeypatch.setattr(volume_module, "_NOTE_MAX_BYTES", 1500)
    deep = store.create(ALICE, "Deep")
    deep_files = store.space_files(deep.id)
    branch = "data"
    for level in range(8):
        branch = f"{branch}/l{level}"
        for sibling in range(12):
            deep_files.mkdirs(f"{branch}/s{sibling:02d}")
    deep_files.create_json(f"{branch}/leaf.json", {"n": 1})
    assert store.delete(deep.id) is True
    compacted = False
    for _ in range(400):
        if not [path for path in files.tree() if f"/spaces/{deep.id}/" in path]:
            break
        store._drain_step(reads=12)
        for path, entry in files.tree().items():
            if "/.trash/" in path and not entry.is_directory:
                assert len(entry.content) <= 1500, "a written note stays readable"
                frontier = json.loads(entry.content).get("frontier") or []
                compacted = compacted or (len(frontier) == 1 and "/l3/" in frontier[0])
    assert compacted, "a frontier too long to read back was cut to its deepest entry"
    assert not [path for path in files.tree() if f"/spaces/{deep.id}/" in path]
    assert not [
        path for path in files.tree() if "/.trash/" in path and "/.trash-kept/" not in path
    ]


def test_a_file_over_a_retired_directory_too_big_for_one_step_is_busy() -> None:
    # A retired tree bigger than the request's own cleanup allowance still
    # occupies the file's physical slot: the create answers busy — never a
    # collision — and the drain's steps and the client's retries finish
    # clearing it. A tree within the allowance clears at once instead.
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("small")
    for number in range(volume_module._DRAIN_PIGGYBACK_REMOVALS - 1):
        handle.create_json(f"small/{number:03d}.json", {"n": number})
    handle.delete_tree("small")
    handle.create_json("small", {"kind": "small-file"})
    assert handle.read_json("small") == {"kind": "small-file"}
    handle.mkdirs("big")
    for number in range(volume_module._DRAIN_PIGGYBACK_REMOVALS + 1):
        handle.create_json(f"big/{number:03d}.json", {"n": number})
    handle.delete_tree("big")
    with pytest.raises(Busy, match="still clearing"):
        handle.create_json("big", {"kind": "file"})
    # The drain's own steps make progress; the retry then lands.
    _drain_all(store)
    handle.create_json("big", {"kind": "file"})
    assert handle.read_json("big") == {"kind": "file"}
    # The retired tree's records are gone; the pointer mirror keeps its
    # history, and the new file is the slot's only content.
    assert not [
        path for path in files.tree() if "/big/" in path and ".json" in path and "/.p/" not in path
    ]

    # Inside a request, clearing spends the request's one cleanup allowance:
    # the first retired slot clears and the step after the write is skipped,
    # and a second retired slot in the same request answers busy instead of
    # making a second step of calls.
    from omnigent.stores.space_store import request_cleanup_state

    for name in ("one", "two"):
        handle.mkdirs(name)
        handle.create_json(f"{name}/x.json", {"n": 1})
        handle.delete_tree(name)
    token = request_cleanup_state.set({"drained": False})
    try:
        handle.create_json("one", {"kind": "file"})
        with pytest.raises(Busy, match="still clearing"):
            handle.create_json("two", {"kind": "file"})
    finally:
        request_cleanup_state.reset(token)
    assert handle.read_json("one") == {"kind": "file"}
    handle.create_json("two", {"kind": "file"})  # A later request clears it.
    assert handle.read_json("two") == {"kind": "file"}


def test_a_directory_larger_than_the_listing_maximum_answers_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One listing materializes at most the hard maximum: generic paging
    # costs the directory's size up to that bound and answers
    # CapacityExceeded beyond it, never a scan without end. The drain's
    # own listings use their page bound, which the maximum never caps.
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("cards")
    for number in range(11):
        handle.create_json(f"cards/{number:02d}.json", {"n": number})
    monkeypatch.setattr(volume_module, "_LISTING_HARD_MAX", 10)
    with pytest.raises(CapacityExceeded, match="too much to list"):
        handle.list_page("cards", after=None, limit=5)
    # At the bound exactly, the page answers; the limit applies after it.
    monkeypatch.setattr(volume_module, "_LISTING_HARD_MAX", 11)
    page, more = handle.list_page("cards", after=None, limit=4)
    assert page == [f"{number:02d}.json" for number in range(4)] and more
    # The drain's own listings keep their page bound under a smaller maximum:
    # a retired tree past it still shrinks step by step and drains.
    monkeypatch.setattr(volume_module, "_LISTING_HARD_MAX", 4)
    handle.delete_tree("cards")

    def retired() -> int:
        return sum(1 for path in files.tree() if "/files/cards" in path)

    before = retired()
    assert store._drain_step(reads=6, notes=1) > 0
    assert retired() < before, "the step removed part of the retired tree"
    for _ in range(20):
        if not retired():
            break
        store._drain_step(reads=6, notes=1)
    assert not retired()


class _KeptNoteScene:
    """A victim space beside a queue of cleanup notes, some of them forged."""

    def __init__(self) -> None:
        self.store, self.files, _ = make_volume_space_store(maintain=False)
        victim = self.store.create(ALICE, "Victim")
        self.victim_id = victim.id
        self.victim_files = self.store.space_files(victim.id)
        self.victim_files.mkdirs("docs")
        self.victim_files.create_json("docs/keep.json", {"kept": True})
        self.other_root = f"{VOLUME_ROOT}/spaces/{victim.id}/files/docs"

    def trash_notes(self) -> set[str]:
        return {
            path
            for path, entry in self.files.tree().items()
            if "/.trash/" in path and not entry.is_directory
        }

    def kept(self, note_path: str) -> bool:
        return note_path.rsplit("/", 1)[-1] in _kept_notes(self.files)

    def kept_bytes(self, name: str) -> bytes:
        return self.files.tree()[f"{VOLUME_ROOT}/.trash-kept/{name}"].content

    def victim_stands(self) -> None:
        assert self.victim_files.read_json("docs/keep.json") == {"kept": True}

    def space_with(self, owner: str, path: str) -> tuple[volume_module.SpaceFiles, str]:
        """A new space holding one file under *path*, and the space's ID."""
        space = self.store.create(owner, "Scene")
        handle = self.store.space_files(space.id)
        handle.mkdirs(path)
        handle.create_json(f"{path}/x.json", {"n": 1})
        return handle, space.id

    def delete_and_note(self, handle: volume_module.SpaceFiles, path: str) -> str:
        """Delete *path* and name the cleanup note the deletion wrote."""
        before = self.trash_notes()
        handle.delete_tree(path)
        (note_path,) = self.trash_notes() - before
        return note_path

    def rewrite(self, note_path: str, **fields: object) -> None:
        plan = json.loads(self.store._download(note_path))
        plan.update(fields)
        self.store._upload(note_path, json.dumps(plan).encode("utf-8"), overwrite=True)


def _note_naming_another_scope(scene: _KeptNoteScene) -> Callable[[], None]:
    # Another scope's tree as the doomed root and frontier: the deletion's
    # own doomed tree stands too, since the note no longer proves it.
    handle, space_id = scene.space_with("bob@example.com", "docs")
    note = scene.delete_and_note(handle, "docs")
    scene.rewrite(note, doomed=scene.other_root, frontier=[scene.other_root])
    assert scene.store._drain_step() == 0

    def check() -> None:
        assert scene.kept(note)
        assert [p for p in scene.files.tree() if f"/spaces/{space_id}/files/docs" in p]

    return check


def _note_naming_the_live_generation(scene: _KeptNoteScene) -> Callable[[], None]:
    # The doomed segment must sit at the declared generation, which the
    # commit check watched the pointer move past, so fresh content is never
    # a target.
    handle, space_id = scene.space_with("frank@example.com", "data/old")
    note = scene.delete_and_note(handle, "data/old")
    handle.mkdirs("data/old")  # re-created: the content lives at old.g1
    handle.create_json("data/old/fresh.json", {"n": 2})
    scene.rewrite(note, doomed=f"{VOLUME_ROOT}/spaces/{space_id}/files/data/old.g1")

    def check() -> None:
        assert scene.kept(note)
        assert handle.read_json("data/old/fresh.json") == {"n": 2}

    return check


def _frontier_escaping_through_a_parent(scene: _KeptNoteScene) -> Callable[[], None]:
    # The transport would normalize `..`, so the path is refused before any
    # call, and the live sibling survives.
    handle, _ = scene.space_with("grace@example.com", "data/old")
    handle.mkdirs("data/keep")
    handle.create_json("data/keep/live.json", {"n": 2})
    note = scene.delete_and_note(handle, "data/old")
    plan = json.loads(scene.store._download(note))
    scene.rewrite(note, frontier=[plan["doomed"] + "/../keep"])

    def check() -> None:
        assert scene.kept(note)
        assert handle.read_json("data/keep/live.json") == {"n": 2}
        assert handle.list_paths("data") == ["keep"]

    return check


def _raw_note(
    name: str, body: Callable[[_KeptNoteScene], bytes]
) -> Callable[[_KeptNoteScene], Callable[[], None]]:
    """A note written straight into the queue; it is kept with its bytes intact."""

    def place(scene: _KeptNoteScene) -> Callable[[], None]:
        content = body(scene)
        scene.files.write_raw(f"{VOLUME_ROOT}/.trash/{name}", content)
        return lambda: _assert_kept_intact(scene, name, content)

    return place


def _assert_kept_intact(scene: _KeptNoteScene, name: str, content: bytes) -> None:
    assert scene.kept_bytes(name) == content


def _json(plan: Callable[[_KeptNoteScene], dict]) -> Callable[[_KeptNoteScene], bytes]:
    return lambda scene: json.dumps(plan(scene)).encode("utf-8")


# A note whose plan names content its own validated fields cannot prove is
# corruption, not a work order: the drain moves it aside, bytes intact, never
# touches what it named, and a valid deletion queued behind it still drains.
@pytest.mark.parametrize(
    "place",
    [
        _note_naming_another_scope,
        _note_naming_the_live_generation,
        _frontier_escaping_through_a_parent,
        _raw_note("unreadable", lambda _scene: b"{not json"),
        _raw_note(
            "ill-shaped",
            _json(
                lambda scene: {"kind": "dir", "scope": "x", "parts": 7, "doomed": scene.other_root}
            ),
        ),
        # Past the size limit it is read only up to the limit, so its whole
        # body is streamed into the kept folder within the step's budget.
        _raw_note("oversized", lambda _scene: b"{" + b"x" * (volume_module.MAX_FILE_BYTES + 4096)),
        # Identities that would build a path out of their scope are refused
        # before their commit record is read, so they never fail a step.
        _raw_note(
            "traversing-part",
            _json(
                lambda scene: {
                    "kind": "dir",
                    "scope": f"spaces/{scene.victim_id}/files",
                    "parts": [".."],
                    "generation": 0,
                    "doomed": scene.other_root,
                }
            ),
        ),
        _raw_note(
            "traversing-key",
            _json(
                lambda scene: {
                    "kind": "user",
                    "key": "../x",
                    "generation": 0,
                    "doomed": scene.other_root,
                }
            ),
        ),
    ],
    ids=[
        "another-scopes-tree",
        "live-generation",
        "frontier-escaping-through-parent",
        "undecodable",
        "ill-shaped",
        "oversized",
        "traversing-part",
        "traversing-key",
    ],
)
def test_a_note_naming_another_scopes_content_is_kept_and_skipped(
    place: Callable[[_KeptNoteScene], Callable[[], None]],
) -> None:
    scene = _KeptNoteScene()
    check = place(scene)
    behind, behind_id = scene.space_with("judy@example.com", "cards")
    scene.delete_and_note(behind, "cards")
    for _ in range(10):
        if not scene.trash_notes():
            break
        scene.files.reset_calls()
        scene.store._drain_step()
        assert len(scene.files.calls) <= volume_module._DRAIN_READS_PER_STEP
    assert not scene.trash_notes(), "the queue emptied"
    assert not [p for p in scene.files.tree() if f"/spaces/{behind_id}/files/cards" in p]
    check()
    scene.victim_stands()


def test_a_long_rejected_prefix_never_starves_the_deletion_behind_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A rejected prefix spanning many listing pages, under a small call
    # budget: each step moves aside what it reaches, so the queue shrinks
    # and a valid deletion behind the prefix still drains.
    scene = _KeptNoteScene()
    monkeypatch.setattr(volume_module, "_LISTING_PAGE_MAX", 4)
    for number in range(24):
        filler, _ = scene.space_with(f"ivan{number}@example.com", "cards")
        scene.rewrite(scene.delete_and_note(filler, "cards"), doomed=scene.other_root)
    behind, behind_id = scene.space_with("judy@example.com", "cards")
    behind.delete_tree("cards")
    for _ in range(80):
        if not scene.trash_notes():
            break
        scene.store._drain_step(reads=6)
    assert not scene.trash_notes(), "the queue emptied under the small budget"
    assert not [p for p in scene.files.tree() if f"/spaces/{behind_id}/files/cards" in p]
    assert len(_kept_notes(scene.files)) == 24
    scene.victim_stands()


# A directory deletion's note in a space's files, as a real deletion writes it.
_NOTE_SPACE, _OTHER_SPACE, _NOTE_USER = "a" * 32, "b" * 32, "c" * 32
_DOOMED = f"{VOLUME_ROOT}/spaces/{_NOTE_SPACE}/files/data/old"
_ELSEWHERE = f"{VOLUME_ROOT}/spaces/{_OTHER_SPACE}/files/data/old"
_DIR_NOTE = {
    "kind": "dir",
    "scope": f"spaces/{_NOTE_SPACE}/files",
    "parts": ["data", "old"],
    "generation": 0,
    "root": None,
    "resolved": [None, None],
    "doomed": _DOOMED,
}
# One inside a user scope whose root is at generation 1, under an ancestor
# directory at generation 2.
_USER_ROOT = f"{VOLUME_ROOT}/users/{_NOTE_USER}"
_USER_DIR_NOTE = {
    "kind": "dir",
    "scope": f"users/{_NOTE_USER}",
    "parts": ["shelf", "old"],
    "generation": 0,
    "root": 1,
    "resolved": [2, None],
    "doomed": f"{_USER_ROOT}.g1/shelf.g2/old",
}


def test_a_real_deletions_note_passes_both_checks() -> None:
    # The note a deletion actually writes has the fields the grids below
    # build theirs from, and passes both checks.
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data/old")
    handle.create_json("data/old/x.json", {"n": 1})
    handle.delete_tree("data/old")
    (note,) = [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]
    plan = json.loads(store._download(note))
    assert plan.keys() == _DIR_NOTE.keys()
    assert volume_module._plan_well_formed(plan)
    assert store._note_paths_bound(plan)


@pytest.fixture
def note_checker() -> volume_module.DatabricksVolumeSpaceStore:
    """A store to run the path checks with; constructing it calls nothing."""
    return _volume_store(
        lock_coordinator=InProcessLocks(),
        workspace_client=FakeWorkspaceClient(FakeDatabricksFiles()),
        maintain=False,
    )


# A note's field types are checked before any field is used, and its
# identity before its commit record is read.
@pytest.mark.parametrize(
    "change",
    [
        {},
        {"parts": 7},
        {"parts": [1]},
        {"frontier": 7},
        {"frontier": [7]},
        {"generation": "1"},
        {"generation": True},
        {"resolved": ["x"]},
        {"root": "0"},
        {"kind": "other"},
        {"doomed": None},
        {"scope": 1},
        {"parts": [".."]},
        {"parts": ["data", ".p"]},
        {"parts": ["data/old"]},
        {"parts": []},
        {"scope": "spaces/../files"},
        {"scope": "../x"},
        {"scope": "users/not-a-key"},
    ],
    ids=[
        "genuine",
        "parts-not-a-list",
        "part-not-a-string",
        "frontier-not-a-list",
        "frontier-entry-not-a-string",
        "generation-a-string",
        "generation-a-bool",
        "resolved-not-generations",
        "root-not-a-generation",
        "unknown-kind",
        "no-doomed-path",
        "scope-not-a-string",
        "parent-part",
        "reserved-part",
        "separator-in-a-part",
        "no-parts",
        "scope-escaping-through-parent",
        "scope-a-relative-escape",
        "user-scope-with-a-malformed-key",
    ],
)
def test_a_cleanup_note_is_checked_before_anything_it_names_is_touched(change: dict) -> None:
    # The genuine note itself is the case with no change, and it passes.
    assert volume_module._plan_well_formed({**_DIR_NOTE, **change}) is (change == {})


@pytest.mark.parametrize(
    "key",
    ["0" * 32, "../x", "A" * 32, "0" * 31, 7],
    ids=["well-formed", "path", "uppercase", "short", "not-a-string"],
)
def test_a_user_cleanup_note_needs_a_well_formed_key(key: object) -> None:
    user_note = {"kind": "user", "key": key, "generation": 0, "doomed": _USER_ROOT}
    assert volume_module._plan_well_formed(user_note) is (key == "0" * 32)


# The doomed root and frontier must be exactly what the note's own deletion
# recorded: each logical name in full, the scope root and every ancestor at
# its recorded generation, the doomed segment at the declared generation,
# every frontier path canonical and inside.
@pytest.mark.parametrize(
    ("note", "bound"),
    [
        pytest.param(_DIR_NOTE, True, id="genuine"),
        pytest.param({**_DIR_NOTE, "frontier": [f"{_DOOMED}/sub"]}, True, id="frontier-inside"),
        pytest.param({**_DIR_NOTE, "doomed": _ELSEWHERE}, False, id="another-scopes-tree"),
        pytest.param({**_DIR_NOTE, "doomed": _DOOMED[:-3] + "olx"}, False, id="same-length-name"),
        pytest.param({**_DIR_NOTE, "doomed": f"{_DOOMED}.g1"}, False, id="live-generation"),
        pytest.param({**_DIR_NOTE, "doomed": f"{_DOOMED}er"}, False, id="longer-name"),
        pytest.param(
            {**_DIR_NOTE, "doomed": _DOOMED.replace("/data/", "/data.g1/")},
            False,
            id="ancestor-generation-not-recorded",
        ),
        pytest.param({**_DIR_NOTE, "frontier": [_ELSEWHERE]}, False, id="frontier-elsewhere"),
        pytest.param(
            {**_DIR_NOTE, "frontier": [f"{_DOOMED}/../keep"]}, False, id="frontier-through-parent"
        ),
        pytest.param({**_DIR_NOTE, "frontier": [f"{_DOOMED}//x"]}, False, id="frontier-empty"),
        pytest.param({**_DIR_NOTE, "frontier": [f"{_DOOMED}/./x"]}, False, id="frontier-dot-part"),
        pytest.param({**_DIR_NOTE, "frontier": [f"{_DOOMED}x"]}, False, id="frontier-sibling"),
        pytest.param(_USER_DIR_NOTE, True, id="user-scope-genuine"),
        pytest.param(
            {**_USER_DIR_NOTE, "doomed": f"{_USER_ROOT}.g2/shelf.g2/old"},
            False,
            id="user-root-at-another-generation",
        ),
        pytest.param(
            {**_USER_DIR_NOTE, "doomed": f"{_USER_ROOT}/shelf.g2/old"},
            False,
            id="user-root-generation-dropped",
        ),
        pytest.param(
            {**_USER_DIR_NOTE, "doomed": f"{_USER_ROOT}.g1/shelf.g3/old"},
            False,
            id="nested-ancestor-at-another-generation",
        ),
        pytest.param(
            {**_USER_DIR_NOTE, "doomed": f"{_USER_ROOT}.g1/shelf/old"},
            False,
            id="nested-ancestor-generation-dropped",
        ),
    ],
)
def test_a_cleanup_note_is_bound_to_exactly_its_own_tree(
    note_checker: volume_module.DatabricksVolumeSpaceStore, note: dict, bound: bool
) -> None:
    assert note_checker._note_paths_bound(note) is bound


def test_a_partway_create_failure_leaves_no_visible_space() -> None:
    # A failed create removes its marker under the owner lock.
    store, files, _ = make_volume_space_store(maintain=False)
    real_upload = files.upload

    def refusing_metadata_upload(path, contents, *, overwrite=False):  # type: ignore[no-untyped-def]
        if path.endswith("/space.json") and "/owners/" not in path:
            raise RuntimeError("the volume refused the metadata upload")
        return real_upload(path, contents, overwrite=overwrite)

    files.upload = refusing_metadata_upload
    with pytest.raises(RuntimeError):
        store.create(ALICE, "Board")
    files.upload = real_upload
    assert [space.name for space in store.list_owned_page(ALICE, limit=10)[0]] == []
    assert not [path for path in files.tree() if "/.trash/" in path]
    # The next create works and lists.
    created = store.create(ALICE, "Board")
    assert [space.name for space in store.list_owned_page(ALICE, limit=10)[0]] == ["Board"]
    assert store.get(created.id) is not None

    # The SDK persisted the metadata and only then failed reporting it: the
    # uncertain retry is idempotent, so the create still lands and lists —
    # not an unlisted space whose marker a rollback removed.
    persisted_then_unreported = {"fired": False}

    def unreporting_metadata_upload(path, contents, *, overwrite=False):  # type: ignore[no-untyped-def]
        fails = not persisted_then_unreported["fired"]
        if path.endswith("/space.json") and "/owners/" not in path and fails:
            persisted_then_unreported["fired"] = True
            real_upload(path, contents, overwrite=overwrite)
            raise TypeError("the request logger failed after the store saved the file")
        return real_upload(path, contents, overwrite=overwrite)

    files.upload = unreporting_metadata_upload
    recovered = store.create(ALICE, "Backlog")
    files.upload = real_upload
    listed = [space.name for space in store.list_owned_page(ALICE, limit=10)[0]]
    assert sorted(listed) == ["Backlog", "Board"]
    assert store.get(recovered.id) is not None

    # The same holds when the stored metadata's response is lost (a timeout)
    # or the SDK's retry of the create-only upload meets the first attempt's
    # file (AlreadyExists): each create still lands and lists.
    from databricks.sdk.errors import AlreadyExists

    for name, error in (
        ("Timed out", TimeoutError("the response was lost")),
        ("Retried", AlreadyExists("the retry met the first attempt")),
    ):
        original_upload = files.upload

        def metadata_unreported(  # type: ignore[no-untyped-def]
            path, contents, *, overwrite=False, _error=error, _upload=original_upload
        ):
            if path.endswith("/space.json") and "/owners/" not in path:
                files.upload = _upload
                files.unreported_uploads, files.unreported_error = 1, _error
            return _upload(path, contents, overwrite=overwrite)

        files.upload = metadata_unreported
        landed = store.create(ALICE, name)
        files.upload = original_upload
        assert files.unreported_uploads == 0, "the fault fired"
        assert store.get(landed.id) is not None
        assert name in [space.name for space in store.list_owned_page(ALICE, limit=10)[0]]

    # The metadata landed but neither its response nor the read-back that
    # would settle it came through: the rollback removes the marker only
    # once the metadata is confirmed gone, so whatever is left, a space's
    # own reads and its owner's pages agree — never a live, unlisted space.
    def metadata_paths() -> set[str]:
        return {
            path for path in files.tree() if path.endswith("/space.json") and "/spaces/" in path
        }

    def unanswered_create(metadata_delete_fails: bool) -> None:
        before = metadata_paths()
        real_upload, real_download, real_delete = files.upload, files.download, files.delete
        state = {"uploaded": False}

        def persisted_unanswered(path, contents, *, overwrite=False):  # type: ignore[no-untyped-def]
            real_upload(path, contents, overwrite=overwrite)
            if path.endswith("/space.json") and not state["uploaded"]:
                state["uploaded"] = True
                raise TimeoutError("the upload's response was lost")

        def settlement_lost(path):  # type: ignore[no-untyped-def]
            if path.endswith("/space.json") and state["uploaded"]:
                raise TimeoutError("the read-back was lost too")
            return real_download(path)

        def refusing_delete(path):  # type: ignore[no-untyped-def]
            if metadata_delete_fails and path.endswith("/space.json"):
                raise TimeoutError("the volume refused the rollback")
            return real_delete(path)

        files.upload, files.download, files.delete = (
            persisted_unanswered,
            settlement_lost,
            refusing_delete,
        )
        with pytest.raises(TimeoutError):
            store.create(ALICE, "Unanswered")
        files.upload, files.download, files.delete = real_upload, real_download, real_delete
        left = metadata_paths() - before
        listed = {space.id for space in store.list_owned_page(ALICE, limit=100)[0]}
        if metadata_delete_fails:
            (path,) = left
            space_id = path.rsplit("/", 2)[-2]
            assert store.get(space_id) is not None and space_id in listed, "kept and listed"
        else:
            assert not left, "the rollback removed the metadata, then the marker"
            assert "Unanswered" not in [s.name for s in store.list_owned_page(ALICE, limit=100)[0]]

    unanswered_create(metadata_delete_fails=False)
    unanswered_create(metadata_delete_fails=True)


@pytest.mark.parametrize("experimental", [True, False])
def test_a_kept_oversized_note_copies_through_either_sdk_upload_path(
    monkeypatch: pytest.MonkeyPatch, experimental: bool
) -> None:
    # The quarantine copy of a note past the size limit reaches the transport
    # whole on both of the SDK's upload paths — the plain one, with the
    # experimental Files client disabled, asks the body for its position.
    import requests as requests_module
    from databricks.sdk import WorkspaceClient

    from omnigent.stores.space_store import MAX_FILE_BYTES

    if not experimental:
        monkeypatch.setenv("DATABRICKS_DISABLE_EXPERIMENTAL_FILES_API_CLIENT", "true")
    body = b"{" + b"x" * (MAX_FILE_BYTES + 4096)
    uploaded: list[bytes] = []

    def send(adapter, request, **kwargs):  # type: ignore[no-untyped-def]
        response = requests_module.Response()
        response.request, response.url = request, request.url
        response.status_code = 404
        response.headers["Content-Type"] = "application/json"
        response._content = b'{"error_code": "NOT_FOUND", "message": "nothing here"}'
        if "/api/2.0/fs/files" in request.url and request.method == "GET":
            response.status_code = 200
            response.headers["Content-Type"] = "application/octet-stream"
            response.headers["Content-Length"] = str(len(body))
            response._content = body
        elif "/api/2.0/fs/files" in request.url and request.method == "PUT":
            data = request.body
            uploaded.append(data.read() if hasattr(data, "read") else bytes(data or b""))
            response.status_code = 204
            response._content = b""
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests_module.adapters.HTTPAdapter, "send", send)
    client = WorkspaceClient(host="http://127.0.0.1:1", token="fake")
    store = _volume_store(lock_coordinator=InProcessLocks(), workspace_client=client)
    store._stream_copy(store._join(".trash", "big"), store._join(".trash-kept", "big"))
    assert b"".join(uploaded) == body, "every byte reached the upload"


def test_a_listing_charges_every_page_the_transport_makes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each listing page consumes the step's call budget: over the real
    # WorkspaceClient with a faked transport, a directory served one entry
    # per page costs as many budget units as transport requests.
    import requests as requests_module
    from databricks.sdk import WorkspaceClient

    from tests.stores.fake_databricks_files import InProcessLocks

    pages = {
        None: (["note-a"], "t1"),
        "t1": (["note-b"], "t2"),
        "t2": (["note-c"], None),
    }
    transport: list[str] = []

    def fake_request(session, method, url, **kwargs):  # type: ignore[no-untyped-def]
        transport.append(url)
        response = requests_module.Response()
        response.status_code = 404
        response.headers["Content-Type"] = "application/json"
        response._content = b'{"error_code": "NOT_FOUND", "message": "nothing here"}'
        token = (kwargs.get("params") or {}).get("page_token")
        if "/api/2.0/fs/directories" in url and token in pages:
            entries, next_token = pages[token]
            body: dict = {"contents": [{"name": name, "is_directory": False} for name in entries]}
            if next_token is not None:
                body["next_page_token"] = next_token
            response.status_code = 200
            response._content = json.dumps(body).encode("utf-8")
        return response

    monkeypatch.setattr(requests_module.Session, "request", fake_request)
    client = WorkspaceClient(host="http://127.0.0.1:1", token="fake")
    store = _volume_store(lock_coordinator=InProcessLocks(), workspace_client=client)
    budget = volume_module._CallBudget(10)
    store._drain_budget.state = budget
    try:
        entries = store._list_directory(store._join(".trash"), bound=32)
    finally:
        store._drain_budget.state = None
    assert [name for name, _, _ in entries] == ["note-a", "note-b", "note-c"]
    listing_requests = [url for url in transport if "/api/2.0/fs/directories" in url]
    assert len(listing_requests) == 3, listing_requests
    assert 10 - budget.left == 3, "every page charged its own call"


def test_a_drain_steps_whole_sdk_trace_stays_under_its_call_budget() -> None:
    # Every Files API call a step makes — the trash listing, the note's
    # download and validation, the subtree's walk, the note's write-back,
    # failed directory deletions and SDK upload retries — spends one of the
    # step's call budget, so the trace a step leaves never exceeds it,
    # however the budget is sized, and the cleanup still finishes.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("docs")
    handle.create_json("docs/a.json", {"n": 1})
    handle.delete_tree("docs")
    for total in (5, 6, 12):
        pending = [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]
        if not pending:
            handle.mkdirs("docs")
            handle.create_json("docs/a.json", {"n": 1})
            handle.delete_tree("docs")
        files.reset_calls()
        store._drain_step(budget=10, reads=total, notes=1)
        assert len(files.calls) <= total, (total, files.calls)
    _drain_all(store)
    assert not [
        p for p in files.tree() if f"/spaces/{space.id}/files/docs" in p and "/.p/" not in p
    ]

    # A reference-index-shaped tree — guard directories each holding a few
    # entries, deeper than the flat case — also stays inside the budget,
    # for both a space deletion and a user-scope deletion.
    def guarded_tree(handle) -> None:  # type: ignore[no-untyped-def]
        handle.mkdirs("refs/g0/rules/x")
        for number in range(4):
            handle.create_json(f"refs/g0/rules/x/{number}.json", {"n": number})
        handle.mkdirs("refs/g0/retired")
        for number in range(4):
            handle.create_json(f"refs/g0/retired/{number}.json", {"n": number})

    for scope_kind in ("space", "user"):
        if scope_kind == "space":
            doomed = store.create(ALICE, "Index")
            guarded_tree(store.space_files(doomed.id))
            assert store.delete(doomed.id) is True
        else:
            doomed_user = store.user_files("index@example.com")
            guarded_tree(doomed_user)
            store.delete_user_files("index@example.com")
        for total in (12, 22):
            if not [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]:
                break  # drained within an earlier budget
            files.reset_calls()
            store._drain_step(budget=10, reads=total, notes=1)
            assert len(files.calls) <= total, (scope_kind, total, files.calls)
        _drain_all(store)
        assert not [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]

    # A failing directory delete and an upload retry are calls too: their
    # attempts are recorded and spend the budget, and the cleanup still
    # finishes. The upload fault lands on the frontier write itself - the
    # note's re-upload inside the trash directory.
    doomed = store.create(ALICE, "Flaky")
    handle = store.space_files(doomed.id)
    handle.mkdirs("docs/a/b/c")
    handle.create_json("docs/a/b/c/x.json", {"n": 1})
    handle.create_json("docs/a/b/c/y.json", {"n": 2})
    handle.delete_tree("docs")
    files.directory_delete_failures = 4
    files.unreported_uploads = 2
    for total in (6, 8, 22):
        if not [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]:
            break
        files.reset_calls()
        store._drain_step(budget=10, reads=total, notes=1)
        assert len(files.calls) <= total, (total, files.calls)
    _drain_all(store)
    # Both faults fired: the retries and re-listings they forced were real.
    assert files.directory_delete_failures == 0, "the injected delete failures never ran"
    assert files.unreported_uploads == 0, "the injected upload faults never ran"
    assert not [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]
    assert not [p for p in files.tree() if f"/spaces/{doomed.id}/files/docs" in p]


def test_maintenance_follows_the_off_and_on_of_its_live_flag() -> None:
    """Maintenance is the store's own live gate, separate from serving.

    While the flag is off, a committed operation runs no cleanup step — no
    Files API call on the trash, no lock session — and a live transition to
    on resumes the cleanup through the natural committed-write trigger (the
    outermost record lock's exit), not only an explicit drain.
    """
    serving = {"on": False}
    store, files, _ = make_volume_space_store(maintain=lambda: serving["on"])
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("data/old")
    handle.create_json("data/old/x.json", {"n": 1})
    handle.delete_tree("data/old")  # a pending note, the space stays live
    # With the flag off, a committed record write runs no cleanup step.
    files.reset_calls()
    serving["on"] = False
    with handle.exclusive("records/r1") as got:
        assert got
        handle.create_json("data/y.json", {"n": 2})
    assert not any("/.trash/" in call for call in files.calls)
    # The live transition: the same committed write resumes the cleanup
    # through its natural trigger, the outermost lock's exit.
    serving["on"] = True
    with handle.exclusive("records/r2") as got:
        assert got
        handle.create_json("data/z.json", {"n": 3})
    assert any("/.trash/" in call for call in files.calls)
    assert handle.read_json("data/y.json") == {"n": 2}
    # That step drained the small pending tree and its note.
    assert not [path for path in files.tree() if "/files/data/old" in path]
    assert not [p for p, e in files.tree().items() if "/.trash/" in p and not e.is_directory]
    # Off again: the deletion of a whole space still commits, only its
    # cleanup waits for the flag.
    serving["on"] = False
    doomed = store.create(ALICE, "Doomed")
    doomed_files = store.space_files(doomed.id)
    doomed_files.mkdirs("data")
    doomed_files.create_json("data/w.json", {"n": 1})
    assert store.delete(doomed.id) is True
    assert store.get(doomed.id) is None
    assert [
        path
        for path, entry in files.tree().items()
        if not entry.is_directory and f"/spaces/{doomed.id}/" in path
    ]
    _drain_all(store)
    assert not [
        path
        for path, entry in files.tree().items()
        if not entry.is_directory and f"/spaces/{doomed.id}/" in path
    ]


def test_cleanup_runs_once_per_request_after_its_outermost_write(
    monkeypatch: pytest.MonkeyPatch, coordination: dict
) -> None:
    # The piggybacked cleanup is a per-request cost: the outermost
    # successful write runs exactly one bounded step — a nested lock's exit
    # and a failed acquisition run none. The outcomes are the pending
    # note, the retained content and the SDK trace.
    store, files = _store_on(coordination, maintain=True)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("data/old")
    handle.create_json("data/old/x.json", {"n": 1})
    handle.delete_tree("data/old")  # one pending note, the space stays live

    def notes_left() -> list[str]:
        return [
            path
            for path, entry in files.tree().items()
            if "/.trash/" in path and not entry.is_directory
        ]

    def docs_left() -> list[str]:
        return [path for path in files.tree() if "/files/data/old" in path]

    assert notes_left() and docs_left()
    # A nested successful lock pair: the inner exit cleans nothing, the
    # outermost exit drains exactly one bounded step — measured by the
    # trace it leaves, not by any internal hook.
    files.reset_calls()
    with handle.exclusive("records/r1") as outer:
        assert outer
        with handle.exclusive("records/r1") as inner:
            assert inner
            handle.create_json("data/y.json", {"n": 2})
        assert not any("/.trash/" in call for call in files.calls), (
            "the inner exit must not run cleanup"
        )
        assert docs_left(), "the tree stands while the step has not run"
    assert any("/.trash/" in call for call in files.calls), "the outer exit ran one step"
    assert len(files.calls) <= volume_module._DRAIN_PIGGYBACK_READS
    assert handle.read_json("data/y.json") == {"n": 2}  # the write stands

    # A failed acquisition runs nothing, even at the outermost exit.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.05)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with store._name_lock(handle._scope, "records/r1", query_name="hold", timeout_s=10):
            held.set()
            release.wait(10)

    thread = _start(holder, release)
    assert held.wait(10)
    files.reset_calls()
    before = notes_left()
    with handle.exclusive("records/r1") as got:
        assert got is False
    assert not any("/.trash/" in call for call in files.calls), "no cleanup ran"
    assert notes_left() == before, "the pending note is untouched"
    release.set()
    thread.join(10)
    with handle.exclusive("records/r1") as got:
        assert got is True, "the lock comes back once its holder releases it"

    # Sequential scopes in one request share the request's single step:
    # the route wrapper installs a "drained" box before running the
    # handler, and the store checks and sets it. Only the first scope's
    # exit lists the trash; the later ones run no SDK call at all.
    from omnigent.stores.space_store import request_cleanup_state

    token = request_cleanup_state.set({"drained": False})
    try:
        files.reset_calls()
        with handle.exclusive("records/r1") as first:
            assert first
        trash_lists = [
            call for call in files.calls if call.startswith("list:") and "/.trash" in call
        ]
        assert len(trash_lists) == 1, "the request's first scope ran one step"
        files.reset_calls()
        with handle.exclusive("records/r2") as second:
            assert second
        with handle.exclusive("records/r3") as third:
            assert third
        assert files.calls == [], "the request's later scopes added no calls"
    finally:
        request_cleanup_state.reset(token)
    # Outside a request — no box — each scope runs its own step.
    files.reset_calls()
    with handle.exclusive("records/r4") as scope:
        assert scope
    trash_lists = [call for call in files.calls if call.startswith("list:") and "/.trash" in call]
    assert len(trash_lists) == 1, "a scope outside a request still gets its step"
    thread.join(10)


def test_a_backlog_of_notes_never_stalls_the_piggyback() -> None:
    # A backlog larger than one step's note cap drains through ordinary writes.
    store, files, _ = make_volume_space_store(maintain=True)
    handles = []
    for number in range(17):
        handle = store.space_files(store.create(ALICE, f"Wide {number}").id)
        handle.mkdirs("data")
        handle.create_json("data/x.json", {"n": number})
        handles.append(handle)
    # Record deletes go through delete_tree, which notes without draining.
    for handle in handles:
        handle.delete_tree("data")
    assert len([path for path, _ in files.tree().items() if "/.trash/" in path]) >= 16

    writes = 0
    while True:
        store.delete(store.create(ALICE, "Scratch").id)
        writes += 1
        content = [
            path
            for path, entry in files.tree().items()
            if not entry.is_directory and "/data/x.json" in path
        ]
        notes = [
            path
            for path, entry in files.tree().items()
            if "/.trash/" in path and not entry.is_directory
        ]
        if not content and not notes:
            break
        assert writes < 300, "the backlog never drained"
    assert writes > 1  # the piggyback budget really bounded each step


def test_a_pointer_is_read_once_per_probe_with_read_outcomes_intact() -> None:
    # After a delete and a re-creation, a scope's operations consult the
    # covering pointers: each pointer is read exactly once per snapshot —
    # one listing of its marker folder is both its presence and its
    # generation — and the reads answer what the tree is, not what it was.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("docs")
    handle.create_json("docs/a.json", {"n": 1})
    handle.delete_tree("docs")
    with pytest.raises(NotFound):
        handle.read_json("docs/a.json")
    handle.mkdirs("docs")
    handle.create_json("docs/a.json", {"n": 2})
    assert handle.read_json("docs/a.json") == {"n": 2}

    files.reset_calls()
    assert handle.read_json("docs/a.json") == {"n": 2}
    kinds = {"download", "get_metadata", "list"}
    pointer_calls = [
        call for call in files.calls if "/.p/" in call and call.split(":", 1)[0] in kinds
    ]
    # The two covering slots — docs (present) and docs/a.json's own (absent)
    # — are each read once, by a listing, and never by a metadata probe.
    assert len(pointer_calls) == 2
    assert all(call.startswith("list:") for call in pointer_calls)
    assert handle.list_paths("docs") == ["a.json"]

    # A missing path after an unrelated deletion: the wave's own answer for
    # an address is the only directory probe that address gets — the
    # record-create hot path probes up to 64 slots, so a repeated metadata
    # read per slot would multiply.
    handle.mkdirs("data")
    handle.create_json("data/other.json", {"n": 3})
    handle.mkdirs("data/old")
    handle.create_json("data/old/x.json", {"n": 1})
    handle.delete_tree("data/old")
    files.reset_calls()
    with pytest.raises(NotFound):
        handle.read_json("data/missing.json")
    metadata = [
        call
        for call in files.calls
        if call.startswith("get_directory_metadata:") and "/.p" not in call
    ]
    assert len(metadata) == 1, metadata  # the file's own address, once
    assert metadata == [
        f"get_directory_metadata:{VOLUME_ROOT}/spaces/{space.id}/files/data/missing.json"
    ]


def test_a_listing_costs_no_more_with_a_long_deletion_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Hold the live entry count and the page size fixed while fully drained
    # deletions accumulate: the pointer mirror keeps every historical
    # pointer forever, but a listing probes only the pointers its physical
    # entries name, so the answer and the work stay history-independent.
    monkeypatch.setattr(volume_module, "_DRAIN_REMOVALS_PER_STEP", 64)
    store, files, _ = make_volume_space_store(maintain=True)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("docs/live")
    handle.create_json("docs/keep.json", {"n": 1})
    # Each retired generation is a distinct name, so the scope's pointer
    # mirror grows one historical pointer per delete, and the retained live
    # directory keeps its own pointer probe in the listing.
    retired = 0
    work_by_history: dict[int, int] = {}
    for history in (9, 49, 199):
        while retired < history:
            handle.mkdirs(f"docs/gone{retired}")
            handle.create_json(f"docs/gone{retired}/a.json", {"n": 1})
            handle.delete_tree(f"docs/gone{retired}")
            _drain_all(store)
            retired += 1
        mark = len(files.calls)
        page, more = handle.list_page("docs", after=None, limit=2)
        work_by_history[history] = len(files.calls[mark:])
        assert page == ["keep.json", "live"] and more is False
        assert handle.list_paths("docs") == ["keep.json", "live"]
    assert len(set(work_by_history.values())) == 1, work_by_history


def test_a_listing_racing_a_space_delete_never_answers_a_partial_tree() -> None:
    # A listing sees the space live while another instance
    # deletes it, cleanup removes its files, and the paused listing resumes.
    # The post-read check re-reads the space's metadata — a whole-space
    # delete commits without advancing a pointer — so the answer is the
    # pre-delete tree or NotFound, never a partially drained directory.
    store, files, _ = make_volume_space_store(maintain=True)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("docs")
    for number in range(6):
        handle.create_json(f"docs/f{number}.json", {"n": number})

    # Pause the listing after its content read: the first liveness probe
    # and the content listing run in the probe wave, and the pause holds
    # the final liveness recheck until the delete commits and cleanup
    # drains, so the fence — not the initial read — must answer NotFound.
    seen = {"liveness": 0, "content": 0}
    paused = threading.Event()
    proceed = threading.Event()

    def pause_before_the_fence(path: str) -> None:
        if proceed.is_set() or not path.endswith("space.json"):
            return
        seen["liveness"] += 1
        if seen["liveness"] == 2:
            seen["content"] = len(
                [c for c in files.calls if c.startswith("list:") and c.endswith("/files/docs")]
            )
            paused.set()
            proceed.wait(10)

    files._gated = pause_before_the_fence  # type: ignore[method-assign]
    listed: list = []

    def lister() -> None:
        try:
            listed.append(("listed", handle.list_paths("docs")))
        except NotFound as error:
            listed.append(("not_found", error))

    thread = _start(lister, proceed)
    assert paused.wait(10)
    # The content read happened and saw the whole tree; the fence has not run.
    assert seen["content"] == 1
    assert store.delete(space.id) is True
    _drain_all(store)
    assert not [
        path
        for path, entry in files.tree().items()
        if not entry.is_directory and f"/spaces/{space.id}/" in path
    ]
    proceed.set()
    thread.join(10)
    assert listed[0][0] == "not_found"

    # The batch re-check carries the same liveness probe.
    results = handle.list_paths_batch(["docs"])
    assert all(isinstance(result.error, NotFound) for result in results)
