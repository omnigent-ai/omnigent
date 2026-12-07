"""Capturing a checkout's working copy into a snapshot commit in the host's private store."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

import pytest

from omnigent.host.workspace_git import snapshot_capture, snapshot_store
from omnigent.host.workspace_git.runner import (
    Deadline,
    GitError,
    GitOutput,
    GitProblem,
    GitRepository,
)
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
from tests.host.test_workspace_git_runner import _discover, _git, _repository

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


@pytest.mark.parametrize(("budget", "kept"), [(10, 2), (9, 1)], ids=["at the budget", "past it"])
async def test_files_past_the_capture_byte_budget_are_left_out_and_counted(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int, kept: int
) -> None:
    root = _repository(tmp_path / "repo")
    for index in range(2):
        (root / f"five{index}.txt").write_bytes(b"x" * 5)
    monkeypatch.setattr(snapshot_capture, "MAX_CAPTURE_BYTES", budget)

    store, commit = await _capture(stores, root)

    assert commit is not None
    assert len([path for path in await _tree(store, commit) if path.startswith("five")]) == kept


def test_capture_paths_sorts_listed_paths_by_what_is_on_disk(tmp_path: Path) -> None:
    (tmp_path / "kept.txt").write_text("k")
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f.txt").write_text("f")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    (tmp_path / "vendor" / ".git").mkdir(parents=True)
    (tmp_path / "plain").mkdir()
    os.mkfifo(tmp_path / "pipe")
    status = b"\0".join(
        [
            b" M kept.txt",
            b" D deleted.txt",
            b"?? vendor/",
            b"?? link/f.txt",  # beyond a symlink, where Git sees no file
            b"AD staged-then-deleted.txt",
            b"?? vanished.tmp",
            b" D plain",  # a file that became a directory
            b"?? pipe",
            b"",
        ]
    )

    paths = capture_paths(status, tmp_path)

    assert paths.added == [b"kept.txt", b"vendor"]
    assert paths.removed == [
        b"deleted.txt",
        b"link/f.txt",
        b"staged-then-deleted.txt",
        b"vanished.tmp",
        b"plain",
        b"pipe",
    ]
    assert paths.skipped == 0


def test_capture_paths_leaves_out_an_unreadable_file(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_text("s")
    (tmp_path / "secret.txt").chmod(0)
    try:
        if os.access(tmp_path / "secret.txt", os.R_OK):
            pytest.skip("running as a user who can read any file")
        paths = capture_paths(b"?? secret.txt\0", tmp_path)
    finally:
        (tmp_path / "secret.txt").chmod(0o600)

    assert (paths.added, paths.removed, paths.skipped) == ([], [], 1)


def test_capture_paths_drops_the_record_an_overflowed_status_cut_short(tmp_path: Path) -> None:
    (tmp_path / "kept.txt").write_text("k")
    (tmp_path / "kep").write_text("a different file the cut-off name happens to match")

    paths = capture_paths(b"?? kept.txt\0?? kep", tmp_path, truncated=True)

    assert (paths.added, paths.removed) == ([b"kept.txt"], [])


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


async def _settled(snapshots: WorkingCopySnapshots, checkout: GitRepository, root: Path) -> None:
    """Ask for the snapshot and wait for the capture that starts."""
    snapshots.latest(checkout, root)
    await poll_until_async(lambda: not snapshots.capturing(checkout), timeout_s=30)


async def _published_ref(snapshots: WorkingCopySnapshots, checkout: GitRepository) -> str:
    store = await snapshots.store_for(checkout)
    assert store is not None
    ref = await store.run(["rev-parse", SNAPSHOT_REF], deadline=Deadline(10))
    return ref.decode().strip()


def _rewrite_config(stores: SnapshotStores, checkout: GitRepository, _monkeypatch: object) -> None:
    with (stores.path_for(checkout.top_level) / "config").open("a") as config:
        config.write("[core]\n\tfsmonitor = true\n")


def _exceed_object_cap(
    _stores: object, _checkout: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_store, "MAX_STORE_OBJECT_BYTES", 0)


@pytest.mark.parametrize(
    "remake", [_rewrite_config, _exceed_object_cap], ids=["config changed", "past its object cap"]
)
async def test_a_store_made_again_publishes_the_next_snapshot(
    stores: SnapshotStores,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remake: Callable[[SnapshotStores, GitRepository, pytest.MonkeyPatch], None],
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    snapshots = WorkingCopySnapshots(stores, clock=lambda: 1000.0)
    await _settled(snapshots, checkout, root)
    first = snapshots.published(checkout)
    assert first is not None and first.commit is not None

    remake(stores, checkout, monkeypatch)
    if remake is _rewrite_config:
        assert await snapshots.store_for(checkout) is None  # nothing read from a changed store
    (root / "a.txt").write_text("edited again\n")
    snapshots.mark_stale(checkout)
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

    assert snapshots.published(checkout) is None and await snapshots.store_for(checkout) is None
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


def _quiet_git(root: Path, *args: str, check: bool = True) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args],
        check=check,
        capture_output=True,
    )


def _commit_all(root: Path, message: str) -> None:
    _quiet_git(root, "add", "-A")
    _quiet_git(root, "commit", "-qm", message)


def _conflict(root: Path, ours: Callable[[], object], theirs: Callable[[], object]) -> None:
    """Merge a branch whose change to the tree conflicts with this one's, leaving it unmerged."""
    _quiet_git(root, "checkout", "-q", "-b", "theirs")
    theirs()
    _commit_all(root, "theirs")
    _quiet_git(root, "checkout", "-q", "main")
    ours()
    _commit_all(root, "ours")
    _quiet_git(root, "merge", "-q", "theirs", check=False)


