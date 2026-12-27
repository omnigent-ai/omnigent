"""Shared setup for the space service tests: a store and explicit grants.

The service and document layers keep both stores' contract: the local store
everywhere, and the UC-volume one (over the fake Files API with in-process
locks) in the change-log and user-folder suites, whose scenarios exercise
store behavior — writes, crashes, replicas and user-scope lifecycles. Other
suites keep their local-only matrix. The ``Fixture`` exposes each store's
files through layout-neutral helpers (:meth:`Fixture.snapshot`,
:class:`StoredFile`) so scenarios assert on content, not on where a store
keeps it.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnigent.runtime.space_data_stream import Cursor, SpaceUpdateHub
from omnigent.server import feature_flags
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.spaces.access import (
    FULL_ACCESS,
    NO_ACCESS,
    TEMPLATE_ONLY,
    SharedPage,
    SharedSpace,
    SpaceAccess,
    SpacePermissions,
)
from omnigent.spaces.progress import SessionStateReader
from omnigent.spaces.service import SpaceService, SpaceViewer
from omnigent.stores.space_store import (
    BatchResult,
    NotFound,
    Space,
    SpaceFiles,
    SpaceStore,
    _user_key,
)
from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.stores.fake_databricks_files import (
    VOLUME_ROOT,
    VOLUME_URI,
    FakeDatabricksFiles,
    FakeWorkspaceClient,
    InProcessLocks,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

READ = SpacePermissions(read=True)
DATA_EDIT = SpacePermissions(read=True, write_data=True)
EDIT = SpacePermissions(read=True, write_data=True, publish=True)


def person(number: int) -> str:
    return f"person{number}@example.com"


class GrantedAccess(SpaceAccess):
    """Owners get everything; anyone else exactly the permissions a test grants them."""

    def __init__(self, store: SpaceStore) -> None:
        self.store = store
        self.grants: dict[tuple[str, str], SpacePermissions] = {}

    def share(self, space: dict, user: int, permissions: SpacePermissions) -> None:
        self.grants[person(user), space["id"]] = permissions

    def permissions(self, viewer_id: str, space: Space) -> SpacePermissions:
        if viewer_id == space.owner_id:
            return FULL_ACCESS
        return self.grants.get((viewer_id, space.id), NO_ACCESS)

    def shared_with(
        self, viewer_id: str, *, limit: int = 100, cursor: str | None = None
    ) -> SharedPage:
        ids = sorted(app for user, app in self.grants if user == viewer_id)
        ids = [app for app in ids if cursor is None or app > cursor]
        found = self.store.get_many(ids[:limit])
        more = ids[limit - 1] if len(ids) > limit else None
        return SharedPage(
            [SharedSpace(found[app], "user") for app in ids[:limit] if app in found], more
        )

    def forget(self, space_id: str) -> None:
        self.grants = {key: value for key, value in self.grants.items() if key[1] != space_id}

    def has_grants_outside_mode(self, space_id: str, mode: str) -> bool:
        # A template takes only "Can use as template" grants.
        return mode == "template" and any(
            app == space_id and permissions != TEMPLATE_ONLY
            for (_, app), permissions in self.grants.items()
        )

    def can_use_template(self, viewer_id, template_id, owner_id, owner_registration=None):  # type: ignore[no-untyped-def]
        # This store's template IDs are its space IDs.
        found = self.grants.get((viewer_id, template_id), NO_ACCESS)
        return found.use_template or found.read


class HookedFiles(SpaceFiles):
    """A space's real files, with test hooks before a create and after a listing."""

    def __init__(self, inner: SpaceFiles, store: HookedStore) -> None:
        self.inner = inner
        self.store = store

    @property
    def batches_reads(self) -> bool:
        # The wrapped store's capability shows through; a class-level patch
        # replaces this whole property, as the service tests rely on.
        return self.inner.batches_reads

    def exclusive(self, name: str):  # type: ignore[override]
        # The wrapped store's real lock, so tests exercise its exclusion, unless a test
        # models a store without one.
        if not self.store.locks:
            return super().exclusive(name)
        return self.inner.exclusive(name)

    def read_json(self, path: str) -> dict:
        return self.inner.read_json(path)

    def read_json_raw(self, path: str) -> tuple[dict, bytes | None]:
        return self.inner.read_json_raw(path)

    def create_json(self, path: str, value: dict) -> None:
        if self.store.before_create is not None:
            self.store.before_create(path)
        self.inner.create_json(path, value)

    def list_paths(self, path: str) -> list[str]:
        entries = self.inner.list_paths(path)
        if self.store.after_list is not None:
            self.store.after_list(path, entries)
        return entries

    def list_page(self, path: str, *, after: str | None, limit: int) -> tuple[list[str], bool]:
        # The wrapped store's paged read, so service scenarios exercise it.
        names, more = self.inner.list_page(path, after=after, limit=limit)
        if self.store.after_list is not None:
            self.store.after_list(path, names)
        return names, more

    def read_json_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        return self.inner.read_json_batch(paths)

    def list_paths_batch(self, paths: Sequence[str]) -> list[BatchResult]:
        return self.inner.list_paths_batch(paths)

    def mkdirs(self, path: str) -> None:
        self.inner.mkdirs(path)

    @property
    def supports_delete(self) -> bool:  # type: ignore[override]
        return self.inner.supports_delete

    def delete_tree(self, path: str) -> None:
        self.inner.delete_tree(path)


