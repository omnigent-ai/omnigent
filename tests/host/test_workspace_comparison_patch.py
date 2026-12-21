"""The patch between two commits of a comparison, against real Git.

Every page must hold exactly what `git diff` writes for the listed files beneath the folder,
whatever the user's configuration, cut into files and pages by the server's limits.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError

from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    COMPARISON_KIND_LAST_COMMIT,
    Comparison,
    ListWorkingCopyChangesRequest,
    ReadComparisonPatchRequest,
)
from omnigent.host.workspace_git import comparison, comparison_patch, snapshots
from omnigent.host.workspace_git.comparison_patch import read_comparison_patch
from omnigent.host.workspace_git.runner import GitRepository
from omnigent.host.workspace_git.working_copy import list_working_copy_changes
from tests._helpers.polling import poll_until_async
from tests.host.test_workspace_git_runner import _git, _repository
from tests.host.test_workspace_snapshot_comparison import snapshots_on  # noqa: F401

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the runner signals POSIX process groups"
)

_ODD_NAMES = ("tab\tname.txt", 'quote".txt', "back\\slash.txt", "ünï.md", "new\nline.txt")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def _changed_repository(root: Path) -> tuple[str, str]:
    """A repository whose second commit changes every kind of entry; its two commits."""
    _repository(root)
    (root / "keep.txt").write_text("unchanged\n")
    (root / "gone.txt").write_text("deleted later\n")
    (root / "mode.sh").write_text("echo\n")
    (root / "becomes-link").write_text("a file first\n")
    (root / "binary.dat").write_bytes(b"\x00\x01\x02")
    (root / "space.txt").write_text("a b\n")
    for name in _ODD_NAMES:
        (root / name).write_text(f"{name!r} before\n")
    (root / "sub").mkdir()
    (root / "sub" / "inner.txt").write_text("inner\n")
    base = _commit_all(root, "base")
    (root / "a.txt").write_text("a changed\n")
    (root / "gone.txt").unlink()
    (root / "added.txt").write_text("added\n")
    (root / "mode.sh").chmod(0o755)
    (root / "becomes-link").unlink()
    (root / "becomes-link").symlink_to("a.txt")
    (root / "binary.dat").write_bytes(b"\x00\x03\x04")
    (root / "space.txt").write_text("a  b\n")
    for name in _ODD_NAMES:
        (root / name).write_text(f"{name!r} after\n")
    (root / "sub" / "inner.txt").write_text("inner changed\n")
    _git(root, "add", "-A")
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},module")
    _git(root, "commit", "-q", "-m", "head")
    head = _git(root, "rev-parse", "HEAD").strip()
    return base, head


def _reference_patch(folder: Path, base: str, head: str, *extra: str) -> bytes:
    """What plain `git diff` writes for the comparison, with no user configuration."""
    return subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--ignore-submodules=dirty",
            "--relative",
            *extra,
            base,
            head,
            "--",
            ".",
        ],
        cwd=folder,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    ).stdout


async def _page(folder: Path, request: ReadComparisonPatchRequest) -> tuple[list[Any], str]:
    files, cursor = [], None
    async for response in read_comparison_patch(folder, request):
        if response.HasField("file"):
            assert cursor is None, "a file after the page's end"
            files.append(response.file)
        else:
            cursor = response.page.next_start_after
    assert cursor is not None, "no page message"
    return files, cursor


async def _all_pages(folder: Path, **fields: Any) -> tuple[list[Any], list[list[Any]]]:
    """Every page in turn: all the files, and each page's."""
    pages: list[list[Any]] = []
    cursor = ""
    while True:
        page, cursor = await _page(
            folder, ReadComparisonPatchRequest(start_after=cursor, **fields)
        )
        assert page, "an empty page"
        pages.append(page)
        if not cursor:
            return [file for page in pages for file in page], pages


def _joined(files: list[Any]) -> bytes:
    return b"".join(file.patch for file in files)


