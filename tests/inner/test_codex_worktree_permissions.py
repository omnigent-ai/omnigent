"""Regression coverage for host-approved linked-worktree Git roots."""

from pathlib import Path

import pytest

from omnigent.harnesses.codex_native.worktree_permissions import (
    WORKTREE_REPOSITORY_ENV,
    codex_worktree_args,
)


@pytest.mark.parametrize("mode", ["approved", "unset", "wrong-backlink", "redirected-objects"])
def test_registered_worktree_write_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    repo = tmp_path / "fixture"
    common = repo / ".git"
    gitdir = common / "worktrees" / "worktree-test"
    cwd = tmp_path / "fixture-worktrees" / gitdir.name
    cwd.mkdir(parents=True)
    gitdir.mkdir(parents=True)
    gitfile = cwd / ".git"
    gitfile.write_text(f"gitdir: {gitdir}\n")
    (gitdir / "gitdir").write_text(str(repo / ".git" if mode == "wrong-backlink" else gitfile))
    (gitdir / "commondir").write_text("../..\n")
    for name in ("objects", "refs", "logs"):
        root = common / name
        if name == "objects" and mode == "redirected-objects":
            root.symlink_to(tmp_path, target_is_directory=True)
        else:
            root.mkdir()
    if mode == "unset":
        monkeypatch.delenv(WORKTREE_REPOSITORY_ENV, raising=False)
    else:
        monkeypatch.setenv(WORKTREE_REPOSITORY_ENV, str(repo))

    args = codex_worktree_args(cwd)
    if mode == "approved":
        assert args == tuple(
            item
            for path in (gitdir, common / "objects", common / "refs", common / "logs")
            for item in ("--add-dir", str(path))
        )
    else:
        assert args == ()