class HookedStore(LocalSpaceStore):
    """A local store whose file handles carry the test hooks."""

    before_create: Callable[[str], None] | None = None
    locks = True
    after_list: Callable[[str, list[str]], None] | None = None

    def space_files(self, space_id: str) -> SpaceFiles:
        return HookedFiles(super().space_files(space_id), self)

    def user_files(self, user_id: str, *, owner_registration: str | None = None) -> SpaceFiles:
        # Each user's own files take the same hooks: drafts, viewer records and space
        # sessions live there.
        return HookedFiles(
            super().user_files(user_id, owner_registration=owner_registration), self
        )


class HookedVolumeStore(DatabricksVolumeSpaceStore):
    """The volume store with the same hooks over its file handles."""

    before_create: Callable[[str], None] | None = None
    locks = True
    after_list: Callable[[str, list[str]], None] | None = None

    def space_files(self, space_id: str) -> SpaceFiles:
        return HookedFiles(super().space_files(space_id), self)

    def user_files(self, user_id: str, *, owner_registration: str | None = None) -> SpaceFiles:
        return HookedFiles(
            super().user_files(user_id, owner_registration=owner_registration), self
        )


class StoredFile:
    """One stored file, whichever store holds it: a path-shaped facade.

    ``str()`` is the store-relative path with a leading slash, so a scenario's
    substring checks read the same for both stores.
    """

    def __init__(
        self,
        path: Path | None,
        fake: FakeDatabricksFiles | None,
        volume_path: str | None,
    ) -> None:
        self._path = path
        self._fake = fake
        self._volume_path = volume_path

    @property
    def name(self) -> str:
        if self._path is not None:
            return self._path.name
        assert self._volume_path is not None
        return self._volume_path.rsplit("/", 1)[-1]

    def __str__(self) -> str:
        if self._path is not None:
            return str(self._path)
        assert self._volume_path is not None
        return f"/{self._volume_path}"

    def exists(self) -> bool:
        if self._path is not None:
            return self._path.exists()
        assert self._fake is not None and self._volume_path is not None
        return self._volume_path in self._fake.tree()

    def read_text(self, errors: str | None = None) -> str:
        if self._path is not None:
            return self._path.read_text(errors=errors)  # type: ignore[arg-type]
        assert self._fake is not None and self._volume_path is not None
        return self._fake.tree()[self._volume_path].content.decode("utf-8", errors or "strict")

    def write_text(self, text: str) -> None:
        if self._path is not None:
            self._path.write_text(text)
            return
        assert self._fake is not None and self._volume_path is not None
        self._fake.write_raw(self._volume_path, text.encode("utf-8"))

    def write_bytes(self, data: bytes) -> None:
        if self._path is not None:
            self._path.write_bytes(data)
            return
        assert self._fake is not None and self._volume_path is not None
        self._fake.write_raw(self._volume_path, data)


