"""Cached lifecycle checks read what the store holds, and a failed create leaves no space."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import NotFound
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from tests.spaces.conftest import ON_PRODUCTION_HANDLES, Fixture, person
from tests.spaces.test_space_templates import revision


def _late_on_the_third_staged_file(
    monkeypatch: pytest.MonkeyPatch, while_late: Callable[[], None]
) -> None:
    """Make the deadline pass while the third temp file of an operation is written, then run
    *while_late* there, still inside the write. Only the file-open boundary is patched; the
    store's staging and its fence checks run unchanged."""
    from omnigent.stores.space_store import deadline as deadline_module

    now = [0.0]
    monkeypatch.setattr(deadline_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real_fdopen = os.fdopen
    staged = [0]

    def counting_fdopen(fd, mode="r", *args, **keywords):  # type: ignore[no-untyped-def]
        if "w" in mode:
            staged[0] += 1
            if staged[0] == 3:
                now[0] = 5.0
                while_late()
        return real_fdopen(fd, mode, *args, **keywords)

    monkeypatch.setattr(os, "fdopen", counting_fdopen)


def _owner_with_cache(spaces: Fixture, cache: SpaceCache) -> Callable[[], SpaceService]:
    """A fresh owner service per call, as each request makes, over one process's cache and with
    the hooks the routes give it."""
    return lambda: SpaceService(
        spaces.store,
        spaces.access,
        SpaceViewer(person(1)),
        None,
        cache=cache,
        on_repair=cache.drop_space,
        on_gone=cache.drop_space,
    )


@ON_PRODUCTION_HANDLES
@pytest.mark.parametrize("unbuilt", [False, True], ids=["unconditional", "conditional"])
def test_a_deleted_space_leaves_no_cached_copy_when_its_delete_raises_after_committing(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, unbuilt: bool
) -> None:
    # The owner-index unlink fails after the directory move: the delete has committed, and the
    # owner's cache keeps nothing of the space.
    owner = _owner_with_cache(spaces, SpaceCache())
    app = owner().create("Board")
    if not unbuilt:
        created = revision(owner(), app)
        owner().publish(app["id"], {"revision_id": created["id"], "if_version": None})
    owner().get(app["id"])  # warm
    real_unlink = Path.unlink

    def failing_unlink(self: Path, *args: Any, **keywords: Any) -> None:
        if str(self).endswith(app["id"]):
            raise PermissionError("synthetic failure unlinking the owner index")
        return real_unlink(self, *args, **keywords)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with pytest.raises(PermissionError):
        if unbuilt:
            owner().discard_unbuilt(app["id"])
        else:
            owner().delete(app["id"])
    monkeypatch.setattr(Path, "unlink", real_unlink)

    with pytest.raises(NotFound):
        owner().get(app["id"])
    assert spaces.store.get(app["id"]) is None


@ON_PRODUCTION_HANDLES
def test_a_discard_checks_the_publication_the_store_holds_not_a_cached_absence(
    spaces: Fixture,
) -> None:
    owner = spaces.service(1)
    app = owner.create("Board")
    cache = SpaceCache()
    cached = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), None, cache=cache)
    cached.get(app["id"])  # the cache now answers for the space's publication from memory

    created = revision(owner, app)
    owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    # The publication was made without this cache; the discard must see it, so nothing is deleted.
    assert cached.discard_unbuilt(app["id"]) == {"id": app["id"], "deleted": False}
    assert owner.get(app["id"])["name"] == "Board"


@ON_PRODUCTION_HANDLES
def test_a_rename_to_the_cached_name_renames_what_the_store_holds(spaces: Fixture) -> None:
    # The owner's cache holds Alpha; a write elsewhere (a former owner's late one) stored Beta.
    # Renaming back to Alpha must compare with the stored name, not take the cached one for a
    # no-op, so the answer and every later read agree on Alpha.
    other = spaces.service(1)
    app = other.create("Alpha")
    cache = SpaceCache()
    cached = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), None, cache=cache)
    assert cached.get(app["id"])["name"] == "Alpha"  # now cached
    other.rename(app["id"], {"name": "Beta"})

    renamed = cached.rename(app["id"], {"name": "Alpha"})

    assert renamed["name"] == "Alpha"
    assert spaces.store.get(app["id"]).name == "Alpha"
    assert spaces.service(1).get(app["id"])["name"] == "Alpha"  # an uncached read agrees


