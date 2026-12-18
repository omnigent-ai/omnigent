"""Collection scope: ``viewer`` collections keep each viewer's own records, in their files."""

from __future__ import annotations

import pytest

from omnigent.runtime.space_data_stream import SpaceUpdateHub
from omnigent.spaces.constraints import ConstraintViolation
from omnigent.spaces.service import SpaceError, SpaceService, SpaceViewer
from omnigent.stores.space_store import InvalidInput, NotFound
from tests.spaces.conftest import ON_PRODUCTION_HANDLES, READ, Fixture, delivered, person, watch

COLLECTIONS = {
    "catalog": {"type": "object", "properties": {"title": {"type": "string"}}},
    "progress": {
        "type": "object",
        "properties": {"item": {"type": "string"}, "state": {"type": "string"}},
    },
}


def revision(
    service: SpaceService,
    app: dict,
    scopes: dict | None = None,
    constraints: list | None = None,
    collections: dict | None = None,
) -> dict:
    body = {
        "html": "<main>Synthetic course</main>",
        "sdk_version": 1,
        "capabilities": ["data.read", "data.write"],
        "collections": collections or COLLECTIONS,
        "collection_scopes": {"progress": "viewer"} if scopes is None else scopes,
    }
    if constraints:
        body["constraints"] = constraints
    return service.create_revision(app["id"], body)


def publish(service: SpaceService, **kwargs) -> dict:
    app = service.create("Synthetic course")
    created = revision(service, app, **kwargs)
    return service.publish(app["id"], {"revision_id": created["id"], "if_version": None})


def call(service: SpaceService, app: dict, method: str, collection: str, **params):
    return service.rpc(
        app["id"],
        app["published_revision"],
        "data.v1." + method,
        {"collection": collection, **params},
    )


def listed(service: SpaceService, app: dict, collection: str) -> list:
    return [
        (item["id"], item["value"])
        for item in call(service, app, "list", collection, limit=100)["items"]
    ]


def test_each_viewer_reads_and_writes_only_their_own_viewer_records(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner)
    spaces.access.share(app, 2, READ)
    reader = spaces.service(2)
    call(owner, app, "create", "catalog", id="c1", value={"title": "Lesson"}, operation_id="o1")

    call(owner, app, "create", "progress", id="c1", value={"state": "done"}, operation_id="p1")
    # Can view is enough for one's own viewer records, and the same ID is theirs alone.
    call(reader, app, "create", "progress", id="c1", value={"state": "started"}, operation_id="p1")

    assert listed(owner, app, "progress") == [("c1", {"state": "done"})]
    assert listed(reader, app, "progress") == [("c1", {"state": "started"})]
    # Shared data is still shared, and still needs edit access to change.
    assert listed(reader, app, "catalog") == [("c1", {"title": "Lesson"})]
    with pytest.raises(SpaceError) as refused:
        call(reader, app, "create", "catalog", value={"title": "x"}, operation_id="r1")
    assert refused.value.code == "PERMISSION_DENIED"
    # The page a read-only viewer loads may write, so its own records can be saved.
    assert "data.write" in reader.content(app["id"])["capabilities"]
    assert reader.describe(app["id"])["collection_scopes"] == {"progress": "viewer"}


def test_viewer_records_live_in_the_viewers_own_folder_for_the_space(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner)
    call(owner, app, "create", "progress", id="r1", value={"state": "done"}, operation_id="p1")

    # The record went to the requester's own viewer folder, not the space.
    viewer_files = [
        path for path in spaces.user_folder(person(1), app) if "/viewer-data/progress/" in path
    ]
    assert viewer_files
    raw = spaces.snapshot()
    assert not [
        path for path in raw if path.startswith(f"spaces/{app['id']}/") and "/progress/" in path
    ]


def test_unique_and_limit_rules_count_one_viewers_records(spaces: Fixture) -> None:
    rules = [
        {"name": "one_per_item", "kind": "unique", "collection": "progress", "fields": ["item"]},
        {"name": "at_most_two", "kind": "max_records", "collection": "progress", "max": 2},
    ]
    owner = spaces.service(1)
    app = publish(owner, constraints=rules)
    spaces.access.share(app, 2, READ)
    reader = spaces.service(2)

    call(owner, app, "create", "progress", id="a", value={"item": "x"}, operation_id="o1")
    # Another viewer may hold the same value, and has their own limit.
    call(reader, app, "create", "progress", id="a", value={"item": "x"}, operation_id="o1")
    with pytest.raises(ConstraintViolation):
        call(owner, app, "create", "progress", id="b", value={"item": "x"}, operation_id="o2")
    call(owner, app, "create", "progress", id="b", value={"item": "y"}, operation_id="o3")
    with pytest.raises(ConstraintViolation):
        call(owner, app, "create", "progress", id="c", value={"item": "z"}, operation_id="o4")
    call(reader, app, "create", "progress", id="b", value={"item": "y"}, operation_id="o2")