class StoreLayout:
    """Where one kind of store keeps its files, behind neutral helpers."""

    def __init__(
        self,
        root: Path | None = None,
        fake: FakeDatabricksFiles | None = None,
        locks: InProcessLocks | None = None,
        engine: Engine | None = None,
    ) -> None:
        self.root = root
        self.fake = fake
        self.locks = locks
        self.engine = engine

    def snapshot(self) -> dict[str, bytes]:
        """Every stored file, keyed by its raw store-relative path.

        The keys are the physical paths — the volume's pointer mirrors,
        doomed generations and trash notes included — so a comparison
        shows every byte that changed, and an absence filter shows
        nothing of a prefix remains, live or retired.
        """
        if self.root is not None:
            return {
                str(path.relative_to(self.root)): path.read_bytes()
                for path in sorted(self.root.rglob("*"))
                if path.is_file()
            }
        assert self.fake is not None
        return {
            path[len(VOLUME_ROOT) + 1 :]: entry.content
            for path, entry in sorted(self.fake.tree().items())
            if not entry.is_directory
        }

    def file(self, relative: str) -> StoredFile:
        """One stored file by its store-relative path."""
        if self.root is not None:
            return StoredFile(self.root / relative, None, None)
        assert self.fake is not None
        return StoredFile(None, self.fake, f"{VOLUME_ROOT}/{relative}")

    def write_bytes(self, relative: str, data: bytes) -> None:
        """Place raw bytes under a path, as a stopped writer or corruption."""
        target = self.file(relative)
        if self.root is not None:
            assert target._path is not None
            target._path.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _children(handle: SpaceFiles, path: str) -> list[str] | None:
    """A directory's child names, or ``None`` when the path is not one."""
    try:
        return handle.list_paths(path)
    except NotFound:
        return None


def _public_tree(handle: SpaceFiles, path: str) -> dict[str, dict]:
    """Every JSON file under one known path, through public reads alone.

    A name the handle lists again is a directory: its children are the
    next level. A file is read. A deleted directory answers nothing, so
    the walk shows the live logical tree however many generations the
    store retired underneath it.
    """
    names = _children(handle, path)
    if names is None:
        return {}
    tree: dict[str, dict] = {}
    for name in names:
        child = f"{path}/{name}"
        if _children(handle, child) is None:
            tree[child] = handle.read_json(child)
        else:
            tree.update(_public_tree(handle, child))
    return tree


class Fixture:
    """A store, its grants and a service per person."""

    def __init__(self, store: SpaceStore, layout: StoreLayout) -> None:
        self.store = store
        self.layout = layout
        self.access = GrantedAccess(store)
        # Stores :meth:`second_store` handed out, closed with the fixture.
        self._second_stores: list[SpaceStore] = []

    def close(self) -> None:
        """Close the fixture's store and every second store it opened."""
        for store in (self.store, *self._second_stores):
            store.close()

    def service(self, user: int = 1, sessions: SessionStateReader | None = None) -> SpaceService:
        return SpaceService(self.store, self.access, SpaceViewer(person(user)), sessions)

    def snapshot(self) -> dict[str, bytes]:
        """Every stored file, to show a refused request wrote nothing."""
        return self.layout.snapshot()

    def file(self, relative: str) -> StoredFile:
        """One stored file by its store-relative path."""
        return self.layout.file(relative)

    def write_bytes(self, relative: str, data: bytes) -> None:
        """Place raw bytes under a path, as a stopped writer or corruption."""
        self.layout.write_bytes(relative, data)

    def revision_path(self, app: dict, revision_id: str) -> StoredFile:
        """A published revision's stored file, in the space's ``code/``."""
        return self.layout.file(f"spaces/{app['id']}/files/code/revisions/{revision_id}.json")

    def user_tree(self, user: str) -> list[str]:
        """Every raw path under one user's own scope, retired generations
        and internals included — for asserting nothing of it remains."""
        prefix = f"users/{_user_key(user, None)}"
        return [path for path in self.layout.snapshot() if path.startswith(prefix)]

    def user_folder(self, user: str, app: dict) -> list[str]:
        """Every file a user keeps for one space, read through the user's
        own public handle: the live logical paths, nothing resolved here."""
        return sorted(_public_tree(self.store.user_files(user), f"spaces/{app['id']}"))

    def stored_user_folder(self, user: str, app: dict) -> list[str]:
        """Every stored file of one user's folder for a space, by raw path —
        live or retired, at any generation — for asserting its bytes are gone."""
        key = _user_key(user, None)
        folder = re.compile(rf"users/{key}(\.g\d+)?/spaces/{app['id']}(\.g\d+)?/")
        return sorted(path for path in self.layout.snapshot() if folder.match(path))

    def second_store(self) -> SpaceStore:
        """Another store over the same storage and locks, as another replica."""
        if isinstance(self.store, LocalSpaceStore):
            assert self.layout.root is not None
            return LocalSpaceStore(str(self.layout.root))
        assert self.layout.fake is not None
        coordination: dict[str, object] = (
            {"engine": self.layout.engine}
            if self.layout.engine is not None
            else {"lock_coordinator": self.layout.locks}
        )
        store = DatabricksVolumeSpaceStore(
            VOLUME_URI,
            workspace_client=FakeWorkspaceClient(self.layout.fake),
            **coordination,  # type: ignore[arg-type]
        )
        self._second_stores.append(store)
        return store


