"""Shared setup for the space service tests: a store and explicit grants.

Every scenario runs over both stores: the local one, and the UC-volume one
over the fake Files API with in-process locks, so the service and document
layers keep both stores' contract. The ``Fixture`` exposes each store's files
through layout-neutral helpers (:meth:`Fixture.snapshot`, :class:`StoredFile`)
so scenarios assert on content, not on where a store keeps it.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest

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
    ) -> None:
        self.root = root
        self.fake = fake
        self.locks = locks

    def snapshot(self) -> dict[str, bytes]:
        """Every stored file, keyed by its store-relative path."""
        if self.root is not None:
            return {
                str(path.relative_to(self.root)): path.read_bytes()
                for path in sorted(self.root.rglob("*"))
                if path.is_file()
            }
        assert self.fake is not None
        return {
            self._relative(path): entry.content
            for path, entry in sorted(self.fake.tree().items())
            if not entry.is_directory
        }

    @staticmethod
    def _relative(volume_path: str) -> str:
        """A volume path back to its store-relative form."""
        return volume_path.removeprefix(f"{VOLUME_ROOT}/")

    def file(self, relative: str) -> StoredFile:
        """One stored file by its store-relative path."""
        if self.root is not None:
            return StoredFile(self.root / relative, None, None)
        assert self.fake is not None
        return StoredFile(None, self.fake, f"{VOLUME_ROOT}/{relative}")

    def glob(self, directory: str, pattern: str) -> list[StoredFile]:
        """Files under one directory matching a ``rglob`` pattern, any depth."""
        if self.root is not None:
            return [
                StoredFile(path, None, None)
                for path in sorted((self.root / directory).rglob(pattern))
                if path.is_file()
            ]
        assert self.fake is not None
        prefix = f"{VOLUME_ROOT}/{directory}".rstrip("/")
        return [
            StoredFile(None, self.fake, path)
            for path, entry in sorted(self.fake.tree().items())
            if not entry.is_directory
            and path.startswith(f"{prefix}/")
            and self._matches(path, pattern)
        ]

    @staticmethod
    def _matches(path: str, pattern: str) -> bool:
        if "/" not in pattern:
            # ``rglob`` matches a bare name at any depth.
            return fnmatch.fnmatch(path.rsplit("/", 1)[-1], pattern)
        parts = path.split("/")
        wanted = pattern.split("/")
        if len(parts) < len(wanted):
            return False

        def accept(part_index: int, wanted_index: int) -> bool:
            while wanted_index < len(wanted):
                if wanted[wanted_index] == "**":
                    # It crosses directories: try it ending anywhere ahead.
                    for ahead in range(part_index, len(parts) + 1):
                        if accept(ahead, wanted_index + 1):
                            return True
                    return False
                if part_index >= len(parts) or not fnmatch.fnmatch(
                    parts[part_index], wanted[wanted_index]
                ):
                    return False
                part_index += 1
                wanted_index += 1
            return part_index == len(parts)

        # ``rglob`` anchors the pattern anywhere below the directory.
        return any(accept(start, 0) for start in range(len(parts)))

    def write_bytes(self, relative: str, data: bytes) -> None:
        """Place raw bytes under a path, as a stopped writer or corruption."""
        target = self.file(relative)
        if self.root is not None:
            assert target._path is not None
            target._path.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


class Fixture:
    """A store, its grants and a service per person."""

    def __init__(self, store: SpaceStore, layout: StoreLayout) -> None:
        self.store = store
        self.layout = layout
        self.access = GrantedAccess(store)

    def service(self, user: int = 1, sessions: SessionStateReader | None = None) -> SpaceService:
        return SpaceService(self.store, self.access, SpaceViewer(person(user)), sessions)

    def snapshot(self) -> dict[str, bytes]:
        """Every stored file, to show a refused request wrote nothing."""
        return self.layout.snapshot()

    def file(self, relative: str) -> StoredFile:
        """One stored file by its store-relative path."""
        return self.layout.file(relative)

    def glob(self, directory: str, pattern: str) -> list[StoredFile]:
        """Files under one directory tree matching an ``rglob`` pattern."""
        return self.layout.glob(directory, pattern)

    def write_bytes(self, relative: str, data: bytes) -> None:
        """Place raw bytes under a path, as a stopped writer or corruption."""
        self.layout.write_bytes(relative, data)

    def revision_path(self, app: dict, revision_id: str) -> StoredFile:
        """A published revision's stored file, in the space's ``code/``."""
        return self.layout.file(f"spaces/{app['id']}/files/code/revisions/{revision_id}.json")

    def user_tree(self, user: str) -> list[StoredFile]:
        """Every file in one user's own scope."""
        return self.layout.glob(f"users/{_user_key(user, None)}", "*")

    def user_folder(self, user: str, app: dict) -> list[StoredFile]:
        """Every file a user keeps for one space, in their own scope."""
        return self.layout.glob(f"users/{_user_key(user, None)}/spaces/{app['id']}", "*")

    def second_store(self) -> SpaceStore:
        """Another store over the same storage and locks, as another replica."""
        if isinstance(self.store, LocalSpaceStore):
            assert self.layout.root is not None
            return LocalSpaceStore(str(self.layout.root))
        assert self.layout.fake is not None and self.layout.locks is not None
        return DatabricksVolumeSpaceStore(
            VOLUME_URI,
            lock_coordinator=self.layout.locks,
            workspace_client=FakeWorkspaceClient(self.layout.fake),
        )


@pytest.fixture(params=["local", "volume"])
def spaces(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Fixture]:
    if request.param == "local":
        store: SpaceStore = HookedStore(str(tmp_path / "spaces"))
        layout = StoreLayout(root=tmp_path / "spaces")
    else:
        files = FakeDatabricksFiles()
        locks = InProcessLocks()
        store = HookedVolumeStore(
            VOLUME_URI,
            lock_coordinator=locks,
            workspace_client=FakeWorkspaceClient(files),
        )
        layout = StoreLayout(fake=files, locks=locks)
    yield Fixture(store, layout)


# The volume store runs where a scenario exercises store behavior: the write,
# crash and replica races of the changes suite, and the user-scope lifecycle.
# The rest of the service suites stay on the local store, keeping the input
# matrix at the layer each scenario actually tests.
_VOLUME_STORE_TEST_FILES = frozenset({"test_space_changes.py", "test_space_user_folders.py"})


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    items[:] = [
        item
        for item in items
        if "[volume]" not in item.nodeid or Path(item.fspath).name in _VOLUME_STORE_TEST_FILES
    ]
