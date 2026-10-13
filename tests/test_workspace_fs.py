"""Tests for :mod:`omnigent.workspace_fs`.

The :class:`WorkspaceReader` serves the web file panel (browse, changed
files, diffs, search, file content) directly from disk when a session's
runner is offline but its host still holds the workspace. These tests
cover the four ops plus the read-only path-confinement guarantee, using a
real temp directory (and a real git repo for the change-tracking ops) so
the subprocess/os codepaths are exercised end to end.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from omnigent import workspace_fs
from omnigent.workspace_fs import WorkspaceReader, WorkspaceReaderError, read_repository_branches


def _git_env() -> dict[str, str]:
    """Env with a dummy git identity so ``git commit`` never prompts.

    :returns: Copy of the current environment with author/committer set.
    """
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _git_repo(path: Path) -> None:
    """Initialize a git repo at *path* with one committed file.

    :param path: Directory to turn into a git working tree.
    """
    env = _git_env()
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, env=env)
    (path / "committed.txt").write_text("original\n")
    subprocess.run(
        ["git", "add", "committed.txt"], cwd=path, check=True, capture_output=True, env=env
    )
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True, env=env
    )


# ── list_or_read ──────────────────────────────────────────────────────


def test_list_dir_returns_entries(tmp_path: Path) -> None:
    """Listing the root returns each entry with its type and size.

    Mirrors the runner's ``/filesystem`` listing so the "All files"
    tab renders identically when served from the host.
    """
    (tmp_path / "a.txt").write_text("hello")
    (tmp_path / "sub").mkdir()
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("", limit=100, order="asc")

    assert result["object"] == "list"
    by_path = {e["path"]: e for e in result["data"]}
    assert by_path["a.txt"]["type"] == "file"
    assert by_path["a.txt"]["bytes"] == 5
    assert by_path["sub"]["type"] == "directory"


@pytest.mark.parametrize("path", ["", "nested"])
@pytest.mark.parametrize(
    ("after_name", "start", "limit"),
    [
        (None, 0, 5),
        (None, 0, 0),
        ("before-first", 0, 5),
        ("entry-0049.txt", 50, 5),
        ("entry-0049.txt.missing", 50, 5),
        ("entry-0096.txt", 97, 5),
        ("entry-0099.txt", 100, 5),
        ("past-the-end", 100, 5),
    ],
)
def test_list_directory_stats_only_the_page_and_one_lookahead(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    after_name: str | None,
    start: int,
    limit: int,
) -> None:
    directory = tmp_path / path
    directory.mkdir(exist_ok=True)
    names = [f"entry-{index:04d}.txt" for index in range(100)]
    for name in names:
        (directory / name).touch()
    reader = WorkspaceReader(tmp_path)
    original_stat = Path.stat
    statted: list[str] = []

    def counted_stat(entry: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if entry.parent == directory:
            statted.append(entry.name)
        return original_stat(entry, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", counted_stat)
    after = os.path.join(path, after_name) if after_name else None

    page = reader.list_directory(path, limit=limit, after=after)

    expected = [os.path.join(path, name) for name in names[start : start + limit]]
    assert [entry["path"] for entry in page.data] == expected
    assert page.first_id == (expected[0] if expected else None)
    assert page.last_id == (expected[-1] if expected else None)
    assert page.has_more is (start + limit < len(names))
    assert statted == names[start : start + limit + 1]


def test_list_directory_reads_past_entries_without_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.txt", "b.txt", "c.txt", "d.txt", "e.txt"):
        (tmp_path / name).touch()
    reader = WorkspaceReader(tmp_path)
    original_stat = Path.stat

    def unreadable_stat(entry: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if entry.parent == tmp_path and entry.name in {"b.txt", "e.txt"}:
            raise PermissionError(entry)
        return original_stat(entry, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", unreadable_stat)

    first = reader.list_directory("", limit=2, after=None)
    last = reader.list_directory("", limit=2, after=first.last_id)

    assert [entry["name"] for entry in first.data] == ["a.txt", "c.txt"]
    assert first.has_more is True
    assert [entry["name"] for entry in last.data] == ["d.txt"]
    assert last.has_more is False


def test_read_text_file_returns_utf8_content(tmp_path: Path) -> None:
    """Reading a text file returns its UTF-8 content inline.

    This is exactly the payload the file viewer renders; if it were
    empty the viewer would show a blank file while the agent is asleep.
    """
    (tmp_path / "note.md").write_text("# Title\nbody\n")
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("note.md")

    assert result["object"] == "session.environment.filesystem.file_content"
    assert result["encoding"] == "utf-8"
    assert result["content"] == "# Title\nbody\n"


def test_read_text_file_has_no_agent_line_cap(tmp_path: Path) -> None:
    """Host fallback serves the full file even when it exceeds 2,000 lines."""
    content = "".join(f"# line {i}: café\n" for i in range(1, 3_001))
    (tmp_path / "large.py").write_text(content, encoding="utf-8")
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("large.py")

    assert result["truncated"] is False
    assert result["encoding"] == "utf-8"
    assert result["content"] == content
    assert result["bytes"] == len(content.encode("utf-8"))


def test_read_binary_file_returns_base64(tmp_path: Path) -> None:
    """Reading a non-UTF-8 file returns base64-encoded content.

    Matches the runner: binary files can't decode as text, so the panel
    receives them base64 to download/preview rather than corrupting them.
    """
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00\x01")
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("blob.bin")

    assert result["encoding"] == "base64"


def test_read_missing_file_raises_not_found(tmp_path: Path) -> None:
    """A missing path raises a 404 ``WorkspaceReaderError``.

    The server reproduces the runner's 404 from this, so a client sees
    the same "not found" it would with a live runner.
    """
    reader = WorkspaceReader(tmp_path)
    with pytest.raises(WorkspaceReaderError) as excinfo:
        reader.list_or_read("nope.txt")
    assert excinfo.value.status == 404


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_read_fifo_raises_not_found_without_blocking(tmp_path: Path) -> None:
    """A FIFO with no writer answers 404 instead of hanging the reader thread."""
    os.mkfifo(tmp_path / "pipe")
    reader = WorkspaceReader(tmp_path)
    with pytest.raises(WorkspaceReaderError) as excinfo:
        reader.read_file_bytes("pipe")
    assert excinfo.value.status == 404


def test_list_directory_skips_a_non_utf8_name_and_pages_past_it(tmp_path: Path) -> None:
    """A name that isn't valid UTF-8 can't be sent; every other entry stays reachable."""
    for name in ("a.txt", "z.txt"):
        (tmp_path / name).write_text("x")
    try:
        with open(os.fsencode(tmp_path) + b"/m\xff.txt", "wb"):
            pass
    except OSError:
        pytest.skip("this filesystem rejects non-UTF-8 names")
    reader = WorkspaceReader(tmp_path)

    names: list[str] = []
    after: str | None = None
    while True:
        page = reader.list_directory("", limit=1, after=after)
        names += [e["name"] for e in page.data]
        if not page.has_more:
            break
        after = page.last_id

    assert names == ["a.txt", "z.txt"]
    listing = reader.list_or_read("", limit=10, order="asc")
    assert [e["name"] for e in listing["data"]] == ["a.txt", "z.txt"]  # type: ignore[union-attr]


def test_read_oversize_file_is_capped_and_flagged(tmp_path: Path, monkeypatch) -> None:
    """A file larger than the byte cap is truncated and marked ``truncated``.

    The reader reads at most the cap (+1 sentinel byte) from disk rather than
    slurping the whole file, so a huge file can't OOM the host. Uses a tiny cap
    so the test writes only a few bytes.
    """
    monkeypatch.setattr("omnigent.workspace_fs._MAX_READ_BYTES", 8)
    (tmp_path / "big.txt").write_text("0123456789abcdef")  # 16 bytes > cap 8
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("big.txt")

    assert result["truncated"] is True
    assert result["content"] == "01234567"  # exactly the first cap bytes
    assert result["bytes"] == 8


def test_oversize_text_split_on_codepoint_stays_text(tmp_path: Path, monkeypatch) -> None:
    """A text file truncated mid-codepoint still serves as UTF-8, not base64.

    The byte cap can fall inside a multi-byte character; dropping the partial
    trailing codepoint keeps the file classified as text (matching the runner's
    boundary-safe truncation) instead of flipping it to base64.
    """
    monkeypatch.setattr("omnigent.workspace_fs._MAX_READ_BYTES", 4)
    # "aé" → b"a\xc3\xa9"; cap 4 keeps "aé" whole, so pad so the cap lands
    # inside the é: 3 ASCII + é = b"abc\xc3\xa9", cap 4 splits the é.
    (tmp_path / "u.txt").write_text("abcé")
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("u.txt")

    assert result["encoding"] == "utf-8"
    assert result["truncated"] is True
    assert result["content"] == "abc"  # partial é dropped, not corrupted


def test_oversize_binary_still_serves_base64(tmp_path: Path, monkeypatch) -> None:
    """A truncated genuinely-binary file stays base64, not rescued as text.

    The codepoint-split rescue must only apply to a partial trailing sequence;
    a binary file has invalid bytes earlier in the buffer and must fall through
    to base64.
    """
    monkeypatch.setattr("omnigent.workspace_fs._MAX_READ_BYTES", 4)
    (tmp_path / "b.bin").write_bytes(b"\xff\xfe\x00\x01\x02\x03")  # 6 bytes > cap 4
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("b.bin")

    assert result["encoding"] == "base64"
    assert result["truncated"] is True


def test_list_dir_includes_broken_symlink_as_file(tmp_path: Path) -> None:
    """A broken symlink is listed as ``type="file"`` with no size, like the runner.

    ``stat`` (follows the link) raises for a dangling target; the reader falls
    back to ``lstat`` and still lists the entry rather than silently dropping
    it — matching the runner's ``list_dir``.
    """
    (tmp_path / "dangling").symlink_to(tmp_path / "does_not_exist")
    reader = WorkspaceReader(tmp_path)

    result = reader.list_or_read("", limit=100, order="asc")

    by_path = {e["path"]: e for e in result["data"]}
    assert "dangling" in by_path, "broken symlink must still appear in the listing"
    assert by_path["dangling"]["type"] == "file"
    assert by_path["dangling"]["bytes"] is None


# ── Path confinement (read-only, workspace-root only) ─────────────────


def test_path_traversal_is_rejected(tmp_path: Path) -> None:
    """A ``../`` escape is rejected with a 400 rather than reading outside.

    The host serves files without the harness sandbox, so confinement to
    the workspace root must live in the reader itself — a leak here would
    expose arbitrary host files.
    """
    reader = WorkspaceReader(tmp_path)
    with pytest.raises(WorkspaceReaderError) as excinfo:
        reader.list_or_read("../secret")
    assert excinfo.value.status == 400


def test_absolute_path_is_rejected(tmp_path: Path) -> None:
    """An absolute path is rejected rather than escaping the root."""
    reader = WorkspaceReader(tmp_path)
    with pytest.raises(WorkspaceReaderError) as excinfo:
        reader.list_or_read("/etc/passwd")
    assert excinfo.value.status == 400


def test_symlink_escaping_root_is_rejected(tmp_path: Path) -> None:
    """A symlink pointing outside the root resolves out and is rejected.

    ``_resolve`` canonicalizes then checks containment, so a symlink can't
    smuggle a read of a file outside the workspace.
    """
    outside = tmp_path.parent / "outside_secret.txt"
    outside.write_text("secret")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link.txt").symlink_to(outside)
    reader = WorkspaceReader(workspace)

    with pytest.raises(WorkspaceReaderError) as excinfo:
        reader.list_or_read("link.txt")
    assert excinfo.value.status == 400


# ── search ────────────────────────────────────────────────────────────


def test_search_matches_by_substring(tmp_path: Path) -> None:
    """Search returns files whose name/path contains the query.

    Same semantics as the runner's ``/search`` so the Explore tab's
    results match when served from the host.
    """
    (tmp_path / "alpha.py").write_text("x")
    (tmp_path / "beta.py").write_text("y")
    reader = WorkspaceReader(tmp_path)

    result = reader.search("alpha")

    paths = {e["path"] for e in result["data"]}
    assert paths == {"alpha.py"}


def test_search_blank_query_returns_empty(tmp_path: Path) -> None:
    """A whitespace-only query returns nothing instead of walking the tree.

    Matches the runner's guard against an accidental full-tree scan.
    """
    (tmp_path / "a.py").write_text("x")
    reader = WorkspaceReader(tmp_path)

    result = reader.search("   ")

    assert result["data"] == []


def test_search_exclude_glob_prunes_results(tmp_path: Path) -> None:
    """An exclude glob drops matching files from the results."""
    (tmp_path / "keep.py").write_text("x")
    node_modules = tmp_path / "node_modules"
    node_modules.mkdir()
    (node_modules / "keep.py").write_text("y")
    reader = WorkspaceReader(tmp_path)

    result = reader.search("keep", exclude="**/node_modules")

    paths = {e["path"] for e in result["data"]}
    assert paths == {"keep.py"}


def test_search_returns_matching_directories(tmp_path: Path) -> None:
    """A query matching a directory name surfaces it as a directory entry.

    Mirrors the runner's ``/search`` so a folder can be revealed from the
    Explore tab whether the runner or the host answers.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("x")
    reader = WorkspaceReader(tmp_path)

    result = reader.search("src")

    by_path = {e["path"]: e for e in result["data"]}
    assert by_path["src"]["type"] == "directory"
    # A directory has no byte size.
    assert by_path["src"]["bytes"] is None


