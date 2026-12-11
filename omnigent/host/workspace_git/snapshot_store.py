"""Private Git stores that hold working-copy snapshots, under the host's own state directory.

A snapshot of a checkout's uncommitted work is a commit in a bare repository the host owns,
never in the checkout. Stores live under ``<data dir>/working-copy/<instance>/``, one
instance directory per running host, locked for that host's lifetime so two hosts never
share one. Before each use a store is checked: its config is the one the host wrote, and
nothing Git would read to redirect it, run code or rewrite history is present. A store that
fails the check is deleted and made again.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from omnigent.host.workspace_git.runner import (
    Deadline,
    GitError,
    GitProblem,
    GitRepository,
    init_bare_store,
)
from omnigent.process_logging import data_dir

try:
    import fcntl
except ImportError:  # Windows has no flock, so it keeps no snapshot stores.
    fcntl = None  # type: ignore[assignment]

_logger = logging.getLogger(__name__)


def supported() -> bool:
    """Whether this platform can lock an instance and open paths without following links."""
    return fcntl is not None and hasattr(os, "O_NOFOLLOW")


# Settings copied from the checkout into a store, with the values each may take; anything
# else in the checkout's config is never read into the store.
_COPIED_SETTINGS: dict[str, frozenset[str]] = {
    "core.ignorecase": frozenset({"true", "false"}),
    "core.precomposeunicode": frozenset({"true", "false"}),
    "core.symlinks": frozenset({"true", "false"}),
    "core.filemode": frozenset({"true", "false"}),
    "core.autocrlf": frozenset({"true", "false", "input"}),
    "core.eol": frozenset({"lf", "crlf", "native"}),
}
# Files Git reads that could redirect a store's config or objects, change its history or
# attributes, or run code; a store holding any of them is made again.
_MUST_BE_ABSENT = (
    "objects/info/alternates",
    "objects/info/http-alternates",
    "commondir",
    "gitdir",
    "config.worktree",
    "info/grafts",
    "info/attributes",
    "shallow",
)
_EXCLUDE_LIMIT = 1024 * 1024
# A store's objects, on disk, past which it's made again; its private index isn't counted.
MAX_STORE_OBJECT_BYTES = 512 * 1024 * 1024
MAX_STORES = 8
# Loose objects past which a store is packed after a publish.
LOOSE_OBJECTS_TO_PACK = 5_000
# How old an instance directory still being created may get before a sweep removes it.
_STALE_PENDING_S = 600.0
INDEX_NAME = "working-copy.index"


class StoreUnavailable(Exception):
    """This host can't keep snapshot stores: the state directory is unsafe or locked."""


class StoresBusy(StoreUnavailable):
    """Every store this host may keep has a capture running; one is free again soon."""


def stores_root() -> Path:
    """Where every host's snapshot instances live."""
    return data_dir() / "working-copy"


def _owned_directory(path: Path) -> bool:
    """Whether ``path`` is a real directory, reached without a symlink, owned by this user."""
    try:
        found = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(found.st_mode) and found.st_uid == os.getuid()


def _make_private_directory(path: Path) -> None:
    """Create ``path`` with mode 0700 if missing; refuse one that isn't a private directory."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    if not _owned_directory(path):
        raise StoreUnavailable(f"{path.name} isn't a private directory")
    os.chmod(path, 0o700)


def _real_chain(root: Path, path: Path) -> bool:
    """Whether every directory from ``root`` down to ``path`` is real and owned by this user."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    current = root
    if not _owned_directory(current):
        return False
    for part in relative.parts:
        current = current / part
        if not _owned_directory(current):
            return False
    return True


def _temporary_roots() -> tuple[Path, ...]:
    """The temporary directories sandboxes may write."""
    return (Path(tempfile.gettempdir()), Path("/tmp"))


def reachable_by_sandboxes(store: Path, workspace: Path) -> bool:
    """Whether a sandboxed agent working in ``workspace`` could write ``store``.

    Sandboxes may write their workspace and the system temporary directory; a store under
    either, or one whose path goes through a symlink, isn't used.
    """
    try:
        resolved = store.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    if resolved != store.absolute():
        return True  # reached through a symlink
    for root in (workspace, *_temporary_roots()):
        try:
            root_resolved = root.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved == root_resolved or resolved.is_relative_to(root_resolved):
            return True
    return False


def _require_safe_rmtree() -> None:
    """Refuse stores where rmtree could follow a symlink planted inside the tree it removes."""
    if not shutil.rmtree.avoids_symlink_attacks:
        raise StoreUnavailable("This platform can't remove a snapshot store safely")


def _remove_tree(path: Path) -> None:
    """Remove ``path`` without following symlinks inside it."""
    with contextlib.suppress(FileNotFoundError):
        if os.path.islink(path):
            os.unlink(path)
            return
        _require_safe_rmtree()
        shutil.rmtree(path)