async def test_the_pages_hold_exactly_what_git_diff_writes(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)

    files, pages = await _all_pages(root, base=base, head=head)

    assert len(pages) == 1
    assert _joined(files) == _reference_patch(root, base, head)
    by_path = {file.path: file for file in files}
    assert set(by_path) >= {*_ODD_NAMES, "a.txt", "gone.txt", "added.txt", "module"}
    assert by_path["becomes-link"].patch.count(b"diff --git ") == 2  # a type change
    assert b"Binary files" in by_path["binary.dat"].patch
    assert by_path["module"].patch.endswith(f"+Subproject commit {'1' * 40}\n".encode())
    assert "keep.txt" not in by_path


async def test_a_folder_inside_a_larger_repository_sees_only_its_own_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    folder = root / "sub"
    (folder / "second.txt").write_text("second\n")
    head = _commit_all(root, "more under sub")

    every_page, pages = await _all_pages(folder, base=base, head=head, maximum_bytes=1)
    named = await _page(
        folder, ReadComparisonPatchRequest(base=base, head=head, paths=["inner.txt", "a.txt"])
    )

    assert len(pages) == 2  # one file a page
    assert [file.path for file in every_page] == ["inner.txt", "second.txt"]
    assert _joined(every_page) == _reference_patch(folder, base, head)
    assert b"a changed" not in _joined(every_page)
    assert [file.path for file in named[0]] == ["inner.txt"]


async def test_a_snapshot_head_is_diffed_in_the_store_from_the_folder(
    snapshots_on: None,  # noqa: F811
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "sub").mkdir()
    (root / "sub" / "in.txt").write_text("tracked\n")
    base = _commit_all(root, "sub")
    (root / "a.txt").write_text("edited outside the folder\n")
    (root / "sub" / "in.txt").write_text("edited\n")
    (root / "sub" / "untracked.txt").write_text("untracked\n")
    listing = await _captured_listing(root / "sub")
    snapshot = listing.base.snapshot.commit
    assert snapshot

    files, _ = await _all_pages(root / "sub", base=base, head=snapshot)

    assert [file.path for file in files] == ["in.txt", "untracked.txt"]
    assert b"+untracked" in files[1].patch and b"outside the folder" not in _joined(files)
    # The snapshot isn't in the checkout: only the store has it.
    found = subprocess.run(["git", "-C", str(root), "cat-file", "-e", snapshot], check=False)
    assert found.returncode != 0


async def _captured_listing(folder: Path) -> Any:
    request = ListWorkingCopyChangesRequest(
        comparison=Comparison(kind=COMPARISON_KIND_LAST_COMMIT), from_snapshot=True
    )
    await list_working_copy_changes(folder, request)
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
    return await list_working_copy_changes(folder, request)