def test_search_defers_deep_noise_subtree_to_reach_later_real_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deep dependency subtree must not starve a later-sorted real directory.

    ``aaa/node_modules/<many>`` sorts before ``zzz/target``; without globally
    deferring the noise subtree, a tight budget is exhausted inside
    node_modules before the walk reaches the real match. Mirrors the runner.
    """
    noise = tmp_path / "aaa" / "node_modules"
    noise.mkdir(parents=True)
    for i in range(40):
        (noise / f"dep{i}.js").write_text("x")
    target = tmp_path / "zzz" / "target"
    target.mkdir(parents=True)
    (target / "keep.txt").write_text("y")

    monkeypatch.setattr("omnigent.workspace_fs._SEARCH_SCAN_BUDGET", 20)
    reader = WorkspaceReader(tmp_path)

    result = reader.search("target")

    paths = {e["path"] for e in result["data"]}
    assert "zzz/target" in paths, (
        f"the real 'zzz/target' directory must be reached despite the earlier "
        f"aaa/node_modules subtree, got {paths}"
    )


def test_search_does_not_follow_symlinked_deprioritized_dir(tmp_path: Path) -> None:
    """A symlinked noise dir must not let the walk escape the workspace root.

    Mirrors the runner: the deferred second pass walks each noise root directly,
    and ``os.walk`` follows a top-level symlink, so a committed ``node_modules``
    symlink pointing outside the workspace would disclose the target's contents.
    Deferring only real directories preserves the ``followlinks=False`` boundary.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("leaked")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "node_modules").symlink_to(outside, target_is_directory=True)
    reader = WorkspaceReader(ws)

    result = reader.search("secret")

    paths = {e["path"] for e in result["data"]}
    assert not any("secret" in p for p in paths), (
        f"search must not descend a symlinked node_modules and leak the target's "
        f"contents, got {paths}"
    )