def _try_lock(path: Path) -> int | None:
    """Open ``path`` without following a symlink and take an exclusive lock, or ``None``."""
    if fcntl is None or not supported():
        return None
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


class SnapshotInstance:
    """This host's directory of snapshot stores, locked for as long as the host runs.

    The directory is made under a pending name, locked, then renamed into place, so another
    host's sweep can never take the lock of one still being made.
    """

    def __init__(self, directory: Path, lock_fd: int) -> None:
        self.directory = directory
        self._lock_fd = lock_fd

    @classmethod
    def create(cls) -> SnapshotInstance:
        """Make and lock a new instance directory.

        :raises StoreUnavailable: When the state directory isn't private, or the lock fails.
        """
        if not supported():
            raise StoreUnavailable("This platform can't keep snapshot stores")
        _require_safe_rmtree()
        root = stores_root()
        _make_private_directory(root.parent)
        _make_private_directory(root)
        name = uuid.uuid4().hex
        pending = root / f".pending-{name}"
        _make_private_directory(pending)
        fd = _try_lock(pending / "lock")
        if fd is None:
            _remove_tree(pending)
            raise StoreUnavailable("The snapshot instance couldn't be locked")
        directory = root / name
        os.rename(pending, directory)
        # The lock file moved with its directory: it must still be the one this host holds.
        if os.fstat(fd).st_ino != os.stat(directory / "lock", follow_symlinks=False).st_ino:
            os.close(fd)
            raise StoreUnavailable("The snapshot instance's lock changed while it was made")
        return cls(directory, fd)

    def close(self) -> None:
        """Delete this host's stores and release the lock."""
        _remove_tree(self.directory)
        with contextlib.suppress(OSError):
            os.close(self._lock_fd)


def sweep_stale_instances(own: SnapshotInstance | None) -> int:
    """Delete the instance directories no running host holds; return how many went.

    Only directories owned by this user are touched, and only once their lock can be taken,
    which no live host allows. A directory still being made is left until it's old.
    """
    if not supported():
        return 0
    root = stores_root()
    if not _owned_directory(root):
        return 0
    removed = 0
    for entry in os.scandir(root):
        path = Path(entry.path)
        if own is not None and path == own.directory:
            continue
        if not _owned_directory(path):
            continue
        if entry.name.startswith(".pending-"):
            with contextlib.suppress(OSError):
                if time.time() - os.lstat(path).st_mtime < _STALE_PENDING_S:
                    continue
        fd = _try_lock(path / "lock")
        if fd is None:
            continue  # a live host holds it, or the lock isn't a plain file
        try:
            _remove_tree(path)
            removed += 1
        finally:
            os.close(fd)
    return removed


def _digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def object_bytes(store: Path) -> int:
    """Disk space a store's objects take; its private index isn't counted."""
    total = 0
    for directory, _subdirectories, names in os.walk(store / "objects", followlinks=False):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(directory, name)).st_blocks * 512
    return total


def loose_objects(store: Path) -> int:
    """How many loose objects a store holds."""
    count = 0
    with contextlib.suppress(OSError):
        for entry in os.scandir(store / "objects"):
            if len(entry.name) == 2 and entry.is_dir(follow_symlinks=False):
                count += sum(1 for _ in os.scandir(entry.path))
    return count


def _read_exclude(checkout: GitRepository) -> bytes:
    """The checkout's ``info/exclude``, if it's a regular file reached without a symlink."""
    path = checkout.common_directory / "info" / "exclude"
    try:
        # O_NONBLOCK so a FIFO planted here opens at once and is refused, instead of waiting
        # for a writer; a regular file reads the same either way.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return b""
    try:
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode) or found.st_size > _EXCLUDE_LIMIT:
            return b""
        return os.read(fd, _EXCLUDE_LIMIT)
    finally:
        os.close(fd)


async def _copied_settings(checkout: GitRepository, deadline: Deadline) -> dict[str, str]:
    """The allowlisted settings in the checkout's config, each value validated."""
    settings: dict[str, str] = {}
    for key, allowed in _COPIED_SETTINGS.items():
        try:
            output = await checkout.run_unchecked(["config", "--get", key], deadline=deadline)
        except GitError:
            continue
        value = output.stdout.decode("utf-8", "replace").strip().lower()
        if output.success and value in allowed:
            settings[key] = value
    return settings


_OBJECT_FORMATS = frozenset({"sha1", "sha256"})


async def _object_format(checkout: GitRepository, deadline: Deadline) -> str:
    """The checkout's object format; a store must match it to read the checkout's objects."""
    output = await checkout.run(["rev-parse", "--show-object-format"], deadline=deadline)
    found = output.decode("utf-8", "replace").strip()
    if found not in _OBJECT_FORMATS:
        raise StoreUnavailable(f"The checkout's object format {found!r} isn't supported")
    return found


