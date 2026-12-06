"""Finished-worktree clean-up, against throwaway repositories each test creates."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from omnigent.host.worktree_cleanup import (
    WorktreeCleanupConfig,
    _process_paths,
    clean_worktrees,
    load_cleanup_config,
)

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}
DAY = 86400.0


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A clone of a throwaway remote, whose `main` is pushed; `link` and `.venv` are ignored."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    main = tmp_path / "main"
    _git(tmp_path, "clone", "-q", str(remote), str(main))
    (main / ".gitignore").write_text("link\n.venv\n")
    _git(main, "add", ".")
    _git(main, "commit", "-q", "-m", "init")
    _git(main, "push", "-q", "origin", "HEAD:main")
    return main


def _worktree(repo: Path, root: Path, name: str) -> Path:
    path = root / name
    _git(repo, "worktree", "add", "-q", "-b", f"ptb/{name}", str(path), "origin/main")
    return path


def test_only_clean_pushed_idle_unused_worktrees_are_removed(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "worktrees"
    root.mkdir()
    outside = tmp_path / "shared-venv"
    outside.mkdir()
    (outside / "keep.txt").write_text("not the worktree's")
    finished = _worktree(repo, root, "finished")
    (finished / "link").symlink_to(outside)
    dirty = _worktree(repo, root, "dirty")
    (dirty / "notes.txt").write_text("work in progress")
    unpushed = _worktree(repo, root, "unpushed")
    (unpushed / "change.txt").write_text("local only")
    _git(unpushed, "add", ".")
    _git(unpushed, "commit", "-q", "-m", "local")
    locked = _worktree(repo, root, "locked")
    _git(repo, "worktree", "lock", str(locked))
    busy = _worktree(repo, root, "busy")
    plain = root / "plain"
    plain.mkdir()
    (plain / "data.txt").write_text("not a worktree")
    gone = _worktree(repo, root, "gone")
    subprocess.run(["rm", "-rf", str(gone)], check=True)
    # One worktree holds the real venv that another links to; that one goes, the holder stays.
    holder = _worktree(repo, root, "venv-holder")
    (holder / ".venv").mkdir()
    (holder / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    user = _worktree(repo, root, "venv-user")
    (user / ".venv").symlink_to(holder / ".venv")
    # The main checkout's venv imports from another worktree through an editable install.
    source = _worktree(repo, root, "editable-source")
    record = repo / ".venv" / "lib" / "python3.12" / "site-packages" / "pkg-1.dist-info"
    record.mkdir(parents=True)
    (repo / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    url = {"url": f"file://{source}", "dir_info": {"editable": True}}
    (record / "direct_url.json").write_text(json.dumps(url))

    # A tracked file newer than the index: a plain `git status` would rewrite the index.
    index = Path(_git(dirty, "rev-parse", "--absolute-git-dir").strip()) / "index"
    os.utime(dirty / ".gitignore", (time.time() + 5, time.time() + 5))
    index_written = index.stat().st_mtime_ns

    config = WorktreeCleanupConfig(roots=(root,), idle_s=3 * DAY)
    # Fresh worktrees count as in use until the idle period passes.
    recent = clean_worktrees(config, now=time.time(), busy=[])
    assert recent.removed == []
    result = clean_worktrees(config, now=time.time() + 4 * DAY, busy=[busy / "src"])

    assert result.removed == [str(finished), str(user)]
    assert result.kept == {
        str(busy): "a process is running inside it",
        str(dirty): "uncommitted or untracked changes",
        str(source): f"{repo} links into it",
        str(holder): f"{user} links into it",
        str(locked): "locked",
        str(plain): "not a linked worktree",
        str(unpushed): "its commits aren't on any remote branch",
    }
    assert (holder / ".venv" / "pyvenv.cfg").exists()
    assert index.stat().st_mtime_ns == index_written
    assert not finished.exists()
    assert (outside / "keep.txt").read_text() == "not the worktree's"
    assert (plain / "data.txt").exists()
    registered = _git(repo, "worktree", "list", "--porcelain")
    assert str(gone) not in registered and str(finished) not in registered
    assert "ptb/finished" in _git(repo, "branch", "--list", "ptb/finished")
    assert result.pruned_repos == [str(repo)]


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="reads /proc")
def test_a_process_using_a_worktree_from_elsewhere_counts_as_in_use(tmp_path: Path) -> None:
    script = tmp_path / "worktree" / "serve.py"
    script.parent.mkdir()
    script.write_text("import time\ntime.sleep(30)\n")
    process = subprocess.Popen([sys.executable, str(script)], cwd="/")
    try:
        deadline = time.time() + 5
        while script not in _process_paths() and time.time() < deadline:
            time.sleep(0.05)
        assert script in _process_paths()
    finally:
        process.kill()
        process.wait()


@pytest.mark.parametrize(
    "maintenance",
    [
        "worktree_roots: ~/x",
        "worktree_roots: [1]",
        "{worktree_roots: ['/tmp/x'], worktree_idle_days: 0}",
        "{worktree_roots: ['/tmp/x'], worktree_idle_days: true}",
        "{worktree_roots: ['~']}",
        "{worktree_roots: ['/']}",
    ],
)
def test_unusable_settings_turn_clean_up_off(tmp_path: Path, maintenance: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        f"maintenance: {maintenance}\n"
        if "{" in maintenance
        else f"maintenance:\n  {maintenance}\n"
    )
    assert load_cleanup_config(path) is None


def test_settings_are_read(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    assert load_cleanup_config(path) is None
    path.write_text("host: {name: dev-box}\n")
    assert load_cleanup_config(path) is None
    path.write_text(f"maintenance:\n  worktree_roots: ['{tmp_path}']\n  worktree_idle_days: 2\n")
    assert load_cleanup_config(path) == WorktreeCleanupConfig(
        roots=(tmp_path.resolve(),), idle_s=2 * DAY
    )