# ── changes / diff (git mode) ─────────────────────────────────────────


def test_changes_lists_git_working_tree_modifications(tmp_path: Path) -> None:
    """In a git workspace, ``changes`` reports working-tree modifications.

    This is the "Changed" tab. Git mode reconstructs it purely from disk,
    so it works identically whether the runner or the host answers.
    """
    _git_repo(tmp_path)
    (tmp_path / "committed.txt").write_text("modified\n")
    (tmp_path / "new.txt").write_text("added\n")
    reader = WorkspaceReader(tmp_path)

    result = reader.changes("conv_x")

    by_path = {e["path"]: e for e in result["data"]}
    assert by_path["committed.txt"]["status"] == "modified"
    assert by_path["new.txt"]["status"] == "created"
    # The host-served list matches the runner: the tracked edit gets numstat
    # counts (one line rewritten); the untracked file reports untracked_lines.
    assert by_path["committed.txt"]["lines_added"] == 1
    assert by_path["committed.txt"]["lines_removed"] == 1
    assert by_path["committed.txt"]["untracked_lines"] is None
    assert by_path["new.txt"]["lines_added"] is None
    assert by_path["new.txt"]["lines_removed"] is None
    assert by_path["new.txt"]["untracked_lines"] == 1


def test_diff_returns_before_and_after_for_modified_file(tmp_path: Path) -> None:
    """``diff`` returns committed ``before`` and on-disk ``after`` content.

    Backs the before/after diff view; ``before`` comes from ``git show``
    and ``after`` from disk — both readable without a runner.
    """
    _git_repo(tmp_path)
    (tmp_path / "committed.txt").write_text("modified\n")
    reader = WorkspaceReader(tmp_path)

    result = reader.diff("conv_x", "committed.txt")

    assert result["before"] == "original\n"
    assert result["after"] == "modified\n"


