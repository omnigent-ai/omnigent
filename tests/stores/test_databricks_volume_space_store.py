"""DatabricksVolumeSpaceStore: the volume and coordination mechanics.

The store's contract runs in ``test_space_store.py`` against this store too;
these are the mechanics only it has: create-only uploads over the Files API
(including the SDK's failing-logger collision), the deferred drain and its
tombstone watermark, the tombstone a deleted user scope keeps, exclusive()
timeouts and re-entrancy, one lock session per thread however deep the
nesting, client-side sorting, races placed with the fake's call gates, and —
when a real Postgres is reachable — the advisory locks themselves.
"""

from __future__ import annotations

import threading
import time

import pytest

import omnigent.stores.space_store.databricks_volume as volume_module
from omnigent.stores.space_store import Conflict, CorruptData, NotFound, SpaceStore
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
        with store._hold_exclusive_path(scope, segments, query_name="file_delete") as held:
            assert held
            arrived.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    assert arrived.wait(10)
    return release, thread


# ── Construction ───────────────────────────────────────────


def test_construction_needs_postgres_or_a_coordinator() -> None:
    from sqlalchemy import create_engine

    from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore

    with pytest.raises(ValueError, match="database or lock coordinator"):
        DatabricksVolumeSpaceStore("dbfs:/Volumes/test/main/spaces")
    with pytest.raises(ValueError, match="PostgreSQL advisory locks"):
        DatabricksVolumeSpaceStore(
            "dbfs:/Volumes/test/main/spaces", engine=create_engine("sqlite:///:memory:")
        )
    with pytest.raises(ValueError, match="PostgreSQL advisory locks"):
        DatabricksVolumeSpaceStore("dbfs:/Volumes/test/main/spaces", db_uri="sqlite:///:memory:")


def test_construction_touches_no_storage() -> None:
    _, files, _ = make_volume_space_store(maintain=True)
    assert files.calls == []
    _, quiet_files, _ = make_volume_space_store(maintain=False)
    assert quiet_files.calls == []


def test_maintenance_follows_a_live_flag() -> None:
    # The flag is read each time, so turning the feature off stops the cleanup.
    on = {"spaces": True}
    store, files, _ = make_volume_space_store(maintain=lambda: on["spaces"])
    space_id = _space_with_files(store, 3)
    assert any(path.endswith("00.json") for path in files.tree())

    assert store.delete(space_id) is True
    while store._drain_step():
        pass
    assert not [path for path in files.tree() if f"/{space_id}/" in path]

    on["spaces"] = False
    other = _space_with_files(store, 3)
    assert store.delete(other) is True
    # The deletion stands; only its cleanup waits for the flag.
    assert store.get(other) is None
    assert [path for path in files.tree() if f"/{other}/" in path]


# ── Files API collisions ───────────────────────────────────


def test_a_collision_the_sdk_reports_as_a_logger_failure_still_conflicts() -> None:
    # Some SDK versions fail reporting a lost create race with a TypeError from
    # the request logger; the file the winner wrote decides the outcome.
    store, _, _ = make_volume_space_store(upload_conflict_raises=TypeError)
    files = store.space_files(store.create(ALICE, "Board").id)
    files.mkdirs("data")
    files.create_json("data/x.json", {"n": 1})
    with pytest.raises(Conflict):
        files.create_json("data/x.json", {"n": 2})
    assert files.read_json("data/x.json") == {"n": 1}


def test_a_logger_failure_that_left_no_file_is_retried() -> None:
    store, files_api, _ = make_volume_space_store()
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    real_upload = files_api.upload
    once = {"failed": False}

    def failing_upload(path: str, contents: object, *, overwrite: bool = False) -> None:
        if not once["failed"] and path.endswith("x.json"):
            once["failed"] = True
            raise TypeError("the request logger failed")
        real_upload(path, contents, overwrite=overwrite)

    files_api.upload = failing_upload
    handle.create_json("data/x.json", {"n": 1})
    assert handle.read_json("data/x.json") == {"n": 1}


