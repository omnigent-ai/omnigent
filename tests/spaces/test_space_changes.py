"""The data change sequence: which collections moved since a cursor, per scope."""

from __future__ import annotations

import pytest

import omnigent.spaces.changes as changes_module
from omnigent.spaces.changes import ChangeLog
from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import Conflict, NotFound, SpaceFiles
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.spaces.conftest import ON_EACH_STORE, READ, Fixture, person
from tests.spaces.test_space_viewer_scope import call, publish

CATALOG_PROGRESS = {
    "catalog": {"type": "object", "properties": {"title": {"type": "string"}}},
    "progress": {"type": "object", "properties": {"state": {"type": "string"}}},
}


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    """The change log's wall clock: a one-element list whose value a test moves."""
    now = [1_000_000.0]
    monkeypatch.setattr(changes_module, "_wall_clock", lambda: now[0])
    return now


def settle(clock: list[float]) -> None:
    """Moves the clock past the lag window, so an earlier write is no longer re-reported."""
    clock[0] += 2 * changes_module.CHANGE_BUCKET_SECONDS


class CountingFiles(SpaceFiles):
    """Counts the reads a change log makes; everything else passes through."""

    def __init__(self, inner: SpaceFiles) -> None:
        self.inner = inner
        self.reads = 0

    def read_json(self, path: str) -> dict:
        self.reads += 1
        return self.inner.read_json(path)

    def create_json(self, path: str, value: dict) -> None:
        self.inner.create_json(path, value)

    def list_paths(self, path: str) -> list[str]:
        return self.inner.list_paths(path)

    def mkdirs(self, path: str) -> None:
        self.inner.mkdirs(path)


def changes(service: SpaceService, app: dict, since: str | None = None) -> dict:
    params = {} if since is None else {"since": since}
    return service.rpc(app["id"], app["published_revision"], "data.v1.changes", params)


def advance(service: SpaceService, app: dict, since: str | None = None) -> dict:
    """The changes since *since*, following ``more`` until the reader is caught up."""
    answer = changes(service, app, since)
    while answer["more"]:
        answer = changes(service, app, answer["cursor"])
    return answer


def test_without_a_cursor_the_answer_is_a_resync_with_a_cursor(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)

    answer = changes(owner, app)

    assert answer["resync"] is True
    assert answer["changed"] == []
    assert answer["cursor"].startswith("c2.")


def _version(service: SpaceService, app: dict, record_id: str = "c1") -> str:
    return service.rpc(
        app["id"],
        app["published_revision"],
        "data.v1.get",
        {"collection": "catalog", "id": record_id},
    )["version"]


def test_a_replace_moves_its_collection(spaces: Fixture, clock: list[float]) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    settle(clock)  # the setup create is no longer in the window this test reads
    start = changes(owner, app)["cursor"]

    call(
        owner,
        app,
        "replace",
        "catalog",
        id="c1",
        value={"title": "B"},
        if_version=_version(owner, app),
        operation_id="o2",
    )

    assert advance(owner, app, start)["changed"] == ["catalog"]


def test_a_delete_moves_its_collection(spaces: Fixture, clock: list[float]) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    settle(clock)  # the setup create is no longer in the window this test reads
    start = changes(owner, app)["cursor"]

    call(
        owner,
        app,
        "delete",
        "catalog",
        id="c1",
        if_version=_version(owner, app),
        operation_id="o2",
    )

    assert advance(owner, app, start)["changed"] == ["catalog"]


def test_reads_leave_nothing_to_read(spaces: Fixture, clock: list[float]) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    settle(clock)
    before = changes(owner, app)["cursor"]

    call(owner, app, "list", "catalog", limit=10)
    call(owner, app, "get", "catalog", id="c1")

    assert advance(owner, app, before)["changed"] == []


def test_a_refused_write_is_not_a_change_but_the_sequence_still_answers(
    spaces: Fixture, clock: list[float]
) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    stale = _version(owner, app)
    call(
        owner,
        app,
        "replace",
        "catalog",
        id="c1",
        value={"title": "B"},
        if_version=stale,
        operation_id="o2",
    )
    settle(clock)
    before = changes(owner, app)["cursor"]

    with pytest.raises(Conflict):
        call(
            owner,
            app,
            "replace",
            "catalog",
            id="c1",
            value={"title": "C"},
            if_version=stale,
            operation_id="o3",
        )

    # A version mismatch is refused before anything is written, so no note is left.
    assert advance(owner, app, before)["changed"] == []

    current = _version(owner, app)
    call(
        owner,
        app,
        "replace",
        "catalog",
        id="c1",
        value={"title": "D"},
        if_version=current,
        operation_id="o4",
    )
    assert advance(owner, app, before)["changed"] == ["catalog"]


