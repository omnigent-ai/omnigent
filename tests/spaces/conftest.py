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

import fnmatch
import re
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

_POINTER_SEG = ".p"
_POINTER_LEAF = ".ptr"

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


_GEN = re.compile(r"\.(g[0-9]+)$")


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
        """Every stored file, keyed by its store-relative path.

        The volume's keys are the live logical paths: pointer files and
        doomed trees are the store's internals, not the space's content.
        """
        if self.root is not None:
            return {
                str(path.relative_to(self.root)): path.read_bytes()
                for path in sorted(self.root.rglob("*"))
                if path.is_file()
            }
        assert self.fake is not None
        tree = self.fake.tree()
        pointers = self._pointers(tree)
        snapshot: dict[str, bytes] = {}
        for path, entry in sorted(tree.items()):
            if entry.is_directory:
                continue
            logical = self._logical(path, pointers)
            if logical is None:
                continue
            snapshot[logical] = entry.content
        return snapshot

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
        tree = self.fake.tree()
        pointers = self._pointers(tree)
        prefix = directory.strip("/")
        shown: set[str] = set()
        for path, entry in sorted(tree.items()):
            if entry.is_directory:
                continue
            logical = self._logical(path, pointers)
            if logical is None or not self._under(logical, prefix):
                continue
            if self.__class__._matches(logical[len(prefix) + 1 :] if prefix else logical, pattern):
                shown.add(logical)
        return [
            StoredFile(None, self.fake, self._physical_of(logical, pointers))
            for logical in sorted(shown)
        ]

    @staticmethod
    def _under(path: str, prefix: str) -> bool:
        return path.startswith(f"{prefix}/") if prefix else not path.startswith(".")

    def _pointers(self, tree: dict) -> dict[str, int]:
        """The store's generation pointers, keyed by the logical path they detach.

        A pointer file lives at ``<scope>/.p/<logical path>/@ptr`` — for a
        space the scope is ``spaces/<id>`` and content keys carry ``files/``;
        for a user scope the pointer tree hangs at ``users/.p/<key>`` and the
        root pointer is the key itself.
        """
        pointers: dict[str, int] = {}
        for path, entry in tree.items():
            if entry.is_directory:
                continue
            parts = path[len(VOLUME_ROOT) + 1 :].split("/")
            if _POINTER_SEG not in parts or parts[-1] != _POINTER_LEAF:
                continue
            cut = parts.index(_POINTER_SEG)
            scope_root = parts[:cut]
            mirror = parts[cut + 1 : -1]
            match = _GEN.search(scope_root[-1])
            if match is not None:
                scope_root[-1] = scope_root[-1][: match.start()]
            if scope_root[0] == "spaces":
                key = [*scope_root, "files", *mirror]
            else:
                key = [*scope_root, *mirror]
            try:
                pointers["/".join(key)] = int(entry.content)
            except ValueError:
                continue
        return pointers

    def _logical(self, path: str, pointers: dict[str, int]) -> str | None:
        """A file's live logical path, or ``None`` when it is internal or doomed.

        A detached directory is live only at its pointer's generation: the
        plain directory and stale generations are doomed trees, and the
        pointer mirror itself is internal.
        """
        parts = path[len(VOLUME_ROOT) + 1 :].split("/")
        if _POINTER_SEG in parts or parts[0] == ".trash":
            return None
        logical: list[str] = []
        for part in parts:
            prefix = "/".join(logical)
            match = _GEN.search(part)
            plain = part[: match.start()] if match is not None else part
            pointer = pointers.get(f"{prefix}/{plain}" if prefix else plain)
            if pointer is not None:
                if match is None or part[match.start() + 2 :] != str(pointer):
                    return None  # The plain directory, or a stale generation.
                logical.append(plain)
                continue
            if match is not None:
                return None  # A generation with no pointer for it: stale.
            logical.append(part)
        return "/".join(logical)

    def _physical_of(self, logical: str, pointers: dict[str, int]) -> str:
        """The live physical path a logical path resolves to."""
        parts = logical.split("/")
        physical: list[str] = []
        for index, part in enumerate(parts):
            prefix = "/".join(parts[:index])
            pointer = pointers.get(f"{prefix}/{part}" if prefix else part)
            physical.append(f"{part}.g{pointer}" if pointer is not None else part)
        return f"{VOLUME_ROOT}/{'/'.join(physical)}"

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
        # The Databricks extra is needed only for the volume cases; local
        # cases collect and run without it.
        pytest.importorskip("databricks.sdk")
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

# Inside those files, cases whose logic the backend cannot change — cursor
# arithmetic and sequence rules — stay on the local store alone.
_LOCAL_ONLY_CASES = frozenset(
    {
        "test_without_a_cursor_the_answer_is_a_resync_with_a_cursor",
        "test_reads_leave_nothing_to_read",
        "test_a_refused_write_is_not_a_change_but_the_sequence_still_answers",
        "test_a_reader_far_behind_is_told_to_resync",
        "test_a_cursor_from_another_space_is_answered_with_resync",
        "test_malformed_numeric_cursor_parts_are_answered_with_resync",
        "test_a_cursor_ahead_of_the_sequence_end_is_answered_with_resync",
        "test_a_backlog_larger_than_one_read_is_answered_with_resync",
        # Higher-layer decisions the volume backend repeats unchanged.
        "test_a_replace_moves_its_collection",
        "test_a_delete_moves_its_collection",
        "test_scopes_do_not_leak_between_shared_and_viewer_collections",
        "test_each_editor_sees_and_builds_on_only_their_own_drafts",
        "test_an_editor_publishes_their_own_draft_and_no_one_elses",
        "test_a_viewer_reaches_no_ones_drafts_or_space_session",
        "test_the_viewer_secret_stays_in_the_spaces_shared_bookkeeping",
    }
)


def _selected_volume_store(item: pytest.Item) -> bool:
    """Whether the case's own parameters selected the volume store.

    Fixture parameters land in the callspec, including parametrized
    fixtures, so this reads the selected backend instead of matching the
    rendered node id (whose compound parameter IDs hide the marker).
    """
    callspec = getattr(item, "callspec", None)
    return callspec is not None and callspec.params.get("spaces") == "volume"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep the volume store's parametrization to the files that exercise it."""
    kept = [
        item
        for item in items
        if not _selected_volume_store(item)
        or (
            Path(item.fspath).name in _VOLUME_STORE_TEST_FILES
            and getattr(item, "originalname", item.name) not in _LOCAL_ONLY_CASES
        )
    ]
    deselected = [item for item in items if item not in kept]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = kept