@pytest.mark.parametrize(
    "setting",
    [
        "diff.submodule=log",
        "diff.submodule=diff",
        "diff.orderFile=ORDER",
        "diff.noprefix=true",
        "diff.mnemonicPrefix=true",
        "diff.relative=false",
        "color.ui=always",
        "color.diff=always",
        "core.quotePath=true",
        "diff.external=false",
        "diff.renames=true",
        "diff.context=10",
        "diff.interHunkContext=50",
        "diff.suppressBlankEmpty=true",
    ],
)
async def test_the_users_configuration_doesnt_change_the_pages(
    tmp_path: Path, setting: str
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    plain, _ = await _all_pages(root, base=base, head=head)
    (tmp_path / "order").write_text("sub/*\nz*\n")
    name, value = setting.split("=", 1)
    _git(root, "config", name, str(tmp_path / "order") if value == "ORDER" else value)

    configured, _ = await _all_pages(root, base=base, head=head)

    assert [file.path for file in configured] == [file.path for file in plain]
    assert _joined(configured) == _joined(plain)


def _recorded_pathspecs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Each patch call's pathspecs, as the host hands them to Git."""
    pathspecs: list[list[str]] = []
    real_run = GitRepository.run_unchecked

    async def recorded(self: GitRepository, arguments: Any, **options: Any) -> Any:
        if arguments[0] == "diff" and "--patch" in arguments:
            pathspecs.append(list(arguments[arguments.index("--") + 1 :]))
        return await real_run(self, arguments, **options)

    monkeypatch.setattr(GitRepository, "run_unchecked", recorded)
    return pathspecs


def _git_object(root: Path, command: str, text: str) -> str:
    """The object `git <command>` writes from ``text`` on its standard input."""
    return subprocess.run(
        [
            "git",
            "-C",
            str(root),
            command,
            *(["-w", "--stdin"] if command == "hash-object" else []),
        ],
        input=text,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _with_crafted_name(root: Path, head: str) -> str:
    """``head`` with its `x/big.txt` moved to `x/../big.txt`, a name Git won't check out."""
    big = _git(root, "rev-parse", f"{head}:x/big.txt").strip()
    good = _git_object(root, "hash-object", "good\n")
    dots = _git_object(root, "mktree", f"100644 blob {big}\tbig.txt\n")
    folder = _git_object(root, "mktree", f"100644 blob {good}\tgood.txt\n040000 tree {dots}\t..\n")
    kept = [line for line in _git(root, "ls-tree", head).splitlines() if not line.endswith("\tx")]
    tree = _git_object(
        root, "mktree", "".join(f"{line}\n" for line in [*kept, f"040000 tree {folder}\tx"])
    )
    return _git(root, "commit-tree", tree, "-p", f"{head}^", "-m", "crafted").strip()


@pytest.mark.parametrize(
    "shape",
    [
        "default-attributes",
        "forced-text",
        "forced-text-beneath-a-replaced-file",
        "forced-text-beneath-a-crafted-name",
    ],
)
async def test_a_blob_past_the_read_limit_is_never_diffed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """The repository's attributes can make Git diff any blob, so its size is checked first."""
    root = _repository(tmp_path / "repo")
    big = "x/big.txt" if shape.endswith(("replaced-file", "crafted-name")) else "big.txt"
    if shape != "default-attributes":
        (root / ".gitattributes").write_text("*.txt diff\n")
    (root / "x").write_text("a file first\n")
    (root / "small.txt").write_text("small\n")
    base = _commit_all(root, "base")
    if big.startswith("x/"):
        (root / "x").unlink()
        (root / "x").mkdir()
    (root / big).write_text("line\n" * (11 * 1024 * 1024 // 5))
    (root / "small.txt").write_text("small changed\n")
    head = _commit_all(root, "big")
    if shape.endswith("crafted-name"):
        head = _with_crafted_name(root, head)
    pathspecs = _recorded_pathspecs(monkeypatch)

    if shape.endswith("crafted-name"):
        # Git's pathspec `x` selects the unlisted `x/../big.txt` too: `x` is refused unasked.
        with pytest.raises(ConnectError) as refused:
            await _all_pages(root, base=base, head=head)
        alone, _ = await _page(
            root, ReadComparisonPatchRequest(base=base, head=head, paths=["small.txt"])
        )
        assert refused.value.code == Code.FAILED_PRECONDITION
        assert [file.path for file in alone] == ["small.txt"]
        assert pathspecs == [["small.txt"]]
        return
    files, _ = await _all_pages(root, base=base, head=head)
    alone, _ = await _page(root, ReadComparisonPatchRequest(base=base, head=head, paths=[big]))

    by_path = {file.path: file for file in files}
    oversized = {big, "x"} if big.startswith("x/") else {big}
    assert {path for path, file in by_path.items() if file.too_large} == oversized
    assert all(by_path[path].patch == b"" for path in oversized)
    assert by_path["small.txt"].patch.endswith(b"+small changed\n")
    assert [(file.path, file.too_large) for file in alone] == [(big, True)]
    # Git is never asked for the big blob, even by its folder's name, nor run with no files.
    assert pathspecs == [["small.txt"]]


@pytest.mark.parametrize("shape", ["bytes", "lines"])
async def test_a_file_past_the_patch_limit_is_sent_without_its_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    root = _repository(tmp_path / "repo")
    base = _git(root, "rev-parse", "HEAD").strip()
    if shape == "bytes":
        (root / "large.txt").write_text(("x" * 4000 + "\n") * 700)  # 2.8 MB, 700 lines
    else:
        (root / "large.txt").write_text("y\n" * 60_000)  # 120 kB, 60,000 lines
    (root / "small.txt").write_text("small\n")
    head = _commit_all(root, "large")
    largest = [0]
    real_append = comparison_patch._Splitter._append

    def measured(self: Any, data: bytes, *, ended: bool) -> None:
        real_append(self, data, ended=ended)
        largest[0] = max(largest[0], len(self._block))
        assert not self._too_large or not self._block, "a too-large file's bytes were kept"

    monkeypatch.setattr(comparison_patch._Splitter, "_append", measured)

    files, _ = await _all_pages(root, base=base, head=head)

    by_path = {file.path: file for file in files}
    assert by_path["large.txt"].too_large and by_path["large.txt"].patch == b""
    assert by_path["small.txt"].patch.endswith(b"+small\n")
    # The host never held more of the large file than the limit and one chunk of output.
    assert largest[0] <= comparison_patch.FILE_PATCH_BYTES + 64 * 1024


async def test_each_page_starts_git_after_the_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    whole, _ = await _all_pages(root, base=base, head=head)
    pathspecs = _recorded_pathspecs(monkeypatch)

    paged, pages = await _all_pages(root, base=base, head=head, maximum_bytes=300)

    assert len(pages) > 3
    assert [file.path for file in paged] == [file.path for file in whole]
    assert _joined(paged) == _joined(whole)
    # Each page asks Git only for the files after the last one sent, never the whole list.
    order = [file.path for file in whole]
    assert len(pathspecs) == len(pages)
    sent = 0
    for page, page_paths in zip(pages, pathspecs, strict=True):
        assert page_paths == order[sent:]
        sent += len(page)
    with pytest.raises(ConnectError) as refused:
        await _page(root, ReadComparisonPatchRequest(base=base, head=head, start_after="nope"))
    assert refused.value.code == Code.INVALID_ARGUMENT
    assert "start_after isn't a file" in refused.value.message
    with pytest.raises(ConnectError) as refused:
        await _page(root, ReadComparisonPatchRequest(base=base, head=head, start_after="../x"))
    assert refused.value.code == Code.INVALID_ARGUMENT
    # Refused as a way out of the folder, before any lookup.
    assert refused.value.message == "start_after: name a file beneath the folder"


async def test_a_name_starting_with_two_dots_is_a_file_not_a_way_out(tmp_path: Path) -> None:
    root = _repository(tmp_path / "repo")
    base = _git(root, "rev-parse", "HEAD").strip()
    (root / "..notes").write_text("notes\n")
    (root / "other.txt").write_text("other\n")
    head = _commit_all(root, "dots")

    # One file a page: the first page's cursor is `..notes`, and the next page follows it.
    paged, pages = await _all_pages(root, base=base, head=head, maximum_bytes=1)
    alone, _ = await _page(
        root, ReadComparisonPatchRequest(base=base, head=head, paths=["..notes"])
    )

    assert [[file.path for file in page] for page in pages] == [["..notes"], ["other.txt"]]
    assert _joined(paged) == _reference_patch(root, base, head)
    assert [file.path for file in alone] == ["..notes"]
    assert alone[0].patch == paged[0].patch


async def test_pathspecs_go_to_git_in_batches_under_the_argument_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    whole, _ = await _all_pages(root, base=base, head=head)
    calls: list[int] = []
    real_run = GitRepository.run_unchecked

    async def counted(self: GitRepository, arguments: Any, **options: Any) -> Any:
        if arguments[0] == "diff" and "--patch" in arguments:
            batch = arguments[arguments.index("--") + 1 :]
            calls.append(sum(len(path.encode()) + 1 for path in batch))
        return await real_run(self, arguments, **options)

    monkeypatch.setattr(GitRepository, "run_unchecked", counted)
    monkeypatch.setattr(comparison_patch, "ARGUMENT_BUDGET_BYTES", 40)

    batched, _ = await _all_pages(root, base=base, head=head)

    assert len(calls) > 3 and max(calls) <= 40
    assert _joined(batched) == _joined(whole)
    monkeypatch.setattr(comparison_patch, "ARGUMENT_BUDGET_BYTES", 10)
    with pytest.raises(ConnectError) as refused:
        await _all_pages(root, base=base, head=head)
    assert refused.value.code == Code.INVALID_ARGUMENT


async def test_ignoring_whitespace_leaves_a_whitespace_change_empty(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)

    files, _ = await _all_pages(root, base=base, head=head, ignore_whitespace=True)

    by_path = {file.path: file for file in files}
    assert by_path["space.txt"].patch == b"" and not by_path["space.txt"].too_large
    assert _joined(files) == _reference_patch(root, base, head, "--ignore-all-space")


async def test_output_that_isnt_the_listed_files_patch_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    real_changes = comparison.committed_changes

    async def missing_one(*args: Any) -> Any:
        entries, unrepresentable = await real_changes(*args)
        return [entry for entry in entries if entry.path != "a.txt"], unrepresentable

    async def diffs_everything(self: GitRepository, arguments: Any, **options: Any) -> Any:
        if arguments[0] == "diff" and "--patch" in arguments:
            arguments = [*arguments[: arguments.index("--") + 1], "."]
        return await real_run(self, arguments, **options)

    real_run = GitRepository.run_unchecked
    monkeypatch.setattr(comparison, "committed_changes", missing_one)
    monkeypatch.setattr(GitRepository, "run_unchecked", diffs_everything)

    with pytest.raises(ConnectError) as refused:
        await _page(root, ReadComparisonPatchRequest(base=base, head=head))

    assert refused.value.code == Code.FAILED_PRECONDITION


@pytest.mark.parametrize("output", [b"not a patch\n", b"diff --git a/x b/x"])
def test_output_before_the_first_header_or_a_cut_header_fails_closed(output: bytes) -> None:
    splitter = comparison_patch._Splitter(["x"], frozenset(), 1024, 0)

    with pytest.raises(comparison_patch._Mismatch):
        splitter.feed(output)
        splitter.finish()


async def test_a_diff_git_refuses_fails_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    real_arguments = comparison_patch._diff_arguments
    monkeypatch.setattr(
        comparison_patch,
        "_diff_arguments",
        lambda *args, **options: [
            "diff",
            "--no-such-option",
            *real_arguments(*args, **options)[1:],
        ],
    )

    with pytest.raises(ConnectError) as refused:
        await _page(root, ReadComparisonPatchRequest(base=base, head=head))

    assert refused.value.code == Code.UNAVAILABLE


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"base": "main", "head": "1" * 40}, Code.INVALID_ARGUMENT),
        ({"base": "1" * 40, "head": "2" * 40}, Code.NOT_FOUND),
        ({"base": "TREE"}, Code.NOT_FOUND),
        ({"paths": ["a.txt"] * 1_001}, Code.INVALID_ARGUMENT),
        ({"paths": ["/etc/passwd"]}, Code.INVALID_ARGUMENT),
        ({"paths": ["../outside.txt"]}, Code.INVALID_ARGUMENT),
    ],
)
async def test_a_malformed_or_unknown_request_is_refused(
    tmp_path: Path, fields: dict[str, Any], code: Code
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    if fields.get("base") == "TREE":
        fields = {"base": _git(root, "rev-parse", f"{base}^{{tree}}").strip()}  # not a commit

    with pytest.raises(ConnectError) as refused:
        await _page(root, ReadComparisonPatchRequest(**{"base": base, "head": head, **fields}))

    assert refused.value.code == code


async def test_a_call_past_its_deadline_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    monkeypatch.setattr(comparison_patch, "LISTING_DEADLINE_S", 0.0)

    with pytest.raises(ConnectError) as refused:
        await _page(root, ReadComparisonPatchRequest(base=base, head=head))

    assert refused.value.code == Code.DEADLINE_EXCEEDED


@pytest.mark.parametrize("raw_name", [False, True], ids=["utf-8-names", "a-raw-name-beneath"])
@pytest.mark.parametrize("direction", ["file-becomes-folder", "folder-becomes-file"])
async def test_a_file_whose_path_a_folder_takes_is_read_alone_and_across_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direction: str, raw_name: bool
) -> None:
    """A pathspec for `x` also matches `x/y`, so Git writes both when only `x` is asked.

    It matches a name the listing leaves out as not UTF-8 too, which no page sends.
    """
    root = _repository(tmp_path / "repo")
    (root / "w.txt").write_text("w\n")
    raw = root / os.fsdecode(b"x/raw-\xff.txt")

    def fill_folder(text: str) -> None:
        (root / "x").mkdir()
        (root / "x" / "y").write_text(text)
        if raw_name:
            raw.write_text(text)

    if direction == "file-becomes-folder":
        (root / "x").write_text("a file first\n")
    else:
        fill_folder("in a folder first\n")
    base = _commit_all(root, "base")
    if direction == "file-becomes-folder":
        (root / "x").unlink()
        fill_folder("now in a folder\n")
    else:
        shutil.rmtree(root / "x")
        (root / "x").write_text("now a file\n")
    (root / "w.txt").write_text("w changed\n")
    head = _commit_all(root, "head")
    whole, _ = await _all_pages(root, base=base, head=head)
    assert [file.path for file in whole] == ["w.txt", "x", "x/y"]

    alone, _ = await _page(root, ReadComparisonPatchRequest(base=base, head=head, paths=["x"]))
    # One path a batch, so `x` and `x/y` are asked of Git apart.
    monkeypatch.setattr(comparison_patch, "ARGUMENT_BUDGET_BYTES", 6)
    batched, _ = await _all_pages(root, base=base, head=head)

    assert [file.path for file in alone] == ["x"]
    assert alone[0].patch == next(file for file in whole if file.path == "x").patch
    assert [file.path for file in batched] == ["w.txt", "x", "x/y"]
    reference = _reference_patch(root, base, head).split(b"diff --git ")
    listed_only = b"diff --git ".join(block for block in reference if b"\xff" not in block)
    assert _joined(batched) == _joined(whole) == listed_only