def test_references_stay_within_one_scope(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic course")
    across = {
        "name": "progress_item",
        "kind": "reference",
        "collection": "progress",
        "field": "item",
        "target": "catalog",
    }
    with pytest.raises(InvalidInput, match="across scopes"):
        revision(owner, app, constraints=[across])
    within = {**across, "target": "notes"}
    collections = {**COLLECTIONS, "notes": {"type": "object"}}
    created = revision(
        owner,
        app,
        scopes={"progress": "viewer", "notes": "viewer"},
        constraints=[within],
        collections=collections,
    )
    published = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    with pytest.raises(ConstraintViolation):
        call(owner, published, "create", "progress", value={"item": "n1"}, operation_id="p1")
    call(owner, published, "create", "notes", id="n1", value={}, operation_id="n1")
    call(owner, published, "create", "progress", value={"item": "n1"}, operation_id="p1")


def test_a_published_collections_scope_cannot_change(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner)
    for scopes in ({}, {"progress": "viewer", "catalog": "viewer"}):
        changed = revision(owner, app, scopes=scopes)
        with pytest.raises(InvalidInput, match="schema and scope cannot change"):
            owner.publish(app["id"], {"revision_id": changed["id"], "if_version": app["version"]})
    # Declaring "shared" outright is the same as leaving it out.
    same = revision(owner, app, scopes={"progress": "viewer", "catalog": "shared"})
    owner.publish(app["id"], {"revision_id": same["id"], "if_version": app["version"]})


def test_a_scope_must_be_known_and_name_a_declared_collection(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = owner.create("Synthetic course")
    with pytest.raises(InvalidInput):
        revision(owner, app, scopes={"progress": "private"})
    with pytest.raises(InvalidInput):
        revision(owner, app, scopes={"missing": "viewer"})


def test_a_copy_never_takes_viewer_records(spaces: Fixture) -> None:
    owner = spaces.service(1)
    app = publish(owner)
    call(owner, app, "create", "catalog", id="c1", value={"title": "Lesson"}, operation_id="o1")
    call(owner, app, "create", "progress", id="c1", value={"state": "done"}, operation_id="p1")

    copied = owner.copy(app["id"], {"include_data": True})

    assert listed(owner, copied, "catalog") == [("c1", {"title": "Lesson"})]
    assert listed(owner, copied, "progress") == []
    assert owner.describe(copied["id"])["collection_scopes"] == {"progress": "viewer"}
    assert listed(owner, app, "progress") == [("c1", {"state": "done"})]
    assert person(1) == copied["owner_id"]


def test_a_users_first_per_space_folder_marks_their_files(spaces: Fixture) -> None:
    from omnigent.spaces.service import SPACE_FOLDERS_MARKER
    from tests.spaces.conftest import DATA_EDIT

    app = publish(spaces.service(1))
    spaces.access.share(app, 2, DATA_EDIT)
    reader = spaces.service(2)
    files = spaces.store.user_files(person(2))
    reader.content(app["id"])
    call(reader, app, "create", "catalog", value={"title": "x"}, operation_id="o1")
    # Reading, and writing shared records, keep nothing in their own files for the space.
    with pytest.raises(NotFound):
        files.read_json(SPACE_FOLDERS_MARKER)
    call(reader, app, "create", "progress", value={}, operation_id="p1")
    call(reader, app, "create", "progress", value={}, operation_id="p2")
    assert files.read_json(SPACE_FOLDERS_MARKER) == {"space_folders": True}
    # What the owner keeps for their own space (their draft here) is counted with the
    # space, not marked.
    with pytest.raises(NotFound):
        spaces.store.user_files(person(1)).read_json(SPACE_FOLDERS_MARKER)


@pytest.mark.parametrize("collection", [[], {}, ["progress"], {"name": "progress"}, 7, None])
@pytest.mark.parametrize("method", ["create", "replace", "delete"])
def test_a_malformed_collection_is_invalid_input(
    spaces: Fixture, method: str, collection: object
) -> None:
    owner = spaces.service(1)
    app = publish(owner)
    with pytest.raises(InvalidInput):
        owner.rpc(
            app["id"],
            app["published_revision"],
            "data.v1." + method,
            {
                "collection": collection,
                "value": {},
                "id": "r1",
                "if_version": "v",
                "operation_id": "o",
            },
        )


def _previous_release_service():
    """``SpaceService`` from the release before per-viewer collections (``main``'s), run
    against the same store, as an older replica would."""
    import importlib.util
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    shown = subprocess.run(
        ["git", "show", "origin/main:omnigent/spaces/service.py"],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parents[2],
    )
    if shown.returncode != 0:
        pytest.skip("no main checkout to compare with")
    source = shown.stdout
    if "viewer_collections" in source or "collection_scopes" in source:
        pytest.skip("main already has per-viewer collections")
    path = Path(tempfile.mkdtemp()) / "previous_space_service.py"
    path.write_text(source)
    spec = importlib.util.spec_from_file_location("previous_space_service", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_an_older_release_never_treats_a_viewer_collection_as_shared(spaces: Fixture) -> None:
    previous = _previous_release_service()
    owner = spaces.service(1)
    app = publish(owner)
    older = previous.SpaceService(
        spaces.store, spaces.access, previous.SpaceViewer(person(1)), None
    )

    # It can't write or read the viewer collection as a shared one...
    for method, extra in (("create", {"value": {}}), ("list", {})):
        with pytest.raises((InvalidInput, previous.CorruptData)):
            older.rpc(
                app["id"],
                app["published_revision"],
                "data.v1." + method,
                {"collection": "progress", "operation_id": "o1", **extra},
            )
    # ...and refuses the published revision outright, as it can't check what it was given.
    with pytest.raises(previous.CorruptData):
        older.content(app["id"])
    assert not [
        path
        for path in spaces.snapshot()
        if path.startswith(f"spaces/{app['id']}/") and "/progress/" in path
    ]


def test_an_older_release_refuses_to_publish_a_revision_with_viewer_collections(
    spaces: Fixture,
) -> None:
    """Published there, only the shared collections would get an identity, and a newer
    release would then read a revision whose digest it can't match."""
    previous = _previous_release_service()
    owner = spaces.service(1)
    app = owner.create("Synthetic course")
    created = revision(owner, app)
    older = previous.SpaceService(
        spaces.store, spaces.access, previous.SpaceViewer(person(1)), None
    )

    with pytest.raises(previous.CorruptData):
        older.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    # The newer release still publishes and serves it.
    published = owner.publish(app["id"], {"revision_id": created["id"], "if_version": None})
    assert "storage.viewer_collections" not in owner.content(published["id"])["capabilities"]
    assert owner.describe(published["id"])["collection_scopes"] == {"progress": "viewer"}


@ON_PRODUCTION_HANDLES
async def test_a_viewer_change_reaches_only_the_registration_that_wrote_it(
    spaces: Fixture,
) -> None:
    # A name registered again is someone else: its viewer records, and the pushes that announce
    # them, are keyed by the registration, so the earlier registration's sockets never see them.
    owner = spaces.service(1)
    app = publish(owner)
    spaces.access.share(app, 2, READ)
    hub = SpaceUpdateHub()
    first = SpaceViewer(person(2), registration="first")
    again = SpaceViewer(person(2), registration="again")
    assert first.key != again.key
    cursors = {viewer.key: watch(hub, app["id"], viewer) for viewer in (first, again)}
    versions: dict[str, str] = {}
    for viewer, operation in ((first, "p1"), (again, "p2")):
        service = SpaceService(spaces.store, spaces.access, viewer, None, publish=hub.publish)
        versions[viewer.key] = call(
            service,
            app,
            "create",
            "progress",
            id="c1",
            value={"state": operation},
            operation_id=operation,
        )["version"]

    for viewer, operation in ((first, "p1"), (again, "p2")):
        # Each registration's socket got its own change only, and reads back its own record.
        assert await delivered(cursors[viewer.key]) == [
            ("viewer", "progress", "c1", versions[viewer.key], False)
        ]
        reader = SpaceService(spaces.store, spaces.access, viewer)
        assert call(reader, app, "get", "progress", id="c1")["value"] == {"state": operation}