def test_diff_reports_unavailable_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_repo(tmp_path)
    (tmp_path / "committed.txt").write_text("modified\n")
    reader = WorkspaceReader(tmp_path)

    def unavailable(path: str) -> str | None:
        raise workspace_fs.GitStatusUnavailable("baseline unavailable")

    monkeypatch.setattr(reader._registry, "get_baseline", unavailable)
    with pytest.raises(WorkspaceReaderError) as excinfo:
        reader.diff("conv_x", "committed.txt")
    assert excinfo.value.status == 500
    assert excinfo.value.code == "git_status_failed"


def test_diff_unchanged_file_raises_not_found(tmp_path: Path) -> None:
    """A file with no working-tree change is not in the registry → 404.

    Matches the runner's diff endpoint, which 404s for a path that was
    never modified this session.
    """
    _git_repo(tmp_path)
    reader = WorkspaceReader(tmp_path)

    with pytest.raises(WorkspaceReaderError) as excinfo:
        reader.diff("conv_x", "committed.txt")
    assert excinfo.value.status == 404


def test_changes_non_git_workspace_is_empty(tmp_path: Path) -> None:
    """A non-git workspace reports no changes from the host.

    The host has no access to the live agent's in-memory edit history, so
    the changed-files list is empty (documented degradation) — but the
    call must succeed, not error.
    """
    (tmp_path / "a.txt").write_text("x")
    reader = WorkspaceReader(tmp_path)

    result = reader.changes("conv_x")

    assert result["data"] == []