def _write(root: Path, name: str, text: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


# Each case leaves a repository whose `git status` lists these codes for these paths, starting
# from HEAD with a.txt, p.txt and d/f.txt. The codes describe the checkout's own index; the
# capture must record what's on disk whichever they are.
_STATUS_CASES: dict[str, tuple[Callable[[Path], object], set[tuple[str, str]]]] = {
    "modified": (lambda r: _write(r, "p.txt", "edited\n"), {(" M", "p.txt")}),
    "deleted": (lambda r: (r / "p.txt").unlink(), {(" D", "p.txt")}),
    "type changed": (
        lambda r: ((r / "p.txt").unlink(), (r / "p.txt").symlink_to("a.txt")),
        {(" T", "p.txt")},
    ),
    "staged": (
        lambda r: (_write(r, "p.txt", "staged\n"), _quiet_git(r, "add", "p.txt")),
        {("M ", "p.txt")},
    ),
    "staged then edited": (
        lambda r: (
            _write(r, "p.txt", "staged\n"),
            _quiet_git(r, "add", "p.txt"),
            _write(r, "p.txt", "edited\n"),
        ),
        {("MM", "p.txt")},
    ),
    "staged then deleted": (
        lambda r: (
            _write(r, "p.txt", "staged\n"),
            _quiet_git(r, "add", "p.txt"),
            (r / "p.txt").unlink(),
        ),
        {("MD", "p.txt")},
    ),
    "type change staged": (
        lambda r: (
            (r / "p.txt").unlink(),
            (r / "p.txt").symlink_to("a.txt"),
            _quiet_git(r, "add", "p.txt"),
        ),
        {("T ", "p.txt")},
    ),
    "added": (
        lambda r: (_write(r, "n.txt", "new\n"), _quiet_git(r, "add", "n.txt")),
        {("A ", "n.txt")},
    ),
    "added then edited": (
        lambda r: (
            _write(r, "n.txt", "new\n"),
            _quiet_git(r, "add", "n.txt"),
            _write(r, "n.txt", "edited\n"),
        ),
        {("AM", "n.txt")},
    ),
    "added then deleted": (
        lambda r: (
            _write(r, "n.txt", "new\n"),
            _quiet_git(r, "add", "n.txt"),
            (r / "n.txt").unlink(),
        ),
        {("AD", "n.txt")},
    ),
    "added though ignored": (
        lambda r: (
            _write(r, ".gitignore", "n.txt\n"),
            _write(r, "n.txt", "new\n"),
            _quiet_git(r, "add", "-f", "n.txt"),
        ),
        {("A ", "n.txt"), ("??", ".gitignore")},
    ),
    "removed": (lambda r: _quiet_git(r, "rm", "-q", "p.txt"), {("D ", "p.txt")}),
    "removed but kept": (
        lambda r: _quiet_git(r, "rm", "-q", "--cached", "p.txt"),
        {("D ", "p.txt"), ("??", "p.txt")},
    ),
    "untracked": (lambda r: _write(r, "n.txt", "new\n"), {("??", "n.txt")}),
    "untracked repository": (
        lambda r: _repository(r / "nested"),
        {("??", "nested/")},
    ),
    "file became a directory": (
        lambda r: ((r / "p.txt").unlink(), _write(r, "p.txt/inner.txt", "inner\n")),
        {(" D", "p.txt"), ("??", "p.txt/inner.txt")},
    ),
    "directory became a file": (
        lambda r: (shutil.rmtree(r / "d"), _write(r, "d", "now a file\n")),
        {(" D", "d/f.txt"), ("??", "d")},
    ),
    "both modified": (
        lambda r: _conflict(
            r, lambda: _write(r, "p.txt", "ours\n"), lambda: _write(r, "p.txt", "theirs\n")
        ),
        {("UU", "p.txt")},
    ),
    "both added": (
        lambda r: _conflict(
            r, lambda: _write(r, "n.txt", "ours\n"), lambda: _write(r, "n.txt", "theirs\n")
        ),
        {("AA", "n.txt")},
    ),
    "deleted by them": (
        lambda r: _conflict(
            r, lambda: _write(r, "p.txt", "ours\n"), lambda: (r / "p.txt").unlink()
        ),
        {("UD", "p.txt")},
    ),
    "deleted by us": (
        lambda r: _conflict(
            r, lambda: (r / "p.txt").unlink(), lambda: _write(r, "p.txt", "theirs\n")
        ),
        {("DU", "p.txt")},
    ),
    "repository with no commit": (
        lambda r: _quiet_git(r, "init", "-q", "empty"),
        {("??", "empty/")},
    ),
    "crate with no commit": (
        lambda r: (
            _quiet_git(r, "init", "-q", "crate"),
            _write(r, "crate/Cargo.toml", "[package]\n"),
            _write(r, "crate/src/main.rs", "fn main() {}\n"),
        ),
        {("??", "crate/")},
    ),
    "unresolvable gitfile": (
        lambda r: (
            _write(r, "broken/.git", "gitdir: /nonexistent\n"),
            _write(r, "broken/f.txt", "beside\n"),
        ),
        {("??", "broken/f.txt")},
    ),
    "empty .git directory": (
        lambda r: ((r / "hollow" / ".git").mkdir(parents=True), _write(r, "hollow/h.txt", "h\n")),
        {("??", "hollow/h.txt")},
    ),
    "symlinked .gitmodules": (
        lambda r: (r / ".gitmodules").symlink_to("a.txt"),
        {("??", ".gitmodules")},
    ),
    "unreadable file": (
        lambda r: (_write(r, "secret.txt", "s\n"), (r / "secret.txt").chmod(0)),
        {("??", "secret.txt")},
    ),
    "renamed apart": (
        lambda r: _conflict(
            r,
            lambda: (r / "p.txt").rename(r / "q.txt"),
            lambda: (r / "p.txt").rename(r / "r.txt"),
        ),
        {("DD", "p.txt"), ("AU", "q.txt"), ("UA", "r.txt")},
    ),
}


# The paths Git leaves out of the snapshot in each case, counted in its skipped files.
_LEFT_OUT = {
    "repository with no commit": {"empty"},
    "crate with no commit": {"crate"},
    "symlinked .gitmodules": {".gitmodules"},
    "unreadable file": {"secret.txt"},
}


def _blob(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def _commit_of(repository: Path) -> str | None:
    """The commit a nested repository has checked out, or None if it isn't one with a commit."""
    found = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "--show-toplevel", "--verify", "-q", "HEAD"],
        capture_output=True,
        text=True,
    )
    lines = found.stdout.split()
    if found.returncode != 0 or len(lines) != 2 or Path(lines[0]) != repository:
        return None  # no commit, or Git found the repository around it instead
    return lines[1]