def test_a_guarded_write_moves_the_collection_it_writes(spaces: Fixture) -> None:
    rules = [
        {"name": "one_per_title", "kind": "unique", "collection": "catalog", "fields": ["title"]}
    ]
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS, constraints=rules)
    before = changes(owner, app)["cursor"]

    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")

    assert advance(owner, app, before)["changed"] == ["catalog"]


def test_scopes_do_not_leak_between_shared_and_viewer_collections(
    spaces: Fixture, clock: list[float]
) -> None:
    owner = spaces.service(1)
    app = publish(owner)  # progress is a viewer collection, catalog is shared
    spaces.access.share(app, 2, READ)
    reader = spaces.service(2)
    owner_start = changes(owner, app)["cursor"]
    reader_start = changes(reader, app)["cursor"]

    call(reader, app, "create", "progress", id="p1", value={"state": "started"}, operation_id="r1")
    # The reader's own progress is in the reader's files, so the owner's answer omits it.
    assert advance(owner, app, owner_start)["changed"] == []
    assert advance(reader, app, reader_start)["changed"] == ["progress"]

    settle(clock)
    owner_mid = changes(owner, app)["cursor"]
    reader_mid = changes(reader, app)["cursor"]
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    # Shared data reaches every reader, and only its shared name.
    assert advance(reader, app, reader_mid)["changed"] == ["catalog"]
    assert advance(owner, app, owner_mid)["changed"] == ["catalog"]


def test_a_reader_far_behind_is_told_to_resync(spaces: Fixture, clock: list[float]) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    old = changes(owner, app)["cursor"]
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    clock[0] += (
        changes_module.CHANGE_RETENTION_BUCKETS + 1
    ) * changes_module.CHANGE_BUCKET_SECONDS

    answer = changes(owner, app, old)

    assert answer["resync"] is True
    assert answer["changed"] == []
    # The resync cursor is the current bucket, so the next read is quiet.
    assert changes(owner, app, answer["cursor"])["changed"] == []


def test_a_backlog_larger_than_one_read_is_answered_with_resync(
    spaces: Fixture, monkeypatch
) -> None:
    monkeypatch.setattr(changes_module, "CHANGE_PAGE", 2)
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    call(owner, app, "create", "progress", id="p1", value={"state": "a"}, operation_id="o2")
    call(owner, app, "create", "catalog", id="c2", value={"title": "B"}, operation_id="o3")

    answer = changes(owner, app, start)

    assert answer["resync"] is True
    assert changes(owner, app, answer["cursor"])["changed"] == []


