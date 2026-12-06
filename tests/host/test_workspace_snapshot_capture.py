"""Capturing a checkout's working copy into a snapshot commit in the host's private store."""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.host.workspace_git import snapshot_capture, snapshot_store
from omnigent.host.workspace_git.runner import Deadline, GitError, GitProblem, GitRepository
from omnigent.host.workspace_git.snapshot_capture import (
    SNAPSHOT_REF,
    HeadMoved,
    WorkingCopySnapshots,
    capture,
    capture_paths,
    publish,
)
from omnigent.host.workspace_git.snapshot_store import SnapshotInstance, SnapshotStores
from tests._helpers.polling import poll_until_async
from tests.host.test_workspace_git_runner import _git, _repository

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="stores use POSIX locks")


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SnapshotStores:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(snapshot_store, "_temporary_roots", lambda: ())
    return SnapshotStores(SnapshotInstance.create())


def _git_state(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (root / ".git").rglob("*")
        if path.is_file()
    }


async def _capture(stores: SnapshotStores, root: Path) -> tuple[GitRepository, str | None]:
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    store = await stores.store_for(checkout, root, Deadline(10))
    repository = await GitRepository.for_store(checkout, store.path, store.index, Deadline(10))
    snapshot = await capture(checkout, repository, Deadline(30))
    assert snapshot is not None
    await publish(repository, snapshot, None, Deadline(10))
    return repository, snapshot.commit


async def _tree(store: GitRepository, commit: str) -> dict[str, str]:
    """Each path's mode and object in the commit's tree."""
    listed = await store.run(["ls-tree", "-r", "-z", commit], deadline=Deadline(10))
    entries = {}
    for record in listed.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, _kind, obj = meta.split()
            entries[path.decode()] = f"{mode.decode()} {obj.decode()}"
    return entries