def _config_text(settings: dict[str, str], object_format: str = "sha1") -> str:
    # A SHA-256 store needs format version 1 and the extension naming it.
    version = 0 if object_format == "sha1" else 1
    lines = [
        "[core]",
        f"\trepositoryformatversion = {version}",
        "\tbare = true",
        "\tlogAllRefUpdates = false",
        "\tsafecrlf = false",  # a global safecrlf would refuse a mixed-ending file
    ]
    lines += [f"\t{key.split('.', 1)[1]} = {value}" for key, value in sorted(settings.items())]
    if object_format != "sha1":
        lines += ["[extensions]", f"\tobjectformat = {object_format}"]
    lines += ["[gc]", "\tauto = 0", "[maintenance]", "\tauto = false", ""]
    return "\n".join(lines)


@dataclass
class SnapshotStore:
    """One checkout's store and what the host wrote into it.

    :param path: The bare repository.
    :param config_digest: Of the config the host wrote.
    :param exclude_digest: Of the ``info/exclude`` the host copied in.
    """

    path: Path
    config_digest: str
    exclude_digest: str | None
    # A checkout can keep this record after eviction and a rebuild at the same path.
    retired: bool = False

    @property
    def index(self) -> Path:
        return self.path / INDEX_NAME

    def intact(self) -> bool:
        """Whether the store is as the host left it; see the module docstring."""
        if self.retired:
            return False
        if not _real_chain(self.path.parent, self.path):
            return False
        for name in ("objects", "refs", "info", "hooks"):
            directory = self.path / name
            if os.path.lexists(directory) and not _owned_directory(directory):
                return False
        if _digest(self.path / "config") != self.config_digest:
            return False
        if _digest(self.path / "info" / "exclude") != self.exclude_digest:
            return False
        with contextlib.suppress(FileNotFoundError):
            if any(os.scandir(self.path / "hooks")):
                return False
        return not any(os.path.lexists(self.path / name) for name in _MUST_BE_ABSENT)