@ON_PRODUCTION_HANDLES
@pytest.mark.parametrize("operation", ["create", "copy"])
def test_a_creation_whose_write_passes_its_deadline_leaves_no_space(
    spaces: Fixture, db_uri: str, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    # Expire the fence after creation becomes visible, then verify rollback removes stored and
    # cached state.
    from omnigent.server.auth import LEVEL_READ
    from omnigent.spaces.access import PermissionStoreSpaceAccess
    from tests.spaces.grant_store import SpaceGrantStore

    grants = SpaceGrantStore(db_uri)
    grants.ensure_user(person(2))
    access = PermissionStoreSpaceAccess(spaces.store, grants)
    cache = SpaceCache()
    service = SpaceService(spaces.store, access, SpaceViewer(person(1)), cache=cache)
    reader = SpaceService(spaces.store, access, SpaceViewer(person(1)), cache=cache)
    source = None
    if operation == "copy":
        source = service.create("Board")
        built = revision(service, source)
        source = service.publish(source["id"], {"revision_id": built["id"], "if_version": None})
    name = "Copy" if operation == "copy" else "Board"
    warmed: list[str] = []

    def warm_the_space() -> None:
        for item in reader.list_owned()["items"]:
            if item["name"] == name:
                warmed.append(item["id"])
                reader.get(item["id"])
                grants.grant_for_space(person(2), item["id"], LEVEL_READ)
                assert grants.list_for_space(item["id"])[0]

    _late_on_the_third_staged_file(monkeypatch, warm_the_space)

    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        if operation == "create":
            service.create("Board")
        else:
            service.copy(source["id"], {"name": "Copy"})

    # Only a copy's source, made before the deadline, is left.
    left = [item["name"] for item in service.list_owned()["items"]]
    assert left == (["Board"] if operation == "copy" else [])
    assert len(warmed) == 1
    assert not grants.list_for_space(warmed[0])[0]
    with pytest.raises(NotFound):
        # A later request gets its own service, so nothing this one resolved carries over.
        SpaceService(spaces.store, access, SpaceViewer(person(1)), cache=cache).get(warmed[0])


@ON_PRODUCTION_HANDLES
def test_a_create_that_fails_only_in_its_answer_leaves_the_space_it_made(
    spaces: Fixture, db_uri: str
) -> None:
    # A permission-read failure in the answer must leave the completed space intact.
    import sqlalchemy as sa

    from omnigent.db.utils import get_or_create_engine
    from omnigent.spaces.access import PermissionStoreSpaceAccess
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    access = PermissionStoreSpaceAccess(spaces.store, SqlAlchemyPermissionStore(db_uri))
    service = SpaceService(spaces.store, access, SpaceViewer(person(1)), cache=SpaceCache())
    engine = get_or_create_engine(db_uri)
    refused: list[str] = []

    def refuse_the_answers_read(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if not refused and "users.created_at" in statement:
            refused.append(statement)
            raise RuntimeError("synthetic failure reading the answer's permissions")

    sa.event.listen(engine, "before_cursor_execute", refuse_the_answers_read)
    try:
        with pytest.raises(RuntimeError, match="synthetic"):
            service.create("Reading list", "Kept though its answer failed")
    finally:
        sa.event.remove(engine, "before_cursor_execute", refuse_the_answers_read)

    assert refused
    (made,) = service.list_owned()["items"]
    assert made["name"] == "Reading list"
    assert service.get(made["id"])["draft"] == {"description": "Kept though its answer failed"}


@ON_PRODUCTION_HANDLES
def test_two_viewers_records_stay_their_own_through_one_owner_cache(spaces: Fixture) -> None:
    # Viewer-scoped records live in each viewer's own files. Through one owner cache, two viewers
    # whose records share an ID keep their own answers, cached and stored, when one replaces it.
    from tests.spaces.conftest import READ
    from tests.spaces.test_space_viewer_scope import call, publish

    cache = SpaceCache()

    def cached(user: int) -> SpaceService:
        return SpaceService(spaces.store, spaces.access, SpaceViewer(person(user)), cache=cache)

    app = publish(cached(1))
    spaces.access.share(app, 2, READ)
    first = call(
        cached(1), app, "create", "progress", id="p", value={"state": "done"}, operation_id="a"
    )
    call(
        cached(2), app, "create", "progress", id="p", value={"state": "started"}, operation_id="b"
    )
    for user in (1, 2):
        call(cached(user), app, "get", "progress", id="p")  # both now cached
    call(
        cached(1),
        app,
        "replace",
        "progress",
        id="p",
        if_version=first["version"],
        value={"state": "redone"},
        operation_id="c",
    )

    answers = {
        user: call(cached(user), app, "get", "progress", id="p")["value"] for user in (1, 2)
    }
    stored = {
        user: call(spaces.service(user), app, "get", "progress", id="p")["value"]
        for user in (1, 2)
    }
    assert answers == stored == {1: {"state": "redone"}, 2: {"state": "started"}}
