"""The host's private working-copy snapshot stores: where they live, who owns them, and
what makes the host refuse or remake one."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path

import pytest

from omnigent.host.workspace_git import snapshot_store
from omnigent.host.workspace_git.runner import Deadline, GitRepository
from omnigent.host.workspace_git.snapshot_store import (
    SnapshotInstance,
    SnapshotStores,
    StoreUnavailable,
    reachable_by_sandboxes,
    sweep_stale_instances,
)
from tests.host.test_workspace_git_runner import _git, _repository

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stores use POSIX locks")


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private data dir; pytest's tmp_path is under /tmp, which stores otherwise refuse."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(snapshot_store, "_temporary_roots", lambda: ())
    return tmp_path / "data"


async def _checkout(root: Path) -> GitRepository:
    repository = await GitRepository.discover(root, Deadline(10))
    assert repository is not None
    return repository


async def _store(
    tmp_path: Path,
) -> tuple[SnapshotStores, GitRepository, snapshot_store.SnapshotStore]:
    instance = SnapshotInstance.create()
    stores = SnapshotStores(instance)
    checkout = await _checkout(_repository(tmp_path / "repo"))
    store = await stores.store_for(checkout, checkout.top_level, Deadline(10))
    return stores, checkout, store


async def test_a_store_lives_in_this_hosts_locked_instance_under_the_data_dir(
    data: Path, tmp_path: Path
) -> None:
    _stores, _, store = await _store(tmp_path)

    instance = store.path.parent
    assert instance.parent == data / "working-copy"
    assert oct(os.stat(instance).st_mode & 0o777) == "0o700"
    hooks = store.path / "hooks"
    assert (store.path / "HEAD").is_file() and (not hooks.exists() or not any(hooks.iterdir()))
    assert "auto = 0" in (store.path / "config").read_text()


def test_two_hosts_never_share_an_instance_and_a_sweep_leaves_live_ones(data: Path) -> None:
    first, second = SnapshotInstance.create(), SnapshotInstance.create()
    stale = SnapshotInstance.create()
    stale_directory = stale.directory
    os.close(stale._lock_fd)  # its host died without cleaning up

    removed = sweep_stale_instances(first)

    assert first.directory != second.directory
    assert removed == 1 and not stale_directory.exists()
    assert first.directory.exists() and second.directory.exists()
    first.close()
    second.close()
    assert not first.directory.exists()


def test_a_sweep_leaves_an_instance_still_being_made(data: Path) -> None:
    own = SnapshotInstance.create()
    pending = data / "working-copy" / ".pending-other"
    pending.mkdir(mode=0o700)
    (pending / "lock").write_text("")

    assert sweep_stale_instances(own) == 0
    assert pending.exists()


def test_a_platform_whose_rmtree_follows_symlinks_keeps_no_stores(
    data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_store.shutil.rmtree, "avoids_symlink_attacks", False)

    with pytest.raises(StoreUnavailable):
        SnapshotInstance.create()
    assert not (data / "working-copy").exists()


@pytest.mark.parametrize(
    "planted",
    [
        "objects/info/alternates",
        "objects/info/http-alternates",
        "commondir",
        "gitdir",
        "config.worktree",
        "info/grafts",
        "info/attributes",
        "shallow",
        "hooks/pre-commit",
    ],
)
async def test_a_store_with_a_planted_file_is_made_again_before_use(
    data: Path, tmp_path: Path, planted: str
) -> None:
    stores, checkout, store = await _store(tmp_path)
    target = store.path / planted
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("/elsewhere\n")

    again = await stores.store_for(checkout, checkout.top_level, Deadline(10))

    assert not again.path.joinpath(planted).exists()
    assert again.intact()


async def test_a_store_with_rewritten_config_is_made_again_before_use(
    data: Path, tmp_path: Path
) -> None:
    stores, checkout, store = await _store(tmp_path)
    with (store.path / "config").open("a") as config:
        config.write('[filter "evil"]\n\tclean = touch /tmp/ran\n')

    again = await stores.store_for(checkout, checkout.top_level, Deadline(10))

    assert "evil" not in (again.path / "config").read_text()


async def test_only_allowlisted_checkout_settings_reach_the_store(
    data: Path, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    _git(root, "config", "core.ignorecase", "true")
    _git(root, "config", "core.fsmonitor", "touch /tmp/ran")
    _git(root, "config", "filter.evil.clean", "touch /tmp/ran")
    stores = SnapshotStores(SnapshotInstance.create())
    checkout = await _checkout(root)

    store = await stores.store_for(checkout, root, Deadline(10))

    config = (store.path / "config").read_text()
    assert "ignorecase = true" in config
    assert "fsmonitor" not in config and "evil" not in config


async def test_a_store_a_sandbox_could_reach_is_refused(data: Path, tmp_path: Path) -> None:
    stores = SnapshotStores(SnapshotInstance.create())
    checkout = await _checkout(_repository(tmp_path / "repo"))

    with pytest.raises(StoreUnavailable):
        await stores.store_for(checkout, data.parent, Deadline(10))  # a workspace holding it


def test_paths_through_a_symlink_or_in_the_temporary_directory_are_out_of_bounds(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    workspace = tmp_path / "workspace"

    assert reachable_by_sandboxes(tmp_path / "link" / "store", workspace)
    assert reachable_by_sandboxes(Path("/tmp/omnigent-store"), workspace)


async def test_a_symlinked_store_directory_is_made_again(data: Path, tmp_path: Path) -> None:
    stores, checkout, store = await _store(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    snapshot_store._remove_tree(store.path)
    store.path.symlink_to(elsewhere)

    again = await stores.store_for(checkout, checkout.top_level, Deadline(10))

    assert not again.path.is_symlink() and again.intact()
    assert not any(elsewhere.iterdir())


async def test_a_store_past_its_object_cap_is_made_again(
    data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores, checkout, store = await _store(tmp_path)
    (store.path / "objects" / "ab").mkdir()
    (store.path / "objects" / "ab" / "cdef").write_bytes(b"x" * 8192)
    (store.path / "index-sized-file").write_bytes(b"x" * 65536)  # outside objects/: not counted
    monkeypatch.setattr(snapshot_store, "MAX_STORE_OBJECT_BYTES", 4096)

    again = await stores.store_for(checkout, checkout.top_level, Deadline(10))

    assert not (again.path / "objects" / "ab").exists()


def test_a_fifo_planted_as_the_checkouts_exclude_file_is_refused_without_waiting(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path / "repo")
    exclude = root / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.unlink(missing_ok=True)
    os.mkfifo(exclude)
    checkout = asyncio.run(_checkout(root))
    read: list[bytes] = []
    # A thread, so a reader that waits for a writer can't hang the test's own event loop.
    reader = threading.Thread(
        target=lambda: read.append(snapshot_store._read_exclude(checkout)), daemon=True
    )

    reader.start()
    reader.join(timeout=5)
    stuck = reader.is_alive()
    if stuck:  # let the waiting open finish, so the thread ends
        os.close(os.open(exclude, os.O_WRONLY | os.O_NONBLOCK))
        reader.join(timeout=5)

    assert not stuck
    assert read == [b""]


async def test_a_capture_that_starts_while_its_store_is_being_evicted_gets_a_whole_new_store(
    data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another checkout evicts this one's idle store, and this one starts capturing meanwhile."""
    monkeypatch.setattr(snapshot_store, "MAX_STORES", 1)
    stores = SnapshotStores(SnapshotInstance.create())
    first = await _checkout(_repository(tmp_path / "first"))
    second = await _checkout(_repository(tmp_path / "second"))
    await stores.store_for(first, first.top_level, Deadline(10))
    first_path = stores.path_for(first.top_level)
    deleting, finish_deleting = threading.Event(), threading.Event()
    real_remove = snapshot_store._remove_tree

    def held_removal(path: Path) -> None:
        if path == first_path and not deleting.is_set():
            deleting.set()  # the eviction has chosen it and is deleting it now
            assert finish_deleting.wait(10)
        real_remove(path)

    remaking = threading.Event()
    real_wait = stores._wait_until_removed

    def observed_wait(path: Path) -> None:
        if path == first_path:
            remaking.set()  # the capture is making its store again, behind the deletion
        real_wait(path)

    monkeypatch.setattr(snapshot_store, "_remove_tree", held_removal)
    monkeypatch.setattr(stores, "_wait_until_removed", observed_wait)
    try:
        evicting = asyncio.ensure_future(stores.store_for(second, second.top_level, Deadline(10)))
        assert await asyncio.to_thread(deleting.wait, 10)

        with stores.in_use(first.top_level):
            returning = asyncio.ensure_future(
                stores.store_for(first, first.top_level, Deadline(10))
            )
            # It isn't handed the store being deleted; it waits to make one where it was.
            assert await asyncio.to_thread(remaking.wait, 10)
            assert not returning.done()
            finish_deleting.set()
            store = await returning
            await evicting

            assert store.intact() and first_path.is_dir()
    finally:
        finish_deleting.set()  # never leave the deleting thread waiting