async def test_descendant_headers_are_rendered_once_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    (root / "replaced").write_text("old\n")
    base = _commit_all(root, "base")
    (root / "replaced").unlink()
    (root / "replaced").mkdir()
    names = [*(f"file-{index:04d}.txt" for index in range(128)), *_ODD_NAMES]
    for name in names:
        (root / "replaced" / name).write_text("new\n")
    head = _commit_all(root, "head")
    rendered: list[str | bytes] = []
    real_header = comparison_patch.expected_header

    def counted(path: str | bytes) -> bytes:
        rendered.append(path)
        return real_header(path)

    monkeypatch.setattr(comparison_patch, "expected_header", counted)

    files, cursor = await _page(
        root, ReadComparisonPatchRequest(base=base, head=head, paths=["replaced"])
    )

    assert cursor == ""
    assert [file.path for file in files] == ["replaced"]
    assert files[0].patch.endswith(b"-old\n")
    assert set(rendered) == {"replaced", *(f"replaced/{name}".encode() for name in names)}
    assert len(rendered) == len(names) + 1


async def test_the_page_output_limit_ends_a_page_before_a_file_under_its_own_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Output past the page's read limit, mostly oversized files, leaves the file it reached
    for the next page instead of reporting it too large; the limit spans the page's batches."""
    root = _repository(tmp_path / "repo")
    base = _git(root, "rev-parse", "HEAD").strip()
    for index in range(6):
        (root / f"big{index}.txt").write_text("x" * 3000 + "\n")  # over the scaled file limit
        (root / f"small{index}.txt").write_text(f"small {index}\n")
    head = _commit_all(root, "files")
    whole, _ = await _all_pages(root, base=base, head=head)
    monkeypatch.setattr(comparison_patch, "FILE_PATCH_BYTES", 1000)
    monkeypatch.setattr(comparison_patch, "_PAGE_OUTPUT_BYTES", 5000)
    monkeypatch.setattr(comparison_patch, "ARGUMENT_BUDGET_BYTES", 12)  # one path a batch

    paged, pages = await _all_pages(root, base=base, head=head)

    assert len(pages) > 1  # the read limit counts every batch of the page
    assert [file.path for file in paged] == [file.path for file in whole]
    for file, reference in zip(paged, whole, strict=True):
        if file.path.startswith("small"):
            assert not file.too_large and file.patch == reference.patch
        else:
            assert file.too_large and file.patch == b""