def test_a_directory_in_the_way_matches_the_local_store() -> None:
    store, _, _ = make_volume_space_store()
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data/sub")
    with pytest.raises(Conflict, match="already exists"):
        handle.create_json("data/sub", {"n": 1})
    with pytest.raises(CorruptData, match="found a directory"):
        handle.read_json("data/sub")


def test_listings_come_back_name_sorted() -> None:
    # The Files API lists files before directories, neither group by name.
    store, _, _ = make_volume_space_store()
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    handle.create_json("data/m.json", {})
    handle.create_json("data/a.json", {})
    handle.mkdirs("data/zdir")
    handle.create_json("data/b.json", {})
    assert handle.list_paths("data") == ["a.json", "b.json", "m.json", "zdir"]
    page, more = handle.list_page("data", after="a.json", limit=2)
    assert page == ["b.json", "m.json"] and more


# ── Races, placed with the fake's call gates ──────────────


def test_a_rename_racing_a_delete_cannot_resurrect_the_space(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The rename holds the scope's shared lock from before its read to after
    # its write, so a delete in between answers busy instead of sliding in.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    store, files_api, _ = make_volume_space_store(maintain=False)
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

    thread = threading.Thread(target=renamer)
    thread.start()
    assert arrived.wait(10)
    with pytest.raises(Conflict, match="busy"):
        store.delete(space.id)
    resume.set()
    thread.join(10)
    assert renamed["result"] is not None
    # The delete that waited out goes on to remove the renamed space.
    assert store.delete(space.id) is True
    while store._drain_step():
        pass
    assert store.get(space.id) is None


def test_a_page_racing_a_create_keeps_the_new_spaces_marker() -> None:
    # A create between its marker and its metadata must not have its marker
    # repaired away, or its owner would never see the new space.
    store, files_api, _ = make_volume_space_store(maintain=False)
    store.create(ALICE, "Existing")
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

    thread = threading.Thread(target=creator)
    thread.start()
    assert arrived.wait(10)
    assert [space.name for space in store.list_owned_page(ALICE, limit=10)[0]] == ["Existing"]
    resume.set()
    thread.join(10)
    space = created["space"]
    assert store.get(space.id) is not None
    # Owner pages order by marker name, not creation.
    names = sorted(entry.name for entry in store.list_owned_page(ALICE, limit=10)[0])
    assert names == ["Existing", "New"]


def test_a_stale_marker_older_than_the_grace_is_repaired() -> None:
    from omnigent.stores.space_store import _user_key

    store, files_api, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    store.delete(space.id)
    key = _user_key(ALICE, None)
    # A stopped deletion leaves the marker behind, aged past the grace.
    files_api.write_raw(
        f"{VOLUME_ROOT}/owners/{key}/s00000000/{space.id}",
        b"",
        last_modified_ms=1,
    )
    assert store.list_owned_page(ALICE, limit=10) == ([], None)
    assert store.owns_any(ALICE) is False


# ── Deletion and the deferred drain ────────────────────────


def test_a_deleted_space_refuses_work_while_its_files_wait_to_drain() -> None:
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("data")
    handle.create_json("data/x.json", {"n": 1})

    assert store.delete(space.id) is True
    # The space is gone at once; its files are still in the volume, undrained.
    assert any(path.endswith("data/x.json") for path in files.tree())
    with pytest.raises(NotFound, match="Space not found"):
        handle.create_json("data/y.json", {"n": 2})
    with pytest.raises(NotFound):
        handle.read_json("data/x.json")
    with pytest.raises(NotFound):
        handle.list_paths("data")

    while store._drain_step():
        pass
    assert not any(f"/spaces/{space.id}/" in path for path in files.tree())


def test_a_delete_that_fails_leaves_no_note_and_the_space_standing() -> None:
    # The trash note goes after the committed metadata removal, so a failure
    # before it leaves a live space no drain would later destroy.
    store, files, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    real_delete = store._delete_file

    def failing_metadata_delete(path: str) -> None:
        if path.endswith("space.json"):
            raise RuntimeError("the volume refused the delete")
        real_delete(path)

    store._delete_file = failing_metadata_delete  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        store.delete(space.id)
    store._delete_file = real_delete  # type: ignore[method-assign]
    assert store.get(space.id) is not None
    assert not [path for path in files.tree() if "/.trash/" in path]
    # A note whose metadata somehow survived is dropped, not drained.
    store._note_trash(f"spaces/{space.id}", before_ms=1 << 62)
    while store._drain_step():
        pass
    assert store.get(space.id) is not None
    assert not [path for path in files.tree() if "/.trash/" in path]


def test_the_drain_removes_a_deleted_spaces_files_a_bounded_step_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(volume_module, "_DRAIN_ENTRIES_PER_STEP", 5)
    store, files, _ = make_volume_space_store()
    space_id = _space_with_files(store, 20)

    removed_per_step = []
    assert store.delete(space_id) is True  # its own step drains some of it
    left = lambda: [  # noqa: E731 — a count, not a statement
        path for path in files.tree() if f"/spaces/{space_id}/" in path
    ]
    while left():
        before = len(left())
        assert store._drain_step() <= 5
        removed_per_step.append(before - len(left()))
    assert max(removed_per_step) <= 5
    # The notes went with the last of their files.
    assert not [path for path in files.tree() if ".trash/" in path]


def test_drain_notes_are_held_one_instance_at_a_time() -> None:
    # Replicas share the volume; a note one holds is skipped, not raced.
    store, files, locks = make_volume_space_store(maintain=False)
    from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore

    other = DatabricksVolumeSpaceStore(
        VOLUME_URI, lock_coordinator=locks, workspace_client=FakeWorkspaceClient(files)
    )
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

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(10)
    # The other store's step leaves the held note's files entirely alone.
    left = list(store._list_directory(store._join(".trash")))
    other._drain_step()
    assert sorted(name for name, _, _ in store._list_directory(store._join(".trash"))) == sorted(
        name for name, _, _ in left
    )
    release.set()
    thread.join(10)


def test_a_resurrected_user_scope_keeps_its_new_files_through_the_drain() -> None:
    store, files, _ = make_volume_space_store(maintain=False)
    handle = store.user_files(ALICE)
    handle.mkdirs("shelf/pins")
    handle.create_json("shelf/pins/all.json", {"items": []})
    # The fake's clock is instant, so age the old file past the tombstone: on
    # the real API the last write lands a round trip before the tombstone,
    # which the watermark's strict comparison keeps ordered.
    old = f"{VOLUME_ROOT}/users/{store._user_dir_name(ALICE, None)}/shelf/pins/all.json"
    files.write_raw(old, b'{"items": []}', last_modified_ms=1)

    store.delete_user_files(ALICE)
    with pytest.raises(NotFound):
        handle.list_paths("shelf")

    # The scope is reborn by a mkdirs, and the new write is newer than the tombstone.
    handle.mkdirs("shelf/pins")
    handle.create_json("shelf/pins/new.json", {"items": [1]})
    assert handle.read_json("shelf/pins/new.json") == {"items": [1]}

    while store._drain_step():
        pass
    assert handle.read_json("shelf/pins/new.json") == {"items": [1]}
    with pytest.raises(NotFound):
        handle.read_json("shelf/pins/all.json")
    # A repeated deletion rewrites the tombstone, and the drain keeps it.
    key = store._user_dir_name(ALICE, None)
    store.delete_user_files(ALICE)
    while store._drain_step():
        pass
    assert f"{VOLUME_ROOT}/users/{key}/.deleted" in files.tree()


# ── exclusive() and busy writers ───────────────────────────


def test_exclusive_yields_false_after_its_wait_and_comes_back_after_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    store, _, _ = make_volume_space_store()
    handle = store.space_files(store.create(ALICE, "Board").id)
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with handle.exclusive("lifecycle") as got:
            assert got
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(10)
    with handle.exclusive("lifecycle") as got:
        assert got is False
    release.set()
    thread.join(10)
    with handle.exclusive("lifecycle") as got:
        assert got is True


def test_exclusive_is_reentrant_and_covers_work_inside_it() -> None:
    store, _, _ = make_volume_space_store()
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    with handle.exclusive("records/c1") as got:
        assert got is True
        with handle.exclusive("records/c1") as nested:
            assert nested is True
        # Work under the held lock must not wait on itself.
        handle.create_json("data/c1.json", {"n": 1})
    assert handle.read_json("data/c1.json") == {"n": 1}


def test_nested_holds_take_one_session_per_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A record lock with a write inside it, as a document write does: the
    # nested hold runs in the thread's open session, not another connection.
    store, _, locks = make_volume_space_store(maintain=False)
    opened = []
    real_open = locks.open_lease

    def counting_open(query_name: str):  # type: ignore[no-untyped-def]
        opened.append(query_name)
        return real_open(query_name)

    locks.open_lease = counting_open  # type: ignore[method-assign]
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    opened.clear()
    with handle.exclusive("records/r1") as got:
        assert got
        handle.create_json("data/r1.json", {"n": 1})
        handle.create_json("data/r2.json", {"n": 2})
    assert opened == ["lock_space_scope"]


def test_a_writer_locked_out_of_a_deleting_directory_answers_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    store, _, _ = make_volume_space_store()
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    release, thread = _holder(store, handle._scope, ("data",))

    with pytest.raises(Conflict, match="busy"):
        handle.create_json("data/x.json", {"n": 1})
    with pytest.raises(Conflict, match="busy"):
        handle.read_json("data/x.json")
    with pytest.raises(Conflict, match="busy"):
        handle.list_paths("data")
    with pytest.raises(Conflict, match="busy"):
        handle.delete_tree("data")
    release.set()
    thread.join(10)
    handle.create_json("data/x.json", {"n": 1})


def test_busy_deletions_answer_conflict_not_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A lock left untaken must fail the caller's answer, not report done work.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    store, _, _ = make_volume_space_store(maintain=False)
    space_id = _space_with_files(store, 2)
    handle = store.space_files(space_id)
    release, thread = _holder(store, handle._scope, ("data",))

    with pytest.raises(Conflict, match="busy"):
        store.delete(space_id)
    assert store.get(space_id) is not None
    with pytest.raises(Conflict, match="busy"):
        handle.delete_tree("data")
    release.set()
    thread.join(10)
    user = store.user_files(ALICE)
    user.mkdirs("shelf")
    user.create_json("shelf/pins.json", {"items": []})
    release, thread = _holder(store, user._scope, ("shelf",))
    with pytest.raises(Conflict, match="busy"):
        store.delete_user_files(ALICE)
    release.set()
    thread.join(10)
    # Nothing was deleted while the lock was out.
    assert user.read_json("shelf/pins.json") == {"items": []}


def test_delete_tree_keeps_its_locks_session_alive_and_fails_when_it_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data/big")
    for number in range(volume_module._DRAIN_CONCURRENCY + 3):
        handle.create_json(f"data/big/{number:03d}.json", {"n": number})

    kept_alive = {"count": 0}

    class CountingLease:
        def keepalive(self) -> None:
            kept_alive["count"] += 1

    real_lease = store._current_lease
    monkeypatch.setattr(store, "_current_lease", lambda: CountingLease(), raising=False)
    handle.delete_tree("data/big")
    assert kept_alive["count"] > 0
    monkeypatch.setattr(store, "_current_lease", real_lease, raising=False)

    # A session lost mid-deletion stops the deletion instead of continuing
    # without its lock.
    handle.mkdirs("data/big")
    for number in range(volume_module._DRAIN_CONCURRENCY + 3):
        handle.create_json(f"data/big/{number:03d}.json", {"n": number})

    class DyingLease:
        def keepalive(self) -> None:
            raise RuntimeError("the session was closed")

    monkeypatch.setattr(store, "_current_lease", lambda: DyingLease(), raising=False)
    with pytest.raises(Conflict, match="lock was lost"):
        handle.delete_tree("data/big")
    monkeypatch.setattr(store, "_current_lease", real_lease, raising=False)
    # The part already removed stays removed; the rest remains, still guarded.
    left = handle.list_paths("data/big")
    assert len(left) > 0 and len(left) < volume_module._DRAIN_CONCURRENCY + 3


# ── Real Postgres advisory locks ────────────────────────────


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

        thread = threading.Thread(target=holder)
        thread.start()
        assert held.wait(10)
        contender = locks.open_lease("lock")
        try:
            assert contender.acquire([(key, True)], timeout_s=0.2) is False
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

            thread = threading.Thread(target=reader)
            thread.start()
            both.wait()
            thread.join(10)
        finally:
            lease.close()
    finally:
        engine.dispose()


def test_a_store_over_real_postgres_locks_keeps_the_contract(db_uri: str) -> None:
    engine = _postgres_engine(db_uri)
    try:
        from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore

        store = DatabricksVolumeSpaceStore(
            "dbfs:/Volumes/test/main/spaces",
            engine=engine,
            workspace_client=FakeWorkspaceClient(),
        )
        space = store.create(ALICE, "Board")
        files = store.space_files(space.id)
        files.mkdirs("data")
        files.create_json("data/x.json", {"n": 1})
        assert store.get(space.id) is not None
        assert store.list_owned_page(ALICE, limit=10)[0][0].id == space.id
        assert files.read_json("data/x.json") == {"n": 1}
        # A record lock with a write inside it takes the thread's one session.
        with files.exclusive("records/r1") as got:
            assert got
            files.create_json("data/r1.json", {"n": 1})
        assert store.delete(space.id) is True
        while store._drain_step():
            pass
        assert store.get(space.id) is None
    finally:
        engine.dispose()


def test_concurrent_locked_writes_share_one_pool_of_sessions(db_uri: str) -> None:
    # Each thread holds one connection for its whole record-lock-plus-write,
    # however deep the nesting inside it, so the lock pool serves them all.
    engine = _postgres_engine(db_uri)
    try:
        from concurrent.futures import ThreadPoolExecutor

        from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore

        store = DatabricksVolumeSpaceStore(
            "dbfs:/Volumes/test/main/spaces",
            engine=engine,
            workspace_client=FakeWorkspaceClient(),
        )
        space = store.create(ALICE, "Board")
        files = store.space_files(space.id)
        files.mkdirs("data")
        barrier = threading.Barrier(volume_module._LOCK_POOL_SIZE, timeout=10)

        def writer(number: int) -> None:
            with files.exclusive(f"records/r{number}") as got:
                assert got
                barrier.wait()
                files.create_json(f"data/r{number}.json", {"n": number})

        with ThreadPoolExecutor(max_workers=volume_module._LOCK_POOL_SIZE) as pool:
            list(pool.map(writer, range(volume_module._LOCK_POOL_SIZE)))
        assert len(files.list_paths("data")) == volume_module._LOCK_POOL_SIZE
    finally:
        engine.dispose()


# ── Batched reads ─────────────────────────────────────────


def test_a_batch_reads_its_paths_together_under_one_session() -> None:
    # A window's calls are all in flight at once — none proceeds before every
    # other has arrived — and the whole batch holds one lock session, not one
    # per path.
    store, files_api, locks = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data/cards")
    for number in range(3):
        handle.create_json(f"data/cards/c{number}.json", {"n": number})
    arrived, resume = files_api.gate_calls("data/cards/", count=3)
    opened: list[str] = []
    real_open = locks.open_lease

    def counting_open(query_name: str):  # type: ignore[no-untyped-def]
        opened.append(query_name)
        return real_open(query_name)

    locks.open_lease = counting_open  # type: ignore[method-assign]

    results: list = []

    def reader() -> None:
        results.append(
            handle.read_json_batch([f"data/cards/c{number}.json" for number in range(3)])
        )

    thread = threading.Thread(target=reader)
    thread.start()
    assert arrived.wait(5), "the batch's reads never flew together"
    resume.set()
    thread.join(10)
    assert [(result.value, result.error) for result in results[0]] == [
        ({"n": number}, None) for number in range(3)
    ]
    # One session for the batch of three paths.
    assert opened == ["read_space_files_batch"]
    listings = handle.list_paths_batch(["data/cards", "data/missing"])
    assert [(listing.value, type(listing.error)) for listing in listings] == [
        ([f"c{number}.json" for number in range(3)], type(None)),
        (None, NotFound),
    ]


def test_a_deleted_space_refuses_every_path_of_a_batch() -> None:
    store, _, _ = make_volume_space_store(maintain=False)
    space = store.create(ALICE, "Board")
    handle = store.space_files(space.id)
    handle.mkdirs("data/cards")
    handle.create_json("data/cards/one.json", {"n": 1})
    assert store.delete(space.id) is True

    reads = handle.read_json_batch(["data/cards/one.json", "data/missing.json", "data/cards"])
    assert [type(result.error) for result in reads] == [NotFound, NotFound, NotFound]
    listings = handle.list_paths_batch(["data/cards", "data"])
    assert all(isinstance(listing.error, NotFound) for listing in listings)


def test_a_locked_out_batch_reports_busy_for_each_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One untakeable lock answers busy for every valid path, as each read alone
    # would; an invalid path still reports its own refusal.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.2)
    from omnigent.stores.space_store import InvalidInput

    store, _, _ = make_volume_space_store(maintain=False)
    handle = store.space_files(store.create(ALICE, "Board").id)
    handle.mkdirs("data")
    release, thread = _holder(store, handle._scope, ("data",))

    results = handle.read_json_batch(["data/a.json", "data/b.json", "../escape.json"])
    assert [type(result.error) for result in results] == [Conflict, Conflict, InvalidInput]
    listings = handle.list_paths_batch(["data", "../escape"])
    assert [type(listing.error) for listing in listings] == [Conflict, InvalidInput]
    release.set()
    thread.join(10)

    handle.create_json("data/a.json", {"n": 1})
    reads = handle.read_json_batch(["data/a.json", "data/b.json"])
    assert reads[0].value == {"n": 1} and isinstance(reads[1].error, NotFound)


def test_the_documents_bulk_list_rides_the_native_hooks() -> None:
    # The document store's data.v1.list reads its pages through a store's
    # batch hooks when the store declares the capability; the volume store
    # does, so a page's reads fly together instead of one path at a time.
    import tests.spaces.conftest as spaces_conftest
    from tests.spaces.test_space_viewer_scope import publish

    files_api = FakeDatabricksFiles()
    locks = InProcessLocks()
    store = spaces_conftest.HookedVolumeStore(
        VOLUME_URI, lock_coordinator=locks, workspace_client=FakeWorkspaceClient(files_api)
    )
    fixture = spaces_conftest.Fixture(
        store, spaces_conftest.StoreLayout(fake=files_api, locks=locks)
    )
    service = fixture.service(1)
    app = publish(
        service,
        collections={"cards": {"type": "object", "properties": {"title": {"type": "string"}}}},
        scopes={},
    )
    for number in range(12):
        service.rpc(
            app["id"],
            app["published_revision"],
            "data.v1.create",
            {
                "collection": "cards",
                "id": f"c{number:02d}",
                "value": {"title": f"Card {number}"},
                "operation_id": f"o{number}",
            },
        )

    batched: list[int] = []
    original = spaces_conftest.HookedFiles.read_json_batch

    def counting(self, paths, *args, **kwargs):  # type: ignore[no-untyped-def]
        batched.append(len(paths))
        return original(self, paths, *args, **kwargs)

    spaces_conftest.HookedFiles.read_json_batch = counting  # type: ignore[method-assign]
    try:
        listed = service.rpc(
            app["id"],
            app["published_revision"],
            "data.v1.list",
            {"collection": "cards", "limit": 100},
        )["items"]
    finally:
        spaces_conftest.HookedFiles.read_json_batch = original  # type: ignore[method-assign]

    assert [item["id"] for item in listed] == [f"c{number:02d}" for number in range(12)]
    # The page's reads ride multi-path windows of at most eight, not one path
    # at a time.
    assert batched and max(batched) == 8 and min(batched) > 1