def _disk_tree(root: Path, left_out: AbstractSet[str] = frozenset()) -> dict[str, str]:
    """Each path's mode and object as Git would record the working tree on disk."""
    entries = {}
    for directory, names, files in os.walk(root):
        here = Path(directory)
        if ".git" in names:
            names.remove(".git")  # an empty or broken one, beside files of its own
        for name in list(names):
            path = here / name
            relative = path.relative_to(root).as_posix()
            if relative in left_out:
                names.remove(name)
            elif path.is_symlink():
                names.remove(name)
                entries[relative] = f"120000 {_blob(os.readlink(path).encode())}"
            elif (path / ".git").exists() and (commit := _commit_of(path)):
                names.remove(name)
                entries[relative] = f"160000 {commit}"
        for name in files:
            path = here / name
            relative = path.relative_to(root).as_posix()
            if relative in left_out or name == ".git":
                continue
            if path.is_symlink():
                entries[relative] = f"120000 {_blob(os.readlink(path).encode())}"
            else:
                mode = "100755" if os.access(path, os.X_OK) else "100644"
                entries[relative] = f"{mode} {_blob(path.read_bytes())}"
    return entries


@pytest.mark.parametrize("missing_at_add", [False, True], ids=["on disk", "gone by add"])
@pytest.mark.parametrize("case", list(_STATUS_CASES))
async def test_every_status_code_is_captured_as_the_disk_is_at_add_time(
    stores: SnapshotStores,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    missing_at_add: bool,
) -> None:
    root = _repository(tmp_path / "repo")
    _write(root, "p.txt", "p\n")
    _write(root, "d/f.txt", "f\n")
    _commit_all(root, "base")
    setup, expected_codes = _STATUS_CASES[case]
    setup(root)
    listed: set[tuple[str, str]] = set()
    real_run = GitRepository.run_unchecked

    async def then_remove(self: GitRepository, arguments: list[str], **kwargs: Any) -> Any:
        output = await real_run(self, arguments, **kwargs)
        if arguments[0] == "status":
            for record in output.stdout.split(b"\0"):
                if record:
                    listed.add((record[:2].decode(), record[3:].decode()))
            if missing_at_add:
                for _code, path in expected_codes:
                    _remove(root / path.rstrip("/"))
        return output

    monkeypatch.setattr(GitRepository, "run_unchecked", then_remove)
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    store = await stores.store_for(checkout, root, Deadline(10))
    repository = await GitRepository.for_store(checkout, store.path, store.index, Deadline(10))

    try:
        snapshot = await capture(checkout, repository, Deadline(30))
        left_out = {path for path in _LEFT_OUT.get(case, ()) if os.path.lexists(root / path)}
        expected = _disk_tree(root, left_out)
    finally:
        for unreadable in root.glob("secret.txt"):
            unreadable.chmod(0o600)

    assert expected_codes <= listed
    assert snapshot is not None
    captured = await _tree(repository, snapshot.commit or snapshot.head)
    assert captured == expected
    assert snapshot.skipped_files == len(left_out)