def test_a_cursor_from_another_space_is_answered_with_resync(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    other = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    foreign = changes(owner, other)["cursor"]

    assert changes(owner, app, foreign)["resync"] is True
    assert changes(owner, app, "not-a-cursor")["resync"] is True


def test_malformed_numeric_cursor_parts_are_answered_with_resync(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    for cursor in (
        f"c2.{app['id']}.².0",
        f"c2.{app['id']}.0.²",
        f"c2.{app['id']}.-1.0",
        f"c2.{app['id']}..0",
    ):
        assert changes(owner, app, cursor)["resync"] is True


def test_a_cursor_ahead_of_the_sequence_end_is_answered_with_resync(
    spaces: Fixture, clock: list[float]
) -> None:
    owner = spaces.service(1)
    app = publish(owner)  # progress is viewer-scoped, so both sequences are read
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")

    settle(clock)
    for cursor in (f"c2.{app['id']}.999999.0", f"c2.{app['id']}.0.999999"):
        answer = changes(owner, app, cursor)
        assert answer["resync"] is True
        # The resync cursor is the current end, and writes after it are reported again.
        assert advance(owner, app, answer["cursor"])["changed"] == []
    call(owner, app, "create", "catalog", id="c2", value={"title": "B"}, operation_id="o2")
    assert advance(owner, app, answer["cursor"])["changed"] == ["catalog"]


@ON_EACH_STORE
def test_a_second_replica_over_the_same_store_sees_the_write(spaces: Fixture) -> None:
    writer = spaces.service(1)
    app = publish(writer, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(writer, app)["cursor"]
    second = SpaceService(spaces.second_store(), spaces.access, SpaceViewer(person(1)))

    call(writer, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")

    # The create's own change-log entry names the collection it moved.
    assert advance(writer, app, start)["changed"] == ["catalog"]
    # A second replica over the same storage sees the same write.
    assert advance(second, app, start)["changed"] == ["catalog"]


@ON_EACH_STORE
def test_a_write_that_fails_before_its_revision_commits_leaves_no_change(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]

    if spaces.layout.fake is not None:
        # The fault lands at the SDK: the record's own upload fails, so the
        # write stops where the commit would have happened.
        _fail_uploads(
            monkeypatch,
            spaces,
            RuntimeError("simulated crash before the record commits"),
            "data/catalog/c1/00000001.json",
        )
    else:
        # The fault lands at the filesystem: the record's own link fails.
        _fail_local_links(
            monkeypatch,
            RuntimeError("simulated crash before the record commits"),
            "data/catalog/c1/00000001.json",
        )
    with pytest.raises(RuntimeError):
        call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    monkeypatch.undo()

    # A change is noted only after its commit, so nothing is noted for this write.
    assert advance(owner, app, start)["changed"] == []
    assert call(owner, app, "get", "catalog", id="c1") is None


def test_a_change_is_noted_only_after_its_revision_commits(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]
    seen_at_note: dict = {}

    def check_commit_before_note(path: str) -> None:
        if "/.changes/" in path:
            seen_at_note["committed"] = call(owner, app, "get", "catalog", id="c1") is not None

    spaces.store.before_create = check_commit_before_note
    try:
        call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    finally:
        spaces.store.before_create = None

    assert seen_at_note["committed"] is True
    assert advance(owner, app, start)["changed"] == ["catalog"]


def test_notes_in_one_bucket_are_read_back(tmp_path, clock: list[float]) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    log = ChangeLog(store.space_files(space.id), "data")

    for collection in ("catalog", "progress", "catalog"):
        log.note(collection)

    assert log.read(ChangeLog.current_bucket()).collections == frozenset({"catalog", "progress"})


def test_a_write_stamped_a_bucket_late_is_still_reported(tmp_path, clock: list[float]) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    reader_bucket = ChangeLog.current_bucket()
    clock[0] -= changes_module.CHANGE_BUCKET_SECONDS  # the writer's clock is one bucket behind
    ChangeLog(files, "data").note("catalog")
    clock[0] += changes_module.CHANGE_BUCKET_SECONDS

    assert ChangeLog(files, "data").read(reader_bucket).collections == frozenset({"catalog"})


def test_probes_per_note_do_not_grow_with_the_history(tmp_path, clock: list[float]) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = CountingFiles(store.space_files(space.id))
    log = ChangeLog(files, "data")
    log.note("catalog")
    files.reads = 0
    log.note("catalog")
    early = files.reads
    for _ in range(300):
        log.note("catalog")
    files.reads = 0
    log.note("catalog")
    late = files.reads

    # A fixed bound: the bisection over one bucket, whatever the entries already there.
    assert early <= 12
    assert late <= 12


def test_a_note_retries_past_a_slot_another_writer_took_first(
    tmp_path, clock: list[float]
) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    writer = ChangeLog(files, "data")
    writer.note("catalog")

    # Another writer takes the next slot after this writer found the end.
    ChangeLog(files, "data").note("progress")
    real_end = writer._end
    stale_once = [True]

    def first_probe_is_stale(bucket: int) -> int:
        if stale_once[0]:
            stale_once[0] = False
            return 1
        return real_end(bucket)

    writer._end = first_probe_is_stale  # type: ignore[method-assign]
    writer.note("catalog")
    writer.note("notes")  # appended after the retry, so the contested append must have landed

    reader = ChangeLog(files, "data")
    assert reader.read(ChangeLog.current_bucket()).collections == frozenset(
        {"catalog", "progress", "notes"}
    )


def test_a_damaged_change_entry_does_not_fail_a_committed_write(
    spaces: Fixture, clock: list[float]
) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    entry = ChangeLog(spaces.store.space_files(app["id"]), "data")._path(
        ChangeLog.current_bucket(), 1
    )
    spaces.write_bytes(f"spaces/{app['id']}/files/{entry}", b"not json")

    created = call(
        owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1"
    )

    assert created["id"] == "c1"
    assert call(owner, app, "get", "catalog", id="c1") is not None


def _fail_local_links(monkeypatch: pytest.MonkeyPatch, failure: Exception, marker: str) -> None:
    """Fail the local store's commits — its file links — into paths holding
    *marker*; every other link goes through."""
    import omnigent.stores.space_store.local as local_module

    real_link = local_module.os.link

    def link(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        if marker in str(target):
            raise failure
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(local_module.os, "link", link)


def _fail_uploads(
    monkeypatch: pytest.MonkeyPatch, spaces: Fixture, failure: Exception, marker: str
) -> None:
    """Fail the volume SDK's uploads whose path contains *marker*, so the
    fault lands inside the store's own write rather than above it."""
    assert spaces.layout.fake is not None
    real_upload = spaces.layout.fake.upload

    def failing_upload(file_path: str, contents: object, *, overwrite: bool = False) -> None:
        if marker in file_path:
            raise failure
        real_upload(file_path, contents, overwrite=overwrite)

    monkeypatch.setattr(spaces.layout.fake, "upload", failing_upload)


@ON_EACH_STORE
@pytest.mark.parametrize(
    "failure",
    [Conflict("slot taken by another writer", reason="concurrent_write"), OSError("disk full")],
    ids=["slots-taken", "io-error"],
)
def test_a_note_that_loses_every_slot_after_the_commit_does_not_fail_the_write(
    spaces: Fixture, failure: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]

    if spaces.layout.fake is not None:
        # The fault lands at the SDK: every change-note upload fails, after
        # the record's own upload committed. A slot collision arrives as the
        # SDK's own error, so the store's collision translation runs; an I/O
        # failure is an SDK server error, which the store passes through.
        from databricks.sdk.errors import AlreadyExists, InternalError

        if isinstance(failure, Conflict):
            sdk_failure: Exception = AlreadyExists("slot taken by another writer")
        else:
            sdk_failure = InternalError("the files service failed")
        _fail_uploads(monkeypatch, spaces, sdk_failure, "/.changes/")
    else:
        # The fault lands at the filesystem: every change-note link fails, a
        # slot collision as the link's own FileExistsError.
        local_failure = (
            FileExistsError("slot taken by another writer")
            if isinstance(failure, Conflict)
            else failure
        )
        _fail_local_links(monkeypatch, local_failure, "/.changes/")
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    monkeypatch.undo()

    # The write committed; its change is not noted, so the periodic re-read is what delivers it.
    assert call(owner, app, "get", "catalog", id="c1") is not None
    assert advance(owner, app, start)["changed"] == []


def test_tracking_is_opt_in_so_other_roots_keep_no_change_log(tmp_path) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    untracked = ImmutableDocumentStore(files, "state", limits=StoreLimits())

    untracked.create("settings", "current", {"a": 1}, "o1", "alice@example.com")

    with pytest.raises(NotFound):
        files.list_paths("state/.changes")


def test_an_index_retirement_deletes_a_fixed_window_by_number(spaces: Fixture) -> None:
    """The rebuild's own retirement, driven directly through the real guard
    and store: the committed generation survives, exactly the four before it
    go by number — older leftovers stay until the space's own deletion — and
    nothing lists the index root."""
    from omnigent.spaces.constraints import ConstraintGuard

    app = spaces.service(1).create("Rules")
    files = spaces.store.space_files(app["id"])
    data = ImmutableDocumentStore(files, "data")
    guard = ConstraintGuard(files, "data/_guard", data, rules=[], actor=person(1))
    root = guard._index_root()
    for number in range(7):
        files.mkdirs(f"{root}/g{number}")
        files.create_json(f"{root}/g{number}/entry.json", {"n": number})

    listed: list[str] = []
    spaces.store.after_list = lambda path, entries: listed.append(path)
    try:
        guard._retire_index_generations(6)
    finally:
        spaces.store.after_list = None

    # The committed generation survives.
    assert files.read_json(f"{root}/g6/entry.json") == {"n": 6}
    # The window is exactly the four before it, each addressed by number.
    for number in range(2, 6):
        with pytest.raises(NotFound):
            files.read_json(f"{root}/g{number}/entry.json")
    # Older leftovers remain unread, not removed.
    assert files.read_json(f"{root}/g0/entry.json") == {"n": 0}
    assert files.read_json(f"{root}/g1/entry.json") == {"n": 1}
    # No retirement lists the index root or anything under it.
    assert not [path for path in listed if path.startswith(root)], listed