def test_the_file_under_way_when_the_output_limit_passes_waits_for_the_next_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(comparison_patch, "FILE_PATCH_BYTES", 100)
    monkeypatch.setattr(comparison_patch, "_PAGE_OUTPUT_BYTES", 300)
    expected = ["big.txt", "small.txt"]
    splitter = comparison_patch._Splitter(expected, frozenset(), 1024, 0)
    big = comparison_patch.expected_header("big.txt") + b"+" + b"x" * 250 + b"\n"
    small = comparison_patch.expected_header("small.txt") + b"+small\n"

    with pytest.raises(comparison_patch._PageFull):
        splitter.feed(big + small)

    # The large file is over its own limit; the small one comes on the next page, whole.
    assert [(file.path, file.too_large) for file in splitter.files] == [("big.txt", True)]
    alone = comparison_patch._Splitter(expected[1:], frozenset(), 1024, 0)
    alone.feed(small)
    alone.finish()
    assert [(file.path, file.patch) for file in alone.files] == [("small.txt", small)]


def test_files_from_the_pages_earlier_batches_count_toward_its_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(comparison_patch, "_PAGE_OUTPUT_BYTES", 300)
    small = comparison_patch.expected_header("small.txt") + b"+small\n"
    # The page's earlier batches held a file and read most of its output.
    splitter = comparison_patch._Splitter(
        ["small.txt"], frozenset(), 1024, 0, received=290, earlier_files=1
    )

    with pytest.raises(comparison_patch._PageFull):
        splitter.feed(small)

    assert splitter.files == []  # it waits for the next page, not reported too large
    # And past the page's byte budget, a file isn't taken as the page's first.
    over = comparison_patch._Splitter(["small.txt"], frozenset(), 10, 5, earlier_files=1)
    with pytest.raises(comparison_patch._PageFull):
        over.feed(small)
        over.finish()