@pytest.fixture
def spaces(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Fixture]:
    """The service over the local store, or the backend a case selects with
    :data:`ON_EACH_STORE` or :data:`ON_PRODUCTION_HANDLES`."""
    backend = getattr(request, "param", "local")
    if backend in ("local", "local-production"):
        root = tmp_path / "spaces"
        store: SpaceStore = (
            HookedStore(str(root)) if backend == "local" else LocalSpaceStore(str(root))
        )
        layout = StoreLayout(root=root)
    else:
        # The Databricks extra is needed only for the volume cases; local
        # cases collect and run without it.
        pytest.importorskip("databricks.sdk")
        import sqlalchemy

        files = FakeDatabricksFiles()
        # Real advisory locks on the worker's Postgres database, else the double.
        worker_uri = request.getfixturevalue("_worker_db_uri")
        if (
            worker_uri
            and sqlalchemy.engine.make_url(worker_uri).get_backend_name() == "postgresql"
        ):
            engine = sqlalchemy.create_engine(worker_uri)
            store = HookedVolumeStore(
                VOLUME_URI, engine=engine, workspace_client=FakeWorkspaceClient(files)
            )
            layout = StoreLayout(fake=files, engine=engine)
        else:
            locks = InProcessLocks()
            store = HookedVolumeStore(
                VOLUME_URI, lock_coordinator=locks, workspace_client=FakeWorkspaceClient(files)
            )
            layout = StoreLayout(fake=files, locks=locks)
    fixture = Fixture(store, layout)
    yield fixture
    fixture.close()
    if layout.engine is not None:
        layout.engine.dispose()


# Runs a case on both stores. Only scenarios whose outcome depends on the
# store's own layout use it: the write, crash and replica races of the changes
# suite, and the user-scope lifecycle. Everything else stays on the local
# store, keeping the input matrix at the layer each scenario tests.
ON_EACH_STORE = pytest.mark.parametrize("spaces", ["local", "volume"], indirect=True)


# Runs a case on the local store's own file handles, without the test hooks above: for a
# scenario whose asserted reads and writes must be the store's, with faults only at the OS or
# the clock.
ON_PRODUCTION_HANDLES = pytest.mark.parametrize("spaces", ["local-production"], indirect=True)


class OperationHistory:
    """The serving process's ``space_operation_history`` flag, flipped live with ``on``."""

    def __init__(self) -> None:
        self.on = True

    def flags(self) -> FeatureFlags:
        return FeatureFlags(frozenset({Feature.SPACE_OPERATION_HISTORY} if self.on else ()))


@pytest.fixture
def operation_history(monkeypatch: pytest.MonkeyPatch) -> OperationHistory:
    """Serve with ``space_operation_history`` on; a test turns it off with ``.on = False``."""
    switch = OperationHistory()
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", switch.flags)
    return switch


def watch(hub: SpaceUpdateHub, space_id: str, viewer: SpaceViewer) -> Cursor:
    """Register a socket of *viewer* on *space_id* and take the cursor its stream reads, as the
    update route does. Call on the event loop."""
    hub.subscribe(space_id, viewer.user_id, viewer.key)
    return hub.cursor(space_id, viewer.key)


async def delivered(cursor: Cursor) -> list[tuple[str, str, str, str, bool]]:
    """The changes the hub has appended to *cursor*'s logs, in sequence order, as
    ``(scope, collection, id, version, deleted)``. Changes published from the loop thread land
    once the loop runs its callbacks, so a few turns come first."""
    for _ in range(3):
        await asyncio.sleep(0)
    events = sorted([*cursor.space.entries, *cursor.viewer.entries], key=lambda e: e["seq"])
    return [(e["scope"], e["collection"], e["id"], e["version"], e["deleted"]) for e in events]