class SnapshotStores:
    """This host's stores, one per checkout, at most :data:`MAX_STORES`, oldest dropped.

    Every filesystem step runs in a worker thread, never on the host's event loop: hashing a
    store's files, walking its objects and removing a tree can each take long on a slow disk.
    """

    def __init__(self, instance: SnapshotInstance) -> None:
        self._instance = instance
        self._stores: OrderedDict[Path, SnapshotStore] = OrderedDict()
        # Checkouts with a capture running, whose stores are never evicted.
        self._in_use: set[Path] = set()
        # Captures of different checkouts check and drop stores from their own threads.
        self._lock = threading.Lock()
        # Store directories taken out of ``_stores`` and still being deleted; none is made
        # again at such a path until its deletion has finished.
        self._removing: Counter[Path] = Counter()
        self._removed = threading.Condition(self._lock)

    @contextlib.contextmanager
    def in_use(self, top_level: Path) -> Iterator[None]:
        """Keep ``top_level``'s store from eviction while its capture runs."""
        with self._lock:
            self._in_use.add(top_level)
        try:
            yield
        finally:
            with self._lock:
                self._in_use.discard(top_level)

    def current(self, top_level: Path) -> SnapshotStore | None:
        """The store kept for ``top_level`` now; evicting, forgetting or remaking replaces it."""
        with self._lock:
            return self._stores.get(top_level)

    def serves(self, top_level: Path, store: SnapshotStore) -> bool:
        """Whether ``store`` is still the one kept for ``top_level`` and passes its check.

        A record taken out is never kept again, so one still kept after its files were checked
        was kept throughout: they weren't a store made again at its path. Run it in a thread.
        """
        return (
            self.current(top_level) is store
            and store.intact()
            and self.current(top_level) is store
        )

    def path_for(self, top_level: Path) -> Path:
        """A checkout's store, keyed by its discovered top level."""
        key = hashlib.sha256(os.fsencode(str(top_level))).hexdigest()[:24]
        return self._instance.directory / key

    async def store_for(
        self, checkout: GitRepository, workspace: Path, deadline: Deadline
    ) -> SnapshotStore:
        """The checked store for ``checkout``, made again if it's missing, changed or too big.

        :param workspace: The workspace the checkout serves; a store it could reach is refused.
        :raises StoreUnavailable: When no store can be used safely.
        :raises GitError: When Git can't create one.
        """
        path = self.path_for(checkout.top_level)
        store = await asyncio.to_thread(self._usable, checkout.top_level, path, workspace)
        if store is not None:
            return store
        if not self._room_for(checkout.top_level):
            raise StoresBusy("Every snapshot store has a capture running")
        store = await self._create(path, checkout, deadline)
        await asyncio.to_thread(self._keep, checkout.top_level, store)
        return store

    def _usable(self, top_level: Path, path: Path, workspace: Path) -> SnapshotStore | None:
        """The kept store for ``top_level`` if it still passes its checks, else ``None``."""
        if os.path.islink(path):
            # A link planted where the store goes is removed, never followed.
            self._drop(top_level)
        if reachable_by_sandboxes(path, workspace) or reachable_by_sandboxes(path, top_level):
            raise StoreUnavailable("The snapshot store would be inside a sandbox's reach")
        with self._lock:
            store = self._stores.get(top_level)
        if store is None:
            return None
        if store.intact() and object_bytes(store.path) <= MAX_STORE_OBJECT_BYTES:
            with self._lock:
                if top_level in self._stores:
                    self._stores.move_to_end(top_level)
            return store
        _logger.info("Remaking a working-copy snapshot store that changed or grew")
        self._drop(top_level)
        return None

    def _room_for(self, top_level: Path) -> bool:
        """Whether a store for ``top_level`` fits: under the limit, or an idle one can go."""
        with self._lock:
            others = [kept for kept in self._stores if kept != top_level]
            return len(others) < MAX_STORES or any(kept not in self._in_use for kept in others)

    def _keep(self, top_level: Path, store: SnapshotStore) -> None:
        with self._lock:
            self._stores[top_level] = store
            excess = max(0, len(self._stores) - MAX_STORES)
            # The least recently used first, never one with a capture running. Each is taken
            # out while the lock is held, so a capture starting next can't be handed it.
            idle = [
                kept for kept in self._stores if kept not in self._in_use and kept != top_level
            ]
            evicted = [self._claim(kept) for kept in idle[:excess]]
            full = len(evicted) < excess
            if full:
                # Another checkout took the last place meanwhile: the limit holds.
                evicted.append(self._claim(top_level))
        for path in evicted:
            self._remove_claimed(path)
        if full:
            raise StoresBusy("Every snapshot store has a capture running")

    async def forget(self, top_level: Path) -> None:
        """Delete a checkout's store, e.g. after it was found changed."""
        await asyncio.to_thread(self._drop, top_level)

    def _drop(self, top_level: Path) -> None:
        with self._lock:
            path = self._claim(top_level)
        self._remove_claimed(path)

    def _claim(self, top_level: Path) -> Path:
        """Take ``top_level``'s store out for deletion; the caller holds the lock."""
        store = self._stores.pop(top_level, None)
        if store is not None:
            store.retired = True
        path = store.path if store is not None else self.path_for(top_level)
        self._removing[path] += 1
        return path

    def _remove_claimed(self, path: Path) -> None:
        try:
            _remove_tree(path)
        finally:
            with self._lock:
                self._removing[path] -= 1
                if not self._removing[path]:
                    del self._removing[path]
                self._removed.notify_all()

    def _wait_until_removed(self, path: Path) -> None:
        with self._lock:
            self._removed.wait_for(lambda: path not in self._removing)

    async def _create(
        self, path: Path, checkout: GitRepository, deadline: Deadline
    ) -> SnapshotStore:
        object_format = await _object_format(checkout, deadline)
        await asyncio.to_thread(self._wait_until_removed, path)
        await asyncio.to_thread(_remove_tree, path)
        await init_bare_store(path, deadline, object_format)
        settings = await _copied_settings(checkout, deadline)
        return await asyncio.to_thread(self._configure, path, checkout, settings, object_format)

    def _configure(
        self,
        path: Path,
        checkout: GitRepository,
        settings: dict[str, str],
        object_format: str,
    ) -> SnapshotStore:
        """Write a new store's config and exclude file, and check it like any other."""
        if not _real_chain(self._instance.directory, path):
            _remove_tree(path)
            raise StoreUnavailable("The snapshot store isn't a private directory")
        config = _config_text(settings, object_format)
        (path / "config").write_text(config)
        info = path / "info"
        with contextlib.suppress(FileExistsError):
            os.mkdir(info, 0o700)
        exclude = _read_exclude(checkout)
        exclude_digest = None
        if exclude:
            (info / "exclude").write_bytes(exclude)
            exclude_digest = hashlib.sha256(exclude).hexdigest()
        with contextlib.suppress(FileNotFoundError):
            for entry in os.scandir(path / "hooks"):
                _remove_tree(Path(entry.path))
        store = SnapshotStore(
            path=path,
            config_digest=hashlib.sha256(config.encode()).hexdigest(),
            exclude_digest=exclude_digest,
        )
        if not store.intact():
            _remove_tree(path)
            raise StoreUnavailable("The new snapshot store didn't pass its own check")
        return store


def is_missing_object_error(error: GitError) -> bool:
    """Whether Git failed because an object a snapshot needs is gone, e.g. after a gc."""
    return error.problem is GitProblem.MISSING_OBJECT
