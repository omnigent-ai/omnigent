"""Cached lifecycle checks read what the store holds, and a failed create leaves no space."""

from __future__ import annotations

import os
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import NotFound
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.deadline import WriteDeadlineExceeded, write_fence
from omnigent.stores.space_store.group_commit import GroupCommit
from tests.spaces.conftest import Fixture, person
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


def test_a_discard_checks_the_publication_the_store_holds_not_a_cached_absence(
    spaces: Fixture,
) -> None:
    owner = spaces.service(1)
    app = owner.create("Board")
    cache = SpaceCache(commit=GroupCommit(linger_seconds=0))
    cached = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), None, cache=cache)
    cached.get(app["id"])  # the cache now answers for the space's publication from memory

    created = revision(owner, app)
    owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})

    # The publication was made without this cache; the discard must see it, so nothing is deleted.
    assert cached.discard_unbuilt(app["id"]) == {"id": app["id"], "deleted": False}
    assert owner.get(app["id"])["name"] == "Board"


def test_a_rename_to_the_cached_name_renames_what_the_store_holds(spaces: Fixture) -> None:
    # The owner's cache holds Alpha; a write elsewhere (a former owner's late one) stored Beta.
    # Renaming back to Alpha must compare with the stored name, not take the cached one for a
    # no-op, so the answer and every later read agree on Alpha.
    other = spaces.service(1)
    app = other.create("Alpha")
    cache = SpaceCache(commit=GroupCommit(linger_seconds=0))
    cached = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), None, cache=cache)
    assert cached.get(app["id"])["name"] == "Alpha"  # now cached
    other.rename(app["id"], {"name": "Beta"})

    renamed = cached.rename(app["id"], {"name": "Alpha"})

    assert renamed["name"] == "Alpha"
    assert spaces.store.get(app["id"]).name == "Alpha"
    assert spaces.service(1).get(app["id"])["name"] == "Alpha"  # an uncached read agrees


@pytest.mark.parametrize("operation", ["create", "template", "copy"])
def test_a_creation_whose_write_passes_its_deadline_leaves_no_space(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    # The deadline passes while the third staged file of the creation is written (for a copy: the
    # owner's head, the copy's metadata, then its settings), after the space exists. A cached
    # reader warms that space meanwhile. The cleanup, through its rollback path, must leave no
    # space behind, and the reader must not answer for it.
    cache = SpaceCache(commit=GroupCommit(linger_seconds=0))
    service = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), cache=cache)
    reader = SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), cache=cache)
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

    _late_on_the_third_staged_file(monkeypatch, warm_the_space)

    with pytest.raises(WriteDeadlineExceeded), write_fence(0.2, lambda: True):
        if operation == "create":
            service.create("Board")
        elif operation == "template":
            service.create("Board", as_template=True)
        else:
            service.copy(source["id"], {"name": "Copy"})

    # Only a copy's source, made before the deadline, is left.
    left = [item["name"] for item in service.list_owned()["items"]]
    assert left == (["Board"] if operation == "copy" else [])
    assert len(warmed) == 1
    with pytest.raises(NotFound):
        # A later request gets its own service, so nothing this one resolved carries over.
        SpaceService(spaces.store, spaces.access, SpaceViewer(person(1)), cache=cache).get(
            warmed[0]
        )