async def test_a_global_safecrlf_never_refuses_a_file_with_mixed_line_endings(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[core]\n\tautocrlf = input\n\tsafecrlf = true\n")
    monkeypatch.setenv("HOME", str(home))
    (root / "mixed.txt").write_bytes(b"windows\r\nunix\n")

    store, commit = await _capture(stores, root)

    assert commit is not None and "mixed.txt" in await _tree(store, commit)


class _RefusingStore:
    """A store whose update-index refuses some paths, naming them in Git's words or not."""

    def __init__(self, refuses: set[bytes], *, names_them: bool) -> None:
        self.refuses = refuses
        self.names_them = names_them
        self.recorded: list[bytes] = []
        self.calls = 0

    async def run_unchecked(self, arguments: list[str], **kwargs: Any) -> GitOutput:
        self.calls += 1
        batch = [path for path in kwargs["stdin"].split(b"\0") if path]
        bad = [path for path in batch if path in self.refuses]
        if not bad:
            self.recorded += batch
            return GitOutput(stdout=b"", returncode=0, stderr="")
        said = (
            f"fatal: Unable to process path {bad[0].decode()}" if self.names_them else "fatal: no"
        )
        return GitOutput(stdout=b"", returncode=128, stderr=said)


@pytest.mark.parametrize("names_them", [True, False], ids=["named", "unnamed"])
async def test_paths_git_refuses_are_left_out_and_the_rest_recorded(names_them: bool) -> None:
    paths = [f"f{i}".encode() for i in range(1000)]
    bad = {b"f3", b"f500", b"f999"}
    store = _RefusingStore(bad, names_them=names_them)
    refused: list[bytes] = []

    await snapshot_capture._update_index(store, ["--add"], paths, refused, Deadline(10))  # type: ignore[arg-type]

    assert set(refused) == bad
    assert store.recorded == [path for path in paths if path not in bad]
    # Named refusals cost one call each; unnamed ones are found by halving.
    assert store.calls <= (4 if names_them else 3 * 2 * 10 + 1)


async def test_more_refused_paths_than_the_cap_fail_the_capture() -> None:
    paths = [f"f{i}".encode() for i in range(200)]
    store = _RefusingStore(set(paths), names_them=True)  # e.g. a store that can't be written

    with pytest.raises(GitError):
        await snapshot_capture._update_index(store, ["--add"], paths, [], Deadline(10))  # type: ignore[arg-type]

    assert store.calls == snapshot_capture.MAX_REFUSED_PATHS + 1


async def test_a_capture_on_a_slow_filesystem_never_stalls_the_event_loop(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each listed path and each store file is read; on a slow disk other requests still run."""
    root = _repository(tmp_path / "repo")
    for index in range(4):
        _write(root, f"new{index}.txt", "new\n")
    real_lstat_beneath = snapshot_capture.lstat_beneath
    real_object_bytes = snapshot_store.object_bytes

    def slow_lstat_beneath(directory: Path, path: str) -> os.stat_result | None:
        time.sleep(0.1)
        return real_lstat_beneath(directory, path)

    def slow_object_bytes(path: Path) -> int:
        time.sleep(0.3)
        return real_object_bytes(path)

    monkeypatch.setattr(snapshot_capture, "lstat_beneath", slow_lstat_beneath)
    monkeypatch.setattr(snapshot_store, "object_bytes", slow_object_bytes)
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    snapshots = WorkingCopySnapshots(stores)
    longest_stall = 0.0

    async def tick() -> None:
        nonlocal longest_stall
        loop = asyncio.get_running_loop()
        while True:
            before = loop.time()
            await asyncio.sleep(0.01)
            longest_stall = max(longest_stall, loop.time() - before)

    ticker = asyncio.ensure_future(tick())
    try:
        await _settled(snapshots, checkout, root)
        snapshots.mark_stale(checkout)  # a second capture checks the kept store's objects
        await _settled(snapshots, checkout, root)
    finally:
        ticker.cancel()

    published = snapshots.published(checkout)
    assert published is not None and published.commit is not None
    assert longest_stall < 0.25


async def test_a_sha256_checkout_is_captured_in_a_store_of_the_same_format(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _quiet_git(root, "init", "-q", "-b", "main", "--object-format=sha256")
    _quiet_git(root, "config", "user.email", "dev@example.com")
    _quiet_git(root, "config", "user.name", "Dev")
    _write(root, "a.txt", "a\n")
    _commit_all(root, "first")
    _write(root, "a.txt", "edited\n")
    _write(root, "new.txt", "new\n")

    store, commit = await _capture(stores, root)

    assert commit is not None and len(commit) == 64
    assert set(await _tree(store, commit)) == {"a.txt", "new.txt"}


async def _backdated(store: GitRepository, checkout: GitRepository, commit: str) -> str:
    """The same tree and parent as ``commit``, committed at a fixed time long ago."""
    tree = (await store.run(["rev-parse", f"{commit}^{{tree}}"], deadline=Deadline(10))).decode()
    parent = (await store.run(["rev-parse", f"{commit}^"], deadline=Deadline(10))).decode()
    made = subprocess.run(
        ["git", "commit-tree", tree.strip(), "-p", parent.strip(), "-m", "Uncommitted changes"],
        env={
            **os.environ,
            "GIT_DIR": str(store.git_directory),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(checkout.common_directory / "objects"),
            "GIT_AUTHOR_NAME": "Earlier",
            "GIT_AUTHOR_EMAIL": "earlier@example.com",
            "GIT_COMMITTER_NAME": "Earlier",
            "GIT_COMMITTER_EMAIL": "earlier@example.com",
            "GIT_AUTHOR_DATE": "2001-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return made.stdout.strip()


async def test_a_capture_with_nothing_changed_keeps_the_same_commit(
    stores: SnapshotStores, tmp_path: Path
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await GitRepository.discover(root, Deadline(10))
    assert checkout is not None
    snapshots = WorkingCopySnapshots(stores)
    await _settled(snapshots, checkout, root)
    captured = snapshots.published(checkout)
    store = await snapshots.store_for(checkout)
    assert captured is not None and captured.commit is not None and store is not None
    # A commit no new capture could make again, so keeping it can only be reuse.
    earlier = await _backdated(store, checkout, captured.commit)
    state = snapshots._checkouts[checkout.top_level]
    state.snapshot = dataclasses.replace(captured, commit=earlier)

    snapshots.mark_stale(checkout)
    await _settled(snapshots, checkout, root)
    unchanged = snapshots.published(checkout)
    (root / "a.txt").write_text("edited again\n")
    snapshots.mark_stale(checkout)
    await _settled(snapshots, checkout, root)
    changed = snapshots.published(checkout)

    assert unchanged is not None and changed is not None
    # The same commit, so a listing made from it, and its comparison, stay current.
    assert unchanged.commit == earlier
    # A real change is captured and published again, after a recapture asked for it.
    assert changed.commit not in (None, earlier, captured.commit)
    assert await _published_ref(snapshots, checkout) == changed.commit


@pytest.mark.parametrize("cause", ["HEAD moves", "the index changes"])
async def test_a_capture_reruns_at_most_three_times_while_the_checkout_keeps_changing(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """E.g. an agent committing in a loop: the capture can't hold a background slot forever."""
    root = _repository(tmp_path / "repo")
    checkout = await _discover(root)
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    runs = []

    async def keeps_changing(*_args: object, **_kwargs: object) -> None:
        runs.append(1)
        if cause == "HEAD moves":
            raise HeadMoved
        snapshots._checkouts[checkout.top_level].again = True

    monkeypatch.setattr(snapshot_capture, "capture", keeps_changing)

    await _settled(snapshots, checkout, root)

    assert len(runs) == 1 + snapshot_capture.MAX_RERUNS
    state = snapshots._checkouts[checkout.top_level]
    assert state.retry_after == clock[0] + snapshot_capture.REFRESH_AFTER_S


NO_FIRST_COMMIT = None  # an outcome: the capture finds no HEAD to capture


async def test_captures_that_time_out_back_off_until_one_finishes(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "a.txt").write_text("edited\n")
    checkout = await _discover(root)
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    real_capture = snapshot_capture.capture
    times_out = [True]
    # The next captures' outcomes, before falling back to ``times_out``.
    outcomes: list[type[BaseException] | GitError | None] = []

    async def slow(*args: object, **kwargs: object) -> object:
        if outcomes:
            outcome = outcomes.pop(0)
            if outcome is NO_FIRST_COMMIT:
                return None  # e.g. a checkout with no first commit: done, nothing to publish
            raise outcome  # type: ignore[misc]
        if times_out[0]:
            raise GitError(GitProblem.TIMEOUT)
        return await real_capture(*args, **kwargs)  # type: ignore[arg-type]

    async def wait_after(*failures: type[BaseException] | GitError | None) -> float:
        """The wait set after a timeout that follows ``failures``, each its own capture."""
        outcomes.extend(failures)
        while True:
            last = not outcomes
            await _settled(snapshots, checkout, root)
            state = snapshots._checkouts[checkout.top_level]
            wait = state.retry_after - clock[0]
            clock[0] = state.retry_after
            if last:
                return wait

    monkeypatch.setattr(snapshot_capture, "capture", slow)
    waits = []
    for _ in range(8):
        await _settled(snapshots, checkout, root)
        state = snapshots._checkouts[checkout.top_level]
        waits.append(state.retry_after - clock[0])
        clock[0] = state.retry_after

    assert waits == [30, 60, 120, 240, 480, 960, 1800, 1800]
    # Past where doubling a float overflows, the wait is still the cap.
    assert snapshot_capture._retry_wait(1025) == snapshot_capture.MAX_TIMEOUT_BACKOFF_S
    times_out[0] = False
    await _settled(snapshots, checkout, root)
    assert snapshots.published(checkout) is not None
    times_out[0] = True
    snapshots.mark_stale(checkout)
    await _settled(snapshots, checkout, root)
    state = snapshots._checkouts[checkout.top_level]
    assert state.retry_after - clock[0] == 30  # a capture that finished started the steps over

    # Neither another failure, a checkout still changing at the rerun cap, nor one with no
    # commit yet is a timeout.
    clock[0] = state.retry_after
    assert await wait_after() == 60
    assert await wait_after(GitError(GitProblem.FAILED)) == 30
    assert await wait_after() == 60
    assert await wait_after(*[HeadMoved] * (1 + snapshot_capture.MAX_RERUNS)) == 30
    assert await wait_after() == 60
    assert await wait_after(NO_FIRST_COMMIT) == 30


async def test_a_checkout_that_has_timed_out_for_weeks_still_waits_its_capped_backoff(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the 30-minute cap, about three weeks of timeouts in a row: the wait still holds."""
    root = _repository(tmp_path / "repo")
    checkout = await _discover(root)
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])

    async def times_out(*_args: object, **_kwargs: object) -> None:
        raise GitError(GitProblem.TIMEOUT)

    monkeypatch.setattr(snapshot_capture, "capture", times_out)
    state = snapshots._checkouts.setdefault(checkout.top_level, snapshot_capture._Checkout())
    state.timeouts = 5000

    await _settled(snapshots, checkout, root)

    assert state.timeouts == 5001
    assert state.retry_after == clock[0] + snapshot_capture.MAX_TIMEOUT_BACKOFF_S
    assert snapshots.latest(checkout, root) is None and not snapshots.capturing(checkout)


async def test_a_store_mid_capture_is_never_evicted_and_a_new_checkout_waits(
    stores: SnapshotStores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot_store, "MAX_STORES", 1)
    first, second = _repository(tmp_path / "first"), _repository(tmp_path / "second")
    for root in (first, second):
        (root / "a.txt").write_text("edited\n")
    first_checkout, second_checkout = await _discover(first), await _discover(second)
    clock = [1000.0]
    snapshots = WorkingCopySnapshots(stores, clock=lambda: clock[0])
    real_capture = snapshot_capture.capture
    release, first_holds_its_store = asyncio.Event(), asyncio.Event()

    async def first_waits(checkout: GitRepository, *args: object, **kwargs: object) -> object:
        if checkout.top_level == first_checkout.top_level:
            first_holds_its_store.set()  # its store is made and registered by now
            await release.wait()
        return await real_capture(checkout, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(snapshot_capture, "capture", first_waits)
    snapshots.latest(first_checkout, first)
    await asyncio.wait_for(first_holds_its_store.wait(), 30)

    await _settled(snapshots, second_checkout, second)  # no store to be had while the first runs

    assert snapshots._checkouts[second_checkout.top_level].failures == 1
    assert stores.path_for(first_checkout.top_level).exists()
    release.set()
    await poll_until_async(lambda: not snapshots.capturing(first_checkout), timeout_s=30)
    published = snapshots.published(first_checkout)
    assert published is not None and published.commit is not None
    # Once the first is idle, the second gets a store after its wait, the first's evicted.
    clock[0] = snapshots._checkouts[second_checkout.top_level].retry_after
    await _settled(snapshots, second_checkout, second)
    admitted = snapshots.published(second_checkout)
    assert admitted is not None and admitted.commit is not None
    assert not stores.path_for(first_checkout.top_level).exists()
