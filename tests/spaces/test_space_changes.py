"""The data change sequence: which collections moved since a cursor, per scope."""

from __future__ import annotations

import pytest

import omnigent.spaces.changes as changes_module
from omnigent.spaces.changes import ChangeLog
from omnigent.spaces.documents import ImmutableDocumentStore, StoreLimits
from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import Conflict
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.spaces.conftest import READ, Fixture, person
from tests.spaces.test_space_viewer_scope import call, publish

CATALOG_PROGRESS = {
    "catalog": {"type": "object", "properties": {"title": {"type": "string"}}},
    "progress": {"type": "object", "properties": {"state": {"type": "string"}}},
}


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
    assert answer["cursor"].startswith("c1.")


def _version(service: SpaceService, app: dict, record_id: str = "c1") -> str:
    return service.rpc(
        app["id"],
        app["published_revision"],
        "data.v1.get",
        {"collection": "catalog", "id": record_id},
    )["version"]


def test_a_create_moves_its_collection(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]

    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")

    assert advance(owner, app, start)["changed"] == ["catalog"]


def test_a_replace_moves_its_collection(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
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


def test_a_delete_moves_its_collection(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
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


def test_reads_leave_nothing_to_read(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    before = changes(owner, app)["cursor"]

    call(owner, app, "list", "catalog", limit=10)
    call(owner, app, "get", "catalog", id="c1")

    assert advance(owner, app, before)["changed"] == []


def test_a_refused_write_is_not_a_change_but_the_sequence_still_answers(spaces: Fixture) -> None:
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


def test_scopes_do_not_leak_between_shared_and_viewer_collections(spaces: Fixture) -> None:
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

    owner_mid = changes(owner, app)["cursor"]
    reader_mid = changes(reader, app)["cursor"]
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    # Shared data reaches every reader, and only its shared name.
    assert advance(reader, app, reader_mid)["changed"] == ["catalog"]
    assert advance(owner, app, owner_mid)["changed"] == ["catalog"]


def test_a_reader_far_behind_is_told_to_resync(spaces: Fixture, monkeypatch) -> None:
    monkeypatch.setattr(changes_module, "CHANGE_RETENTION", 3)
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    old = changes(owner, app)["cursor"]
    for number in range(4):
        call(
            owner,
            app,
            "create",
            "catalog",
            id=f"c{number}",
            value={"title": "A"},
            operation_id=f"o{number}",
        )

    answer = changes(owner, app, old)

    assert answer["resync"] is True
    assert answer["changed"] == []
    # The resync cursor is the current end, so the next read is quiet.
    assert changes(owner, app, answer["cursor"])["changed"] == []


def test_a_long_backlog_is_read_one_page_at_a_time(spaces: Fixture, monkeypatch) -> None:
    monkeypatch.setattr(changes_module, "CHANGE_PAGE", 2)
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    call(owner, app, "create", "progress", id="p1", value={"state": "a"}, operation_id="o2")
    call(owner, app, "create", "catalog", id="c2", value={"title": "B"}, operation_id="o3")

    first = changes(owner, app, start)
    assert first["more"] is True
    assert first["changed"] == ["catalog", "progress"]
    rest = advance(owner, app, first["cursor"])
    assert rest["more"] is False
    assert rest["changed"] == ["catalog"]


def test_a_cursor_from_another_space_is_answered_with_resync(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    other = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    foreign = changes(owner, other)["cursor"]

    assert changes(owner, app, foreign)["resync"] is True
    assert changes(owner, app, "not-a-cursor")["resync"] is True


def test_a_cursor_ahead_of_the_sequence_end_is_answered_with_resync(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner)  # progress is viewer-scoped, so both sequences are read
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")

    for cursor in (f"c1.{app['id']}.999999.0", f"c1.{app['id']}.0.999999"):
        answer = changes(owner, app, cursor)
        assert answer["resync"] is True
        # The resync cursor is the current end, and writes after it are reported again.
        assert advance(owner, app, answer["cursor"])["changed"] == []
    call(owner, app, "create", "catalog", id="c2", value={"title": "B"}, operation_id="o2")
    assert advance(owner, app, answer["cursor"])["changed"] == ["catalog"]


def test_a_second_replica_over_the_same_store_sees_the_write(spaces: Fixture) -> None:
    writer = spaces.service(1)
    app = publish(writer, scopes={}, collections=CATALOG_PROGRESS)
    second = SpaceService(LocalSpaceStore(str(spaces.root)), spaces.access, SpaceViewer(person(1)))
    start = changes(second, app)["cursor"]

    call(writer, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")

    assert advance(second, app, start)["changed"] == ["catalog"]


def test_a_write_that_crashes_after_its_note_leaves_a_harmless_extra_change(
    spaces: Fixture,
) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]

    def crash_on_record_commit(path: str) -> None:
        if path.startswith("data/catalog/") and path.endswith("00000001.json"):
            raise RuntimeError("simulated crash before the record commits")

    spaces.store.before_create = crash_on_record_commit
    with pytest.raises(RuntimeError):
        call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    spaces.store.before_create = None

    # The note survived the crash, so a reader is not left believing nothing moved.
    assert advance(owner, app, start)["changed"] == ["catalog"]
    assert call(owner, app, "get", "catalog", id="c1") is None


def test_a_reader_that_consumes_a_note_before_its_commit_misses_the_change(
    spaces: Fixture,
) -> None:
    """The known race: the feed can be read past a note before its write commits.

    The write is still delivered by the 60 s safety read (a list), not by the change feed.
    """
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)
    start = changes(owner, app)["cursor"]
    seen_mid_write: dict = {}

    def reader_between_note_and_commit(path: str) -> None:
        if path.startswith("data/catalog/") and path.endswith("00000001.json"):
            seen_mid_write["answer"] = advance(owner, app, start)
            seen_mid_write["cursor"] = seen_mid_write["answer"]["cursor"]

    spaces.store.before_create = reader_between_note_and_commit
    try:
        call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    finally:
        spaces.store.before_create = None

    assert seen_mid_write["answer"]["changed"] == ["catalog"]
    # Advanced past the note: the feed does not report the write again.
    assert advance(owner, app, seen_mid_write["cursor"])["changed"] == []
    # The safety read is a full list, and it returns the committed record.
    listed = call(owner, app, "list", "catalog", limit=10)["items"]
    assert [item["id"] for item in listed] == ["c1"]


def test_notes_are_numbered_in_order_and_the_end_is_found(tmp_path) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    log = ChangeLog(files, "data")

    for collection in ("catalog", "progress", "catalog"):
        log.note(collection)

    assert log.end() == 3
    assert log.read(0).collections == frozenset({"catalog", "progress"})
    assert log.read(3).collections == frozenset()


def test_a_note_retries_past_a_slot_another_writer_took_first(tmp_path) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    writer = ChangeLog(files, "data")
    writer.note("catalog")  # entry 1

    # Another writer takes entry 2 after this writer found the end at 1.
    ChangeLog(files, "data").note("progress")
    real_end = writer.end
    stale_once = [True]

    def first_probe_is_stale(known: int = 0) -> int:
        if stale_once[0]:
            stale_once[0] = False
            return 1
        return real_end(known)

    writer.end = first_probe_is_stale  # type: ignore[method-assign]
    writer.note("catalog")  # must take entry 3 after losing entry 2

    fresh = ChangeLog(files, "data")
    assert fresh.end() == 3
    assert fresh.read(0).collections == frozenset({"catalog", "progress"})


def test_a_write_whose_change_note_loses_every_slot_is_refused_and_can_be_retried(
    spaces: Fixture,
) -> None:
    owner = spaces.service(1)
    app = publish(owner, scopes={}, collections=CATALOG_PROGRESS)

    def every_slot_taken(path: str) -> None:
        if "/.changes/" in path:
            raise Conflict("slot taken by another writer", reason="concurrent_write")

    spaces.store.before_create = every_slot_taken
    with pytest.raises(Conflict) as refused:
        call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    spaces.store.before_create = None

    assert refused.value.reason == "concurrent_write"
    # The refused write committed no revision.
    assert call(owner, app, "get", "catalog", id="c1") is None
    # Once the slots are free, the same write goes through and is reported.
    start = changes(owner, app)["cursor"]
    call(owner, app, "create", "catalog", id="c1", value={"title": "A"}, operation_id="o1")
    assert advance(owner, app, start)["changed"] == ["catalog"]


def test_tracking_is_opt_in_so_other_roots_keep_no_change_log(tmp_path) -> None:
    store = LocalSpaceStore(str(tmp_path / "spaces"))
    space = store.create("alice@example.com", "Board")
    files = store.space_files(space.id)
    untracked = ImmutableDocumentStore(files, "state", limits=StoreLimits())

    untracked.create("settings", "current", {"a": 1}, "o1", "alice@example.com")

    assert ChangeLog(files, "state").end() == 0