# ── GitHub ops (host fallback) ────────────────────────────────────────


def _git_branch_repo(path: Path) -> None:
    """A repo with a ``main`` base and a ``feature`` branch that edits a file."""
    env = _git_env()
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, env=env)
    (path / "app.txt").write_text("base\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "base"], cwd=path, check=True, capture_output=True, env=env
    )
    subprocess.run(
        ["git", "branch", "-M", "main"], cwd=path, check=True, capture_output=True, env=env
    )
    subprocess.run(
        ["git", "checkout", "-b", "feature"], cwd=path, check=True, capture_output=True, env=env
    )
    (path / "app.txt").write_text("changed\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "feature"], cwd=path, check=True, capture_output=True, env=env
    )


@pytest.mark.parametrize("state", ["pushed", "local", "deleted", "detached", "offline", "timeout"])
def test_repository_branch_checks_original_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Remote existence, not tracking configuration, decides whether a fork can clone a branch."""
    checkout = tmp_path / "repo"
    checkout.mkdir()
    _git_branch_repo(checkout)
    remote = tmp_path / "remote.git"

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=checkout, check=True, capture_output=True, env=_git_env()
        )

    git("init", "--bare", str(remote))
    git("remote", "add", "origin", str(tmp_path / "different.git"))
    git("push", str(remote), "main")
    if state in {"pushed", "deleted", "detached"}:
        git("push", str(remote), "feature")
        if state == "deleted":
            # Leave a stale remote-tracking ref; the remote no longer has this branch.
            git("update-ref", "refs/remotes/origin/feature", "HEAD")
            git("push", str(remote), "--delete", "feature")
        elif state == "detached":
            git("checkout", "--detach")
    url = str(remote if state != "offline" else tmp_path / "missing.git")
    original_config = (checkout / ".git/config").read_bytes()
    original_index = (checkout / ".git/index").read_bytes()
    if state == "timeout":
        original_run = subprocess.run

        def run(args, **kwargs):
            if "ls-remote" in args:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return original_run(args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
    result = read_repository_branches(tmp_path, [{"url": url, "path": "repo"}])
    assert result == {
        "repositories": [
            {
                "url": url,
                "branch": None if state == "detached" else "feature",
                "pushed": True
                if state == "pushed"
                else False
                if state in {"local", "deleted"}
                else None,
            }
        ]
    }
    assert read_repository_branches(tmp_path, [{"url": url, "path": "missing"}]) == {
        "repositories": [{"url": url, "branch": None, "pushed": None}]
    }
    assert read_repository_branches(checkout, [{"url": url, "path": ""}]) == result
    if state == "pushed":
        second = tmp_path / "second"
        second.mkdir()
        _git_branch_repo(second)
        second_remote = tmp_path / "second.git"
        git("init", "--bare", str(second_remote))
        assert read_repository_branches(
            tmp_path,
            [
                {"url": url, "path": "repo"},
                {"url": str(second_remote), "path": "second"},
            ],
        ) == {
            "repositories": [
                {"url": url, "branch": "feature", "pushed": True},
                {"url": str(second_remote), "branch": "feature", "pushed": False},
            ]
        }
    assert (checkout / ".git/config").read_bytes() == original_config
    assert (checkout / ".git/index").read_bytes() == original_index


@pytest.mark.parametrize("path", ["../outside", "escape", "/outside"])
def test_repository_branches_confine_checkout_paths(tmp_path: Path, path: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "escape").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(WorkspaceReaderError) as failure:
        read_repository_branches(workspace, [{"url": "https://example.com/repo", "path": path}])
    assert failure.value.status == 400


def test_github_info_without_gh_reports_no_pr(tmp_path: Path, monkeypatch) -> None:
    """Without ``gh`` the host reports the git repo/branch but no PR or base.

    The tab is a pure PR view, so ``base_ref`` stays null until a PR resolves it.
    """
    from omnigent.runner import github_resource

    _git_branch_repo(tmp_path)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: None)
    reader = WorkspaceReader(tmp_path)

    info = reader.github_info()

    assert info["available"] is True
    assert info["gh_available"] is False
    assert info["branch"] == "feature"
    assert info["base_ref"] is None


def test_github_changes_lists_pr_files(tmp_path: Path, monkeypatch) -> None:
    """``github_changes`` delegates to the gh-backed PR file list."""
    from omnigent.runner import github_resource

    _git_branch_repo(tmp_path)

    def fake_gh(argv, *, cwd, token=None):
        if tuple(argv[:2]) == ("pr", "view"):
            return (0, '{"number": 3}', "")
        if tuple(argv[:1]) == ("api",):
            return (
                0,
                '[{"filename": "app.txt", "status": "modified", "additions": 1, "deletions": 1}]',
                "",
            )
        return (1, "", "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    reader = WorkspaceReader(tmp_path)

    result = reader.github_changes()

    paths = {entry["path"]: entry["status"] for entry in result["data"]}
    assert paths.get("app.txt") == "modified"


def test_github_file_diff_returns_before_after(tmp_path: Path) -> None:
    """``github_file_diff`` returns base vs HEAD content for a file (git show)."""
    _git_branch_repo(tmp_path)
    reader = WorkspaceReader(tmp_path)

    diff = reader.github_file_diff("main", "app.txt")

    assert diff["before"] == "base\n"
    assert diff["after"] == "changed\n"


def test_github_pr_diff_returns_whole_patch(tmp_path: Path, monkeypatch) -> None:
    """``github_pr_diff`` resolves the PR number, then delegates to ``gh pr diff <n>``."""
    from omnigent.runner import github_resource

    _git_branch_repo(tmp_path)

    def fake_gh(argv, *, cwd, token=None):
        if tuple(argv[:2]) == ("pr", "view"):
            return (0, '{"number": 3}', "")
        if tuple(argv[:2]) == ("pr", "diff"):
            return (0, "diff --git a/app.txt b/app.txt\n+changed\n", "")
        return (1, "", "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    reader = WorkspaceReader(tmp_path)

    result = reader.github_pr_diff()

    assert "diff --git a/app.txt b/app.txt" in result["patch"]
    assert "+changed" in result["patch"]


def test_search_finds_tracked_files_past_the_scan_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors the runner: tracked files come from git's index whatever the walk
    budget, and untracked ones from the latest ``git status`` once one has run,
    so a host-served search on a huge repo agrees with the runner's."""
    _git_repo(tmp_path)
    env = _git_env()
    many = tmp_path / "aaa"
    many.mkdir()
    for i in range(60):
        (many / f"f{i:02d}.txt").write_text("x")
    (tmp_path / "zzz").mkdir()
    (tmp_path / "zzz" / "target.jsonnet").write_text("y")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", "more"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    (tmp_path / "zzz" / "scratch.txt").write_text("untracked")
    monkeypatch.setattr("omnigent.workspace_fs._SEARCH_SCAN_BUDGET", 10)
    reader = WorkspaceReader(tmp_path)

    result = reader.search("target")
    assert [e["path"] for e in result["data"]] == ["zzz/target.jsonnet"], result
    # Until a git status has run, untracked coverage is the walk's — which ran
    # out of budget in aaa/.
    assert result["truncated"] is True

    reader.changes("conv")
    result = reader.search("zzz")
    assert [(e["path"], e["type"]) for e in result["data"]] == [
        ("zzz", "directory"),
        ("zzz/scratch.txt", "file"),
        ("zzz/target.jsonnet", "file"),
    ], result
    # The walk still ran (only it can find ignored files) and still ran out of
    # budget in aaa/, so the answer stays flagged as possibly incomplete.
    assert result["truncated"] is True


