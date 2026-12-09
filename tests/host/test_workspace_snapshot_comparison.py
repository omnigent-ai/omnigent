"""Working-copy comparisons served from the latest snapshot commit, behind the flag."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    CHANGE_STATUS_ADDED,
    CHANGE_STATUS_MODIFIED,
    COMPARISON_KIND_BRANCH_POINT,
    COMPARISON_KIND_LAST_COMMIT,
    COMPARISON_PROBLEM_MULTIPLE_REPOSITORIES,
    NESTED_REPOSITORY_HANDLING_AS_GITLINK,
    NESTED_REPOSITORY_HANDLING_AS_MULTIPLE_REPOSITORIES,
    NESTED_REPOSITORY_HANDLING_UNSPECIFIED,
    Comparison,
    ListBranchCommitsRequest,
    ListWorkingCopyChangesRequest,
    NestedRepositoryHandling,
    ReadBaseFileRequest,
)
from omnigent.host.workspace_git import (
    snapshot_capture,
    snapshot_store,
    snapshot_subscriptions,
    snapshots,
    working_copy,
)
from omnigent.host.workspace_git.comparison import list_branch_commits
from omnigent.host.workspace_git.runner import Deadline, GitRepository
from omnigent.host.workspace_git.working_copy import list_working_copy_changes, read_base_file
from tests._helpers.polling import poll_until_async
from tests.host.test_workspace_git_runner import _git, _repository
from tests.host.test_workspace_git_working_copy import _add_remote

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stores use POSIX locks")


@pytest.fixture
async def snapshots_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(snapshot_store, "_temporary_roots", lambda: ())
    monkeypatch.setattr(snapshots, "enabled", lambda: True)
    monkeypatch.setattr(snapshots, "_host", snapshots._Host())
    yield
    await snapshots.close()


def _no_live_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail if a request lists the working tree, whose untracked walk takes minutes in a
    large checkout."""

    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a request listed the working tree")

    monkeypatch.setattr(working_copy, "list_changes", refuse)


async def _changes(  # type: ignore[no-untyped-def]
    root: Path,
    kind: int = COMPARISON_KIND_LAST_COMMIT,
    *,
    from_snapshot: bool = True,
    nested_repositories: NestedRepositoryHandling = NESTED_REPOSITORY_HANDLING_UNSPECIFIED,
):
    return await list_working_copy_changes(
        root,
        ListWorkingCopyChangesRequest(
            comparison=Comparison(kind=kind),  # type: ignore[arg-type]
            from_snapshot=from_snapshot,
            nested_repositories=nested_repositories,
        ),
    )


def _commits_request(**fields: object) -> ListBranchCommitsRequest:
    return ListBranchCommitsRequest(base_revision="HEAD", include_working_copy=True, **fields)  # type: ignore[arg-type]


async def _captured(root: Path, kind: int = COMPARISON_KIND_LAST_COMMIT):  # type: ignore[no-untyped-def]
    """Ask until the response comes from a finished snapshot."""
    await _changes(root, kind)
    manager = snapshots.working_copy_snapshots()
    assert manager is not None
    await poll_until_async(
        lambda: (
            not any(
                state.capturing is not None and not state.capturing.done()
                for state in manager._checkouts.values()
            )
        ),
        timeout_s=30,
    )
    return await _changes(root, kind)