async def test_a_snapshot_holds_edits_untracked_and_deleted_files_and_writes_nothing_in_git(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")  # tracks a.txt
    (root / "b.txt").write_text("b\n")
    _git(root, "add", "b.txt")
    _git(root, "commit", "-qm", "b")
    (root / "a.txt").write_text("edited\n")
    (root / "b.txt").unlink()
    (root / "notes").mkdir()
    (root / "notes" / "new.md").write_text("new\n")
    before = _git_state(root)

    store, commit = await _capture(stores, root)

    assert commit is not None
    entries = await _tree(store, commit)
    assert set(entries) == {"a.txt", "notes/new.md"}
    shown = await store.run(["show", f"{commit}:a.txt"], deadline=Deadline(10))
    assert shown == b"edited\n"
    parent = await store.run(["rev-parse", f"{commit}^"], deadline=Deadline(10))
    assert parent.decode().strip() == _git(root, "rev-parse", "HEAD").strip()
    assert _git_state(root) == before  # the checkout's index, objects and config untouched
    ref = await store.run(["rev-parse", SNAPSHOT_REF], deadline=Deadline(10))
    assert ref.decode().strip() == commit


async def test_a_clean_working_copy_has_no_snapshot_commit(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    _store, commit = await _capture(stores, _repository(tmp_path / "repo"))

    assert commit is None


async def test_a_reverted_change_leaves_the_next_snapshot(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    (root / "gone.txt").write_text("x\n")
    await _capture(stores, root)
    (root / "a.txt").write_text("a\n")  # back to HEAD
    (root / "gone.txt").unlink()

    _store, commit = await _capture(stores, root)

    assert commit is None


async def test_an_untracked_nested_repository_is_a_gitlink(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    nested = _repository(root / "vendor")
    nested_head = _git(nested, "rev-parse", "HEAD").strip()

    store, commit = await _capture(stores, root)

    assert commit is not None
    assert (await _tree(store, commit))["vendor"] == f"160000 {nested_head}"


async def test_a_filter_planted_in_a_submodule_or_the_checkout_never_runs(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    module = _repository(tmp_path / "module")
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(module),
            "module",
        ],
        check=True,
    )
    _git(root, "commit", "-qm", "module")
    ran = tmp_path / "ran"
    for repository in (root / "module", root):
        _git(repository, "config", "filter.evil.clean", f"touch {ran}; cat")
        (repository / ".gitattributes").write_text("* filter=evil\n")
    (root / "module" / "a.txt").write_text("dirty in the submodule\n")
    (root / "new.txt").write_text("n\n")

    _store, commit = await _capture(stores, root)

    assert commit is not None
    assert not ran.exists()


async def test_files_past_the_size_limits_are_left_out_and_counted(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "big.bin").write_bytes(b"x" * 4096)
    for index in range(3):
        (root / f"small{index}.txt").write_text("s\n")
    monkeypatch.setattr(snapshot_capture, "MAX_FILE_BYTES", 1024)
    monkeypatch.setattr(snapshot_capture, "MAX_CAPTURE_PATHS", 2)
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    store = await stores.store_for(checkout, root, Deadline(10))
    repository = await GitRepository.for_store(checkout, store.path, store.index, Deadline(10))

    snapshot = await capture(checkout, repository, Deadline(30))

    assert snapshot is not None and snapshot.commit is not None
    entries = await _tree(repository, snapshot.commit)
    assert "big.bin" not in entries
    assert len([path for path in entries if path.startswith("small")]) == 2
    assert snapshot.skipped_files == 2  # big.bin, and the third small file past the path limit


def test_capture_paths_keeps_deletions_and_nested_repositories_and_skips_linked_paths(
    tmp_path: Path,
) -> None:
    (tmp_path / "kept.txt").write_text("k")
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.txt").write_text("f")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    (tmp_path / "vendor").mkdir()
    status = b"\0".join(
        [
            b" M kept.txt",
            b" D deleted.txt",
            b"?? vendor/",
            b"?? link/f.txt",
            b"?? vanished.tmp",  # listed by status, gone before the capture reads it
            b"?? gone-module/",
            b"",
        ]
    )

    paths = capture_paths(status, tmp_path)

    assert paths.pathspec == b"kept.txt\0deleted.txt\0vendor\0"
    assert paths.skipped == 1


def test_capture_paths_drops_the_record_an_overflowed_status_cut_short(tmp_path: Path) -> None:
    (tmp_path / "kept.txt").write_text("k")
    (tmp_path / "kep").write_text("a different file the cut-off name happens to match")

    paths = capture_paths(b"?? kept.txt\0?? kep", tmp_path, truncated=True)

    assert paths.pathspec == b"kept.txt\0"


async def test_an_untracked_file_that_vanishes_before_add_leaves_the_rest_of_the_capture(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "new.txt").write_text("new\n")
    (root / "editor.swp").write_text("swap\n")
    real = snapshot_capture.capture_paths

    def then_vanish(*args: object, **kwargs: object) -> snapshot_capture.CapturePaths:
        paths = real(*args, **kwargs)  # type: ignore[arg-type]
        (root / "editor.swp").unlink(missing_ok=True)  # after it was checked, before add
        return paths

    monkeypatch.setattr(snapshot_capture, "capture_paths", then_vanish)

    store, commit = await _capture(stores, root)

    assert commit is not None
    assert set(await _tree(store, commit)) == {"a.txt", "new.txt"}


async def test_names_with_newlines_globs_and_non_ascii_are_captured_literally(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    names = ["line\nbreak.txt", "*.txt", ":(top)odd", "naïve-ﬁle.txt"]
    for name in names:
        (root / name).write_text("x\n")

    store, commit = await _capture(stores, root)

    assert commit is not None
    assert set(await _tree(store, commit)) == {"a.txt", *names}


async def test_ignorecase_from_the_checkout_reaches_the_store(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    _git(root, "config", "core.ignorecase", "true")
    (root / "A.TXT").write_text("upper\n")

    store, _commit = await _capture(stores, root)

    config = await store.run(["config", "--get", "core.ignorecase"], deadline=Deadline(10))
    assert config.decode().strip() == "true"


async def test_a_head_that_moves_during_capture_drops_the_result(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    store = await stores.store_for(checkout, root, Deadline(10))
    repository = await GitRepository.for_store(checkout, store.path, store.index, Deadline(10))
    real = snapshot_capture.capture_paths

    def commit_meanwhile(*args: object, **kwargs: object) -> snapshot_capture.CapturePaths:
        _git(root, "commit", "-qam", "meanwhile")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(snapshot_capture, "capture_paths", commit_meanwhile)

    with pytest.raises(HeadMoved):
        await capture(checkout, repository, Deadline(30))


async def test_requests_never_wait_and_a_later_one_sees_the_snapshot(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    snapshots = WorkingCopySnapshots(stores)

    first = snapshots.latest(checkout, root)
    assert first is None and snapshots.capturing(checkout)
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)
    later = snapshots.latest(checkout, root)

    assert later is not None and later.commit is not None


async def test_a_snapshot_whose_objects_went_missing_is_captured_again(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    snapshots = WorkingCopySnapshots(stores)
    snapshots.latest(checkout, root)
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)

    snapshots.mark_stale(checkout)
    snapshots.latest(checkout, root)

    assert snapshots.capturing(checkout)
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)
    await asyncio.sleep(0)


async def _settled(snapshots: WorkingCopySnapshots, checkout: GitRepository, root: Path) -> None:
    """Ask for the snapshot and wait for the capture that starts."""
    snapshots.latest(checkout, root)
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)


async def _published_ref(snapshots: WorkingCopySnapshots, checkout: GitRepository) -> str:
    store = snapshots.store_for(checkout)
    assert store is not None
    ref = await store.run(["rev-parse", SNAPSHOT_REF], deadline=Deadline(10))
    return ref.decode().strip()


async def test_a_store_made_again_after_it_changed_publishes_the_next_snapshot(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    await _settled(snapshots, checkout, root)
    first = snapshots.published(checkout)
    assert first is not None and first.commit is not None
    store_path = stores.path_for(checkout.top_level)
    with (store_path / "config").open("a") as config:
        config.write("[core]\n\tfsmonitor = true\n")

    assert snapshots.store_for(checkout) is None  # nothing is read from the changed store
    (root / "a.txt").write_text("edited again\n")
    await _settled(snapshots, checkout, root)

    second = snapshots.published(checkout)
    assert second is not None and second.commit not in (None, first.commit)
    assert snapshots._checkouts[checkout.top_level].failures == 0
    assert await _published_ref(snapshots, checkout) == second.commit


async def test_a_store_made_again_past_its_object_cap_publishes_the_next_snapshot(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    await _settled(snapshots, checkout, root)
    first = snapshots.published(checkout)
    assert first is not None
    monkeypatch.setattr(snapshot_store, "MAX_STORE_OBJECT_BYTES", 0)
    (root / "a.txt").write_text("edited again\n")
    snapshots.mark_stale(checkout)  # due now; the store is made again by the cap

    await _settled(snapshots, checkout, root)

    second = snapshots.published(checkout)
    assert second is not None and second.commit not in (None, first.commit)
    assert snapshots._checkouts[checkout.top_level].failures == 0
    assert await _published_ref(snapshots, checkout) == second.commit


async def test_a_store_forgotten_after_a_missing_object_drops_its_snapshot_then_captures_again(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    await _settled(snapshots, checkout, root)
    real_capture = snapshot_capture.capture

    async def missing_object(*_args: object, **_kwargs: object) -> None:
        raise GitError(GitProblem.MISSING_OBJECT)

    monkeypatch.setattr(snapshot_capture, "capture", missing_object)
    snapshots.mark_stale(checkout)
    await _settled(snapshots, checkout, root)

    assert snapshots.published(checkout) is None and snapshots.store_for(checkout) is None
    monkeypatch.setattr(snapshot_capture, "capture", real_capture)
    clock[0] += snapshot_capture.REFRESH_AFTER_S
    await _settled(snapshots, checkout, root)
    latest = snapshots.published(checkout)
    assert latest is not None and latest.commit is not None
    assert await _published_ref(snapshots, checkout) == latest.commit


async def test_requests_during_a_capture_start_another_only_when_the_index_changed(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    real_capture = snapshot_capture.capture
    captures = []
    running = asyncio.Event()  # while cleared, a started capture waits, as a long one would

    async def counted(*args: object, **kwargs: object) -> object:
        captures.append(1)
        await running.wait()
        return await real_capture(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(snapshot_capture, "capture", counted)
    snapshots = WorkingCopySnapshots(stores)

    snapshots.latest(checkout, root)
    await poll_until_async(lambda: len(captures) == 1, timeout_s=30)
    snapshots.latest(checkout, root)  # the Diffs page polling while the first capture runs
    running.set()
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)
    assert len(captures) == 1

    running.clear()
    snapshots.mark_stale(checkout)
    snapshots.latest(checkout, root)
    await poll_until_async(lambda: len(captures) == 2, timeout_s=30)
    _git(root, "add", "a.txt")  # the index changes while this capture runs
    snapshots.latest(checkout, root)
    running.set()
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)
    assert len(captures) == 3