def test_search_walk_skips_git_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``.git`` sorts first and in a clone holds more entries than the whole
    budget; the walk used to spend all of it there and miss every real file."""
    _git_repo(tmp_path)
    (tmp_path / "zz.txt").write_text("x")  # untracked: only the walk can find it
    monkeypatch.setattr("omnigent.workspace_fs._SEARCH_SCAN_BUDGET", 10)
    reader = WorkspaceReader(tmp_path)

    result = reader.search("zz")

    assert [e["path"] for e in result["data"]] == ["zz.txt"]
    assert result["truncated"] is False


def test_search_still_finds_gitignored_files_after_git_status(tmp_path: Path) -> None:
    """Ignored files are in neither git's index nor ``git status``, so only the
    walk can find them — it must keep running once a status snapshot exists."""
    _git_repo(tmp_path)
    env = _git_env()
    (tmp_path / ".gitignore").write_text("build/\n")
    subprocess.run(
        ["git", "add", ".gitignore"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    subprocess.run(
        ["git", "commit", "-m", "ignore"], cwd=tmp_path, check=True, capture_output=True, env=env
    )
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.log").write_text("ignored")
    reader = WorkspaceReader(tmp_path)

    reader.changes("conv")
    result = reader.search("out.log")

    assert [e["path"] for e in result["data"]] == ["build/out.log"], result
    assert result["truncated"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX filesystem root")
def test_search_from_filesystem_root_keeps_paths_intact(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reader rooted at ``/`` slices result paths off a root that already ends
    in the separator; slicing one more character used to turn ``etc`` into ``tc``."""
    monkeypatch.setattr("omnigent.workspace_fs._SEARCH_SCAN_BUDGET", 60)
    reader = WorkspaceReader(Path("/"))

    result = reader.search("etc")

    paths = [e["path"] for e in result["data"]]
    assert "etc" in paths, paths
    assert all((Path("/") / p).exists() for p in paths), paths