async def test_a_later_batch_crossing_the_output_limit_leaves_its_file_for_the_next_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    base = _git(root, "rev-parse", "HEAD").strip()
    (root / "big.txt").write_text("x" * 3000 + "\n")
    (root / "small.txt").write_text("small\n")
    head = _commit_all(root, "files")
    whole, _ = await _all_pages(root, base=base, head=head)
    big, small = (file.patch for file in whole)
    monkeypatch.setattr(comparison_patch, "FILE_PATCH_BYTES", 1000)
    # Crossed partway through the second batch's file, the small one.
    monkeypatch.setattr(comparison_patch, "_PAGE_OUTPUT_BYTES", len(big) + len(small) // 2)
    monkeypatch.setattr(comparison_patch, "ARGUMENT_BUDGET_BYTES", 12)

    paged, pages = await _all_pages(root, base=base, head=head)

    assert [[file.path for file in page] for page in pages] == [["big.txt"], ["small.txt"]]
    assert paged[0].too_large and paged[1].patch == small


async def test_the_listing_is_walked_once_a_call_however_many_batches_it_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding a batch's folder-matched files never walks the whole listing again per batch."""
    root = tmp_path / "repo"
    base, head = _changed_repository(root)
    walks = [0]

    class CountedList(list[str]):
        def __iter__(self) -> Any:
            walks[0] += 1
            return super().__iter__()

    real_descendants = comparison_patch.folder_matches

    def counted(listed: Any, unlisted: Any = ()) -> Any:
        return real_descendants(CountedList(listed), unlisted)

    monkeypatch.setattr(comparison_patch, "folder_matches", counted)
    monkeypatch.setattr(comparison_patch, "ARGUMENT_BUDGET_BYTES", 40)  # many batches

    files, _ = await _all_pages(root, base=base, head=head)

    assert len(files) > 10
    assert walks[0] == 1


def test_a_batch_finds_only_the_changed_files_beneath_its_own_paths() -> None:
    listed = ["a", "a/b", "a/b/c", "ab", "x/y", "z"]
    matches = comparison_patch.folder_matches(listed, [b"a/\xff", b"\xff/a", b"z\xff/q"])

    assert matches(["a"]) == {"a": [b"a/b", b"a/b/c", b"a/\xff"]}
    assert matches(["a/b", "z"]) == {"a/b": [b"a/b/c"]}
    assert matches(["ab", "x/y", "z"]) == {}
    assert comparison_patch.folder_matches(["p/q", "r"])(["p/q", "r"]) == {}