async def test_the_first_request_lists_committed_changes_and_never_waits(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    _no_live_listing(monkeypatch)

    first = await _changes(root)

    assert list(first.files) == []  # against HEAD, committed changes alone are none
    assert first.base.snapshot.capturing and not first.base.snapshot.commit


async def test_a_later_request_lists_edits_and_untracked_files_from_the_snapshot(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    (root / "new.txt").write_text("new\n")
    _no_live_listing(monkeypatch)

    response = await _captured(root)

    statuses = {file.path: file.status for file in response.files}
    assert statuses == {"a.txt": CHANGE_STATUS_MODIFIED, "new.txt": CHANGE_STATUS_ADDED}
    assert all(file.committed.object and not file.HasField("working") for file in response.files)
    snapshot = response.base.snapshot
    assert snapshot.commit and snapshot.captured_at_unix > 0
    assert response.base.head == _git(root, "rev-parse", "HEAD").strip()

    edited = next(file for file in response.files if file.path == "a.txt")
    request = ReadBaseFileRequest(
        commit=snapshot.commit, path="a.txt", object=edited.committed.object
    )
    chunks = [chunk async for chunk in read_base_file(root, request)]
    assert b"".join(chunk.data for chunk in chunks) == b"edited\n"

    # A newer snapshot is published while the page still shows this listing.
    (root / "a.txt").write_text("edited again\n")
    await _recaptured(root)
    chunks = [chunk async for chunk in read_base_file(root, request)]
    assert b"".join(chunk.data for chunk in chunks) == b"edited\n"


async def _recaptured(root: Path) -> None:
    """Capture again now and wait for it, as a later refresh would."""
    manager = snapshots.working_copy_snapshots()
    assert manager is not None
    repository = await GitRepository.discover(root, Deadline(10))
    assert repository is not None
    before = manager.published(repository)
    manager.mark_stale(repository)
    await _captured(root)
    after = manager.published(repository)
    assert after is not None and before is not None and after.commit != before.commit


async def test_a_snapshot_no_longer_kept_asks_the_client_to_list_again(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_capture, "KEPT_SNAPSHOTS", 1)
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    response = await _captured(root)
    edited = next(file for file in response.files if file.path == "a.txt")
    request = ReadBaseFileRequest(
        commit=response.base.snapshot.commit, path="a.txt", object=edited.committed.object
    )
    (root / "a.txt").write_text("edited again\n")
    await _recaptured(root)

    with pytest.raises(ConnectError) as refused:
        _ = [chunk async for chunk in read_base_file(root, request)]

    # The code a client treats as a comparison that changed since it was listed.
    assert refused.value.code == Code.FAILED_PRECONDITION


async def test_the_branch_point_comparison_also_comes_from_the_snapshot(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    _add_remote(root, "origin")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    (root / "new.txt").write_text("new\n")
    _no_live_listing(monkeypatch)

    response = await _captured(root, COMPARISON_KIND_BRANCH_POINT)

    assert response.base.snapshot.commit
    assert [file.path for file in response.files] == ["new.txt"]


async def test_heads_commit_list_carries_the_working_copy_above_it(
    snapshots_on: None, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "new.txt").write_text("new\n")
    await _captured(root)

    listed = await list_branch_commits(root, _commits_request())

    assert listed.working_copy.commit
    assert listed.working_copy.commit == (await _changes(root)).base.snapshot.commit


async def test_a_snapshot_whose_objects_went_missing_falls_back_to_committed_changes(
    snapshots_on: None, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "new.txt").write_text("new\n")
    captured = await _captured(root)
    assert captured.base.snapshot.commit
    manager = snapshots.working_copy_snapshots()
    assert manager is not None
    store = next(iter(manager._checkouts.values())).store
    assert store is not None
    shutil.rmtree(store.git_directory / "objects")
    (store.git_directory / "objects").mkdir()
    # A change, so the recapture makes a new commit rather than writing the lost one again.
    (root / "later.txt").write_text("later\n")

    response = await _changes(root)

    # Committed changes alone, so the page must read it as pending, never as clean.
    assert not response.base.snapshot.commit and list(response.files) == []
    assert response.base.snapshot.captured_at_unix == 0 and response.base.snapshot.capturing
    recaptured = await _captured(root)
    assert recaptured.base.snapshot.commit and recaptured.base.snapshot.captured_at_unix > 0
    assert [file.path for file in recaptured.files] == ["later.txt", "new.txt"]


@pytest.mark.parametrize("recapture", ["read", "capture request"])
@pytest.mark.parametrize(
    "rebuild_before_reads",
    [False, True],
    ids=["store-not-yet-rebuilt", "store-rebuilt-before-reads"],
)
async def test_a_checkout_whose_store_was_evicted_reads_as_pending_then_shows_its_changes(
    snapshots_on: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rebuild_before_reads: bool,
    recapture: str,
) -> None:
    """Visiting more checkouts than the host keeps stores for, then coming back.

    An evicted store stays pending even if it was rebuilt before the checkout was read. The
    recapture starts from a read of the checkout, or from a request for a capture.
    """
    monkeypatch.setattr(snapshot_store, "MAX_STORES", 1)
    first = _repository(tmp_path / "first")
    (first / "new.txt").write_text("new\n")
    other = _repository(tmp_path / "other")
    (other / "a.txt").write_text("edited\n")
    assert (await _captured(first)).base.snapshot.commit
    await _captured(other)  # its store takes the only place, so the first checkout's goes
    if rebuild_before_reads:
        manager = snapshots.working_copy_snapshots()
        assert manager is not None
        repository = await GitRepository.discover(first, Deadline(10))
        assert repository is not None
        await manager._stores.store_for(repository, first, Deadline(10))
    # The recapture the next read starts waits once it has made the store again, at the same
    # path: the reads in between must still not offer the snapshot that store lost.
    remade, release = asyncio.Event(), asyncio.Event()
    real_store_for = snapshot_store.SnapshotStores.store_for

    async def held(*args: Any, **kwargs: Any) -> Any:
        store = await real_store_for(*args, **kwargs)
        remade.set()
        await release.wait()
        return store

    monkeypatch.setattr(snapshot_store.SnapshotStores, "store_for", held)

    if recapture == "read":
        if rebuild_before_reads:
            # Read commits first: _changes' missing-object fallback would hide the stale record.
            first_listed = await list_branch_commits(first, _commits_request())
            assert not first_listed.working_copy.commit
        returning = await _changes(first)
        assert not returning.base.snapshot.commit and list(returning.files) == []
    else:
        # Seconds after the last capture, which a request would otherwise answer with.
        manager = snapshots.working_copy_snapshots()
        assert manager is not None
        repository = await GitRepository.discover(first, Deadline(10))
        assert repository is not None
        handle = await manager.request_capture(repository, first)
        answer = await asyncio.wait_for(anext(handle.updates()), 15)
        handle.close()  # the capture runs on without its caller
        # A capture runs: the last one's snapshot went with its store.
        assert answer.phase is not snapshot_subscriptions.CapturePhase.DONE, answer
    await asyncio.wait_for(remade.wait(), 30)
    listed = await list_branch_commits(first, _commits_request())
    again = await _changes(first)

    for snapshot in (listed.working_copy, again.base.snapshot):
        assert not snapshot.commit and snapshot.captured_at_unix == 0 and snapshot.capturing
    assert list(again.files) == []
    release.set()
    recaptured = await _captured(first)
    assert recaptured.base.snapshot.commit and recaptured.base.snapshot.captured_at_unix > 0
    assert [file.path for file in recaptured.files] == ["new.txt"]


class _HeldCheck:
    """Holds the first check of ``old``, the store a published snapshot lives in.

    ``before``: before it reads anything. ``between``: before it reads, then again after, before
    it decides. ``inside``: in its file check, once the record was found not retired. Every
    store whose files are checked is recorded.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, old: Any, hold: str) -> None:
        self.reached, self.resume = threading.Event(), threading.Event()
        self.decided, self.resume_decision = asyncio.Event(), asyncio.Event()
        self.checked: list[snapshot_store.SnapshotStore] = []
        self._held = False
        if hold in {"before", "between"}:
            real_to_thread = asyncio.to_thread

            async def to_thread(function: Any, /, *args: Any, **kwargs: Any) -> Any:
                if not self._claim(getattr(function, "__name__", "") in {"intact", "serves"}):
                    return await real_to_thread(function, *args, **kwargs)
                await real_to_thread(self._hold)
                answer = await real_to_thread(function, *args, **kwargs)
                if hold == "between":
                    self.decided.set()
                    await self.resume_decision.wait()
                return answer

            monkeypatch.setattr(snapshot_capture.asyncio, "to_thread", to_thread)
        real_intact = snapshot_store.SnapshotStore.intact

        def intact(store: snapshot_store.SnapshotStore) -> bool:
            self.checked.append(store)
            return real_intact(store)

        monkeypatch.setattr(snapshot_store.SnapshotStore, "intact", intact)
        real_chain = snapshot_store._real_chain

        def chain(parent: Path, path: Path) -> bool:
            # Past the retired-record check, before the files: they're read after the hold.
            if hold == "inside" and self._claim(path == old.path):
                self._hold()
            return real_chain(parent, path)

        monkeypatch.setattr(snapshot_store, "_real_chain", chain)

    def _claim(self, matches: bool) -> bool:
        if not matches or self._held:
            return False
        self._held = True
        return True

    def _hold(self) -> None:
        self.reached.set()
        assert self.resume.wait(30), "the test never let the held check go on"


async def _published_store(root: Path) -> tuple[Any, GitRepository, Any]:
    """The manager, the checkout, and the store record its published snapshot lives in."""
    (root / "new.txt").write_text("new\n")
    assert (await _captured(root)).base.snapshot.commit
    manager = snapshots.working_copy_snapshots()
    assert manager is not None
    repository = await GitRepository.discover(root, Deadline(10))
    assert repository is not None
    return manager, repository, manager._checkouts[repository.top_level].store_record


@pytest.mark.parametrize(
    ("hold", "change"),
    [
        ("before", "re-kept"),
        ("between", "replaced"),
        ("inside", "re-kept"),
        ("inside", "replaced"),
    ],
)
async def test_a_slow_store_check_serves_a_snapshot_only_from_the_store_kept_for_it(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: str, change: str
) -> None:
    """A check of a snapshot's store is held while that store is removed and made again.

    ``re-kept``: the capture making it again has kept the new store but not yet taken it
    for the checkout. ``replaced``: that capture has published a new snapshot.
    """
    root = _repository(tmp_path / "repo")
    manager, repository, old = await _published_store(root)
    held = _HeldCheck(monkeypatch, old, hold)
    remade, release = asyncio.Event(), asyncio.Event()
    real_store_for = snapshot_store.SnapshotStores.store_for

    async def kept_not_taken(*args: Any, **kwargs: Any) -> Any:
        store = await real_store_for(*args, **kwargs)
        remade.set()
        await release.wait()
        return store

    async def make_again() -> None:
        if change == "replaced":
            assert (await _captured(root)).base.snapshot.commit
            return
        monkeypatch.setattr(snapshot_store.SnapshotStores, "store_for", kept_not_taken)
        # A capture request checks no store, so the held check is the only one running.
        (await manager.request_capture(repository, root)).close()
        await asyncio.wait_for(remade.wait(), 30)

    async def remake() -> None:
        await manager._stores.forget(repository.top_level)
        if hold == "between":
            held.resume.set()  # it reads the removed store's files, then waits to decide
            await asyncio.wait_for(held.decided.wait(), 30)
        await make_again()

    check = asyncio.ensure_future(manager.store_for(repository))
    try:
        assert await asyncio.to_thread(held.reached.wait, 30)
        # The store is removed and made again while the check is held, wherever it is held.
        await asyncio.wait_for(remake(), 60)
        held.checked.clear()  # only the held check's own reads count from here
    finally:
        held.resume.set()
        held.resume_decision.set()
    served = await asyncio.wait_for(check, 30)

    published = manager.published(repository)
    if change == "re-kept":
        assert served is None and published is None  # its commit isn't in the new store
        assert await manager.store_for(repository) is None
        release.set()
        assert (await _captured(root)).base.snapshot.commit
    else:
        # The replacement stays published, served after its own record's files were checked.
        replacement = manager._checkouts[repository.top_level].store_record
        assert served is not None and published is not None and published.commit
        assert replacement is not old
        assert any(checked is replacement for checked in held.checked)
    assert await manager.store_for(repository) is not None


async def test_a_slow_store_check_doesnt_hold_up_the_event_loop(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a store's files are checked in a thread, the loop's own store calls don't wait."""
    root = _repository(tmp_path / "repo")
    manager, repository, old = await _published_store(root)
    held = _HeldCheck(monkeypatch, old, "inside")
    stores = manager._stores

    check = asyncio.ensure_future(manager.store_for(repository))
    try:
        assert await asyncio.to_thread(held.reached.wait, 30)
        # The file check is under way in its thread, and nothing it holds can stall the loop.
        assert not stores._lock.locked()
        # What capture requests and captures call on the loop itself, while the check is held.
        assert stores.current(repository.top_level) is old
        assert stores._room_for(repository.top_level)
        with stores.in_use(repository.top_level):
            pass
    finally:
        held.resume.set()
    assert await asyncio.wait_for(check, 30) is not None


@pytest.mark.parametrize("held_step", ["capture", "publish"])
async def test_a_capture_whose_store_failed_its_check_meanwhile_publishes_nothing_from_it(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_step: str
) -> None:
    """A read finds the store changed while a capture writes into it; the next read recaptures.

    The read lands while the capture runs, or while it publishes the snapshot it captured.
    """
    root = _repository(tmp_path / "repo")
    manager, repository, old = await _published_store(root)
    (root / "later.txt").write_text("later\n")
    _git(root, "add", "later.txt")  # the index changed, so a read captures again
    capturing, release = asyncio.Event(), asyncio.Event()
    real_step = getattr(snapshot_capture, held_step)

    async def held(*args: Any, **kwargs: Any) -> Any:
        capturing.set()
        await release.wait()
        return await real_step(*args, **kwargs)

    monkeypatch.setattr(snapshot_capture, held_step, held)
    manager.latest(repository, root)
    await asyncio.wait_for(capturing.wait(), 30)
    # The store's files change while that capture runs, so a read's check fails and drops it.
    real_intact = snapshot_store.SnapshotStore.intact
    monkeypatch.setattr(
        snapshot_store.SnapshotStore,
        "intact",
        lambda store: False if store is old else real_intact(store),
    )
    assert await manager.store_for(repository) is None
    release.set()
    await poll_until_async(lambda: not manager.capturing(repository), timeout_s=30)

    # Nothing it wrote into the changed store is offered, and the next read captures again.
    assert manager.published(repository) is None
    await _changes(root)
    assert manager.capturing(repository)
    recaptured = await _captured(root)
    assert recaptured.base.snapshot.commit
    assert manager._checkouts[repository.top_level].store_record is not old
    assert [file.path for file in recaptured.files] == ["later.txt", "new.txt"]


async def test_a_clean_capture_reads_as_finished(snapshots_on: None, tmp_path: Path) -> None:
    root = _repository(tmp_path / "repo")

    response = await _captured(root)

    assert not response.base.snapshot.commit and response.base.snapshot.captured_at_unix > 0
    assert list(response.files) == []


async def test_with_the_flag_off_the_working_copy_is_listed_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshots, "enabled", lambda: False)
    monkeypatch.setattr(snapshots, "_host", snapshots._Host())
    root = _repository(tmp_path / "repo")
    (root / "new.txt").write_text("new\n")

    response = await _changes(root)
    listed = await list_branch_commits(root, _commits_request())

    assert [file.path for file in response.files] == ["new.txt"]
    assert response.files[0].HasField("working") and not response.base.HasField("snapshot")
    assert not listed.HasField("working_copy")


def test_a_capability_check_makes_no_stores(snapshots_on: None, tmp_path: Path) -> None:
    from omnigent.host import workspace_service

    assert workspace_service._snapshot_features() == (snapshots.FEATURE,)
    assert snapshots._host.instance is None
    assert not (tmp_path / "data" / "working-copy").exists()


async def test_closing_stops_running_captures_and_no_later_request_makes_the_stores_again(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    repository = await GitRepository.discover(root, Deadline(10))
    assert repository is not None
    started = asyncio.Event()

    async def never_finishes(*_args: object, **_kwargs: object) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(snapshot_capture, "capture", never_finishes)
    manager = snapshots.working_copy_snapshots()
    assert manager is not None
    manager.latest(repository, root)
    await asyncio.wait_for(started.wait(), 10)
    instance = snapshots._host.instance
    assert instance is not None

    await snapshots.close()

    assert not manager.capturing(repository)
    assert not instance.directory.exists()
    assert snapshots.working_copy_snapshots() is None and not snapshots.available()


async def test_a_failure_to_remove_the_stores_is_logged_and_shutdown_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.host import connect

    async def refuse() -> None:
        raise OSError("busy")

    monkeypatch.setattr(snapshots, "close", refuse)

    await connect._close_working_copy_snapshots()

    assert "Couldn't remove the working-copy snapshot stores" in caplog.text


async def test_a_client_that_doesnt_ask_for_the_snapshot_gets_the_working_tree_as_before(
    snapshots_on: None, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    (root / "new.txt").write_text("new\n")
    await _captured(root)  # a snapshot exists, made for a client that asked

    response = await _changes(root, from_snapshot=False)
    listed = await list_branch_commits(root, ListBranchCommitsRequest(base_revision="HEAD"))

    assert sorted(file.path for file in response.files) == ["a.txt", "new.txt"]
    assert all(file.HasField("working") for file in response.files)
    assert not response.base.HasField("snapshot")
    assert not listed.HasField("working_copy")


async def test_a_checkout_whose_store_is_refused_lists_its_working_tree_instead_of_clean(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E.g. the workspace is the home directory, which holds the host's default data dir."""
    root = _repository(tmp_path / "repo")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(root / ".omnigent"))
    (root / "a.txt").write_text("edited\n")
    manager = snapshots.working_copy_snapshots()
    assert manager is not None
    repository = await GitRepository.discover(root, Deadline(10))
    assert repository is not None

    await _changes(root)  # starts the capture, which the store refusal fails
    await poll_until_async(lambda: manager.failing(repository), timeout_s=30)
    response = await _changes(root)
    listed = await list_branch_commits(root, _commits_request())

    # The live listing, so the edit shows, and the host's own data files, untracked here, too.
    edited = [file for file in response.files if file.path == "a.txt"]
    assert edited and edited[0].HasField("working")
    assert not response.base.HasField("snapshot")
    assert not listed.HasField("working_copy")


# Run in a fresh interpreter with fcntl blocked, as on native Windows, so imports are real.
_WITHOUT_FCNTL = """
import asyncio, os, sys
sys.modules["fcntl"] = None
from pathlib import Path
from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    Comparison, ListBranchCommitsRequest, ListWorkingCopyChangesRequest, ReadBaseFileRequest,
)
from omnigent.host import connect, maintenance, workspace_service
from omnigent.host.workspace_git import snapshot_store, snapshots
from omnigent.host.workspace_git.comparison import list_branch_commits
from omnigent.host.workspace_git.working_copy import list_working_copy_changes

root = Path(sys.argv[1])

async def main():
    assert not snapshot_store.supported()
    assert workspace_service._snapshot_features() == ()
    assert snapshots.working_copy_snapshots() is None
    listed = await list_working_copy_changes(
        root, ListWorkingCopyChangesRequest(comparison=Comparison(), from_snapshot=True)
    )
    assert [f.path for f in listed.files] == ["a.txt"] and listed.files[0].HasField("working")
    commits = await list_branch_commits(
        root, ListBranchCommitsRequest(base_revision="HEAD", include_working_copy=True)
    )
    assert not commits.HasField("working_copy")
    assert snapshots.sweep() == 0
    await connect._close_working_copy_snapshots()

asyncio.run(main())
assert not (Path(os.environ["OMNIGENT_DATA_DIR"]) / "working-copy").exists()
print("ok")
"""


@pytest.mark.parametrize("features", ["", "working_copy_snapshot"], ids=["flag off", "flag on"])
def test_without_fcntl_the_workspace_service_imports_serves_and_shuts_down(
    tmp_path: Path, features: str
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    environment = {
        **os.environ,
        "OMNIGENT_DATA_DIR": str(tmp_path / "data"),
        "OMNIGENT_FEATURES": features,
    }

    finished = subprocess.run(
        [sys.executable, "-c", _WITHOUT_FCNTL, str(root)],
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
        check=False,
    )

    assert finished.returncode == 0, finished.stderr[-2000:]
    assert finished.stdout.strip().endswith("ok")


async def test_a_snapshot_module_that_cant_import_is_logged_and_shutdown_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.host import connect, workspace_git

    monkeypatch.delattr(workspace_git, "snapshots")
    monkeypatch.setitem(sys.modules, "omnigent.host.workspace_git.snapshots", None)

    await connect._close_working_copy_snapshots()

    assert "Couldn't remove the working-copy snapshot stores" in caplog.text


async def test_a_checkout_under_a_path_with_a_colon_is_listed_from_its_snapshot(
    snapshots_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "work:tree")
    (root / "a.txt").write_text("edited\n")
    (root / "new.txt").write_text("new\n")
    _no_live_listing(monkeypatch)

    response = await _captured(root)

    assert response.base.snapshot.commit
    assert sorted(file.path for file in response.files) == ["a.txt", "new.txt"]


async def test_a_snapshot_holding_a_nested_repository_answers_as_the_live_listing_does(
    snapshots_on: None, tmp_path: Path
) -> None:
    """An untracked repository inside the workspace: several repositories, live or not."""
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    _repository(root / "nested")

    await _captured(root)
    response = await _changes(
        root, nested_repositories=NESTED_REPOSITORY_HANDLING_AS_MULTIPLE_REPOSITORIES
    )
    live = await _changes(
        root,
        from_snapshot=False,
        nested_repositories=NESTED_REPOSITORY_HANDLING_AS_MULTIPLE_REPOSITORIES,
    )
    # An older client sends no handling; one may also ask for the gitlink entry.
    older_client = await _changes(root)
    as_gitlink = await _changes(root, nested_repositories=NESTED_REPOSITORY_HANDLING_AS_GITLINK)

    assert response.base.unavailable.problem == COMPARISON_PROBLEM_MULTIPLE_REPOSITORIES
    assert live.base.unavailable.problem == COMPARISON_PROBLEM_MULTIPLE_REPOSITORIES
    # A client that can't fall back to the runner keeps the listing it always got.
    assert not older_client.base.HasField("unavailable")
    assert older_client.base.snapshot.commit
    assert [file.path for file in older_client.files] == ["a.txt", "nested"]
    assert list(as_gitlink.files) == list(older_client.files)


@pytest.mark.parametrize(
    ("nested", "refused"),
    [
        ("nested", False),  # elsewhere in the checkout
        ("src-old/nested", False),  # under a folder whose name starts the same
        ("src/inner", True),  # inside the folder compared
    ],
)
async def test_a_folder_answers_several_repositories_only_for_one_nested_inside_it(
    snapshots_on: None, tmp_path: Path, nested: str, refused: bool
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "src").mkdir()
    (root / "src" / "b.txt").write_text("new\n")
    _repository(root / nested)
    await _captured(root)

    response = await _changes(
        root / "src", nested_repositories=NESTED_REPOSITORY_HANDLING_AS_MULTIPLE_REPOSITORIES
    )

    if refused:
        assert response.base.unavailable.problem == COMPARISON_PROBLEM_MULTIPLE_REPOSITORIES
    else:
        assert not response.base.HasField("unavailable") and response.base.snapshot.commit
        assert [file.path for file in response.files] == ["b.txt"]