def test_listing_and_reading_never_start_the_change_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starting the registry may write Git config, so only changes, diffs and search start it."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("a")
    started: list[Path] = []
    real = workspace_fs.create_filesystem_registry

    def recording(root: Path) -> object:
        started.append(root)
        return real(root)

    monkeypatch.setattr(workspace_fs, "create_filesystem_registry", recording)
    reader = WorkspaceReader(tmp_path)

    reader.list_directory("", limit=10, after=None)
    reader.read_file_bytes("a.txt")
    assert started == []
    reader.changes("s1")
    reader.changes("s1")
    assert started == [tmp_path.resolve()]


@pytest.fixture
def branch_lookup_repositories(tmp_path: Path) -> tuple[Path, Path, Path]:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    _git_branch_repo(checkout)
    remote = tmp_path / "remote.git"
    other = tmp_path / "other.git"
    for path in (remote, other):
        subprocess.run(["git", "init", "--bare", str(path)], check=True, capture_output=True)
    for path, branches in ((remote, ["main"]), (other, ["main", "feature"])):
        subprocess.run(
            ["git", "push", str(path), *branches],
            cwd=checkout,
            env=_git_env(),
            check=True,
            capture_output=True,
        )
    return checkout, remote, other


def test_branch_lookup_uses_neutral_directory_and_repository_environment(
    branch_lookup_repositories: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, remote, other = branch_lookup_repositories
    subprocess.run(
        ["git", "config", f"url.{other}.insteadOf", str(remote)],
        cwd=checkout,
        check=True,
    )
    monkeypatch.setenv("GIT_DIR", str(checkout / ".git"))
    calls: list[tuple[list[str], dict[str, Any]]] = []
    original_run = subprocess.run

    def run(args, **kwargs):
        calls.append((list(args), kwargs))
        return original_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    result = read_repository_branches(
        checkout.parent, [{"url": str(remote), "path": checkout.name}]
    )

    assert result == {"repositories": [{"url": str(remote), "branch": "feature", "pushed": False}]}
    [(args, options)] = calls
    assert args[1] == "ls-remote"
    assert args[-1] == "refs/heads/feature"
    assert not Path(str(options["cwd"])).is_relative_to(checkout)
    assert "GIT_DIR" not in options["env"]
    assert options["env"]["GIT_ALLOW_PROTOCOL"] == "https:ssh:file"


def test_branch_lookup_reads_linked_worktree_head(
    branch_lookup_repositories: tuple[Path, Path, Path],
) -> None:
    checkout, _, remote = branch_lookup_repositories
    linked = checkout.parent / "linked"
    subprocess.run(["git", "branch", "linked"], cwd=checkout, check=True, env=_git_env())
    subprocess.run(
        ["git", "worktree", "add", str(linked), "linked"],
        cwd=checkout,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    assert read_repository_branches(
        linked.parent, [{"url": str(remote), "path": linked.name}]
    ) == {"repositories": [{"url": str(remote), "branch": "linked", "pushed": False}]}


def test_a_malformed_git_pointer_leaves_other_checkouts_readable(
    branch_lookup_repositories: tuple[Path, Path, Path],
) -> None:
    """A ``gitdir:`` pointer holding a NUL byte is unknown for that checkout only."""
    checkout, remote, _ = branch_lookup_repositories
    malformed = checkout.parent / "malformed"
    malformed.mkdir()
    (malformed / ".git").write_bytes(b"gitdir: ../repo/.git\x00/worktrees/x\n")

    assert read_repository_branches(
        checkout.parent,
        [
            {"url": str(remote), "path": malformed.name},
            {"url": str(remote), "path": checkout.name},
        ],
    ) == {
        "repositories": [
            {"url": str(remote), "branch": None, "pushed": None},
            {"url": str(remote), "branch": "feature", "pushed": False},
        ]
    }


def _reftable_supported() -> bool:
    probe = subprocess.run(
        ["git", "init", "--help"], capture_output=True, text=True, check=False, env=_git_env()
    )
    return probe.returncode == 0 and "ref-format" in probe.stdout


@pytest.mark.skipif(not _reftable_supported(), reason="git lacks the reftable backend")
def test_branch_lookup_reads_a_reftable_head(tmp_path: Path) -> None:
    """A reftable repository's placeholder HEAD resolves to its real branch."""
    env = _git_env()
    checkout = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--ref-format=reftable", "-b", "feature", str(checkout)],
        check=True,
        capture_output=True,
        env=env,
    )
    (checkout / "app.txt").write_text("base\n")
    subprocess.run(["git", "add", "."], cwd=checkout, check=True, env=env)
    subprocess.run(
        ["git", "commit", "-qm", "base"], cwd=checkout, check=True, capture_output=True, env=env
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "linked", str(linked)],
        cwd=checkout,
        check=True,
        capture_output=True,
        env=env,
    )
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(
        ["git", "push", "-q", str(remote), "feature"], cwd=checkout, check=True, env=env
    )
    assert (checkout / ".git" / "HEAD").read_text().strip() == "ref: refs/heads/.invalid"

    assert read_repository_branches(
        tmp_path, [{"url": str(remote), "path": "repo"}, {"url": str(remote), "path": "linked"}]
    ) == {
        "repositories": [
            {"url": str(remote), "branch": "feature", "pushed": True},
            {"url": str(remote), "branch": "linked", "pushed": False},
        ]
    }


@pytest.mark.parametrize("head", ["ref: refs/heads/.invalid\n", "ref: refs/tags/v1\n", ""])
def test_branch_lookup_ignores_unusable_heads(tmp_path: Path, head: str) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text(head)
    assert workspace_fs._checkout_branch(tmp_path) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires a FIFO")
def test_branch_lookup_does_not_block_on_non_regular_head(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    os.mkfifo(git_dir / "HEAD")
    finished = threading.Event()
    results: list[str | None] = []

    def read() -> None:
        results.append(workspace_fs._checkout_branch(tmp_path))
        finished.set()

    threading.Thread(target=read, daemon=True).start()
    assert finished.wait(10)
    assert results == [None]


@pytest.mark.parametrize("view", ["filesystem", "search", "changes"])
def test_upload_staging_hidden(tmp_path: Path, view: str) -> None:
    """Offline reads hide staging from each file discovery path."""
    _git_repo(tmp_path)
    hidden = "model.3mf.omnigent-upload-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.part"
    (tmp_path / hidden).write_bytes(b"partial")
    (tmp_path / "model.3mf").write_bytes(b"visible")
    directory = "folder.omnigent-upload-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.part"
    (tmp_path / directory).mkdir()
    (tmp_path / directory / "visible.txt").write_bytes(b"visible")
    (tmp_path / directory / hidden).write_bytes(b"partial")
    visible = ["notes.part", "x.omnigent-upload-notanid.part", ".x.omnigent-upload-notanid.part"]
    for name in visible:
        (tmp_path / name).write_bytes(b"visible")
    reader = WorkspaceReader(tmp_path)
    if view == "filesystem":
        result = reader.list_or_read("", limit=1000)
    elif view == "search":
        result = reader.search(".")
    else:
        result = reader.changes("session")
    names = {e["name"] for e in result["data"]}
    assert "model.3mf" in names
    assert hidden not in names
    assert set(visible) <= names
    paths = {e["path"] for e in result["data"]}
    assert directory + "/" + hidden not in paths
    if view == "filesystem":
        assert directory in paths
        nested = reader.list_or_read(directory, limit=1000)
        assert {e["name"] for e in nested["data"]} == {"visible.txt"}
    else:
        assert directory + "/visible.txt" in paths
    if view == "search":
        assert directory in paths
