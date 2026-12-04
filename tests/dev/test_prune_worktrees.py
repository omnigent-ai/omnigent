"""The worktree pruner removes only finished worktrees and always keeps their branches."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import dev.prune_worktrees as prune
from tests._helpers.polling import poll_until


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            # A detached auto-maintenance child would sit in the worktree for a moment.
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            "-c",
            "user.name=Example",
            "-c",
            "user.email=dev@example.com",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(cwd: Path, name: str) -> str:
    (cwd / name).write_text(f"{name}\n")
    _git("add", name, cwd=cwd)
    _git("commit", "-q", "-m", name, cwd=cwd)
    return _git("rev-parse", "HEAD", cwd=cwd)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A main checkout whose ``upstream`` branch holds one landed and one rebased change."""
    main = tmp_path / "main"
    main.mkdir()
    _git("init", "-q", "-b", "upstream", cwd=main)
    _commit(main, "base")
    (main / "deps").mkdir()
    worktrees = tmp_path / "worktrees"

    _git("worktree", "add", "-q", "-b", "landed", str(worktrees / "landed"), cwd=main)
    _commit(worktrees / "landed", "landed-change")
    _git("merge", "-q", "--ff-only", "landed", cwd=main)

    _git("worktree", "add", "-q", "-b", "rebased", str(worktrees / "rebased"), cwd=main)
    rebased = _commit(worktrees / "rebased", "rebased-change")
    _commit(main, "other-change")
    # The change lands under a new SHA, as a rebase before landing does.
    _git("cherry-pick", rebased, cwd=main)

    _git("worktree", "add", "-q", "-b", "unique", str(worktrees / "unique"), cwd=main)
    _commit(worktrees / "unique", "unlanded-change")
    _git("worktree", "add", "-q", "-b", "dirty", str(worktrees / "dirty"), cwd=main)
    (worktrees / "dirty" / "notes.txt").write_text("unsaved\n")
    # Ignored in every worktree: a cache a build recreates, and settings nothing recreates.
    (main / ".git" / "info" / "exclude").write_text("__pycache__/\n.env\n")
    _git("worktree", "add", "-q", "-b", "settings", str(worktrees / "settings"), cwd=main)
    (worktrees / "settings" / ".env").write_text("LOCAL_SETTING=1\n")
    (worktrees / "landed" / "__pycache__").mkdir()
    (worktrees / "landed" / "__pycache__" / "module.cpython.pyc").write_bytes(b"")
    # A dependency link into the main checkout doesn't count as a local change.
    (worktrees / "landed" / "node_modules").symlink_to(main / "deps")
    # Some git wrappers leave a helper running in the worktree for a few seconds.
    poll_until(lambda: not _processes_inside(tmp_path), timeout_s=20)
    return main


def _processes_inside(folder: Path) -> bool:
    cwds = prune.process_cwds() or []
    return any(cwd.startswith(f"{folder}/") for cwd in cwds)


def _run(repo: Path, *args: str, capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    code = prune.main(["--repo", str(repo), "--upstream", "upstream", *args])
    lines = capsys.readouterr().out.splitlines()
    assert code == 0, lines
    return {Path(line.split("\t")[0]).name: line.split("\t")[3] for line in lines if "\t" in line}


def test_a_dry_run_lists_landed_and_rebased_worktrees_as_finished(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    verdicts = _run(repo, "--quiet-hours", "0", capsys=capsys)

    assert verdicts["landed"] == "finished"
    assert verdicts["rebased"] == "finished"
    assert verdicts["unique"] == "keep: 1 commits not upstream"
    assert verdicts["dirty"] == "keep: 1 local changes"
    assert verdicts["settings"] == "keep: ignored files .env"
    assert {path.name for path in (repo.parent / "worktrees").iterdir()} == {
        "landed",
        "rebased",
        "unique",
        "dirty",
        "settings",
    }


def test_recent_work_and_a_process_inside_keep_a_worktree(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(repo, capsys=capsys)["landed"] == "keep: HEAD moved within the quiet window"

    if prune.process_cwds() is None:
        pytest.skip("needs /proc to see process working directories")
    sleeper = subprocess.Popen(["sleep", "30"], cwd=repo.parent / "worktrees" / "rebased")
    try:
        verdicts = _run(repo, "--quiet-hours", "0", capsys=capsys)
    finally:
        sleeper.kill()
        sleeper.wait()
    assert verdicts["rebased"] == "keep: a process is working in it"


def test_apply_removes_finished_worktrees_and_keeps_their_branches(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(repo, "--quiet-hours", "0", "--apply", capsys=capsys)

    remaining = {path.name for path in (repo.parent / "worktrees").iterdir()}
    assert remaining == {"unique", "dirty", "settings"}
    branches = _git("branch", "--format=%(refname:short)", cwd=repo).split()
    assert {"landed", "rebased", "unique", "dirty", "settings"} <= set(branches)
    # The dependency link was removed, not followed.
    assert (repo / "deps").is_dir()


def test_protected_and_outside_paths_are_never_listed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    worktrees = repo.parent / "worktrees"
    verdicts = _run(
        repo,
        "--quiet-hours",
        "0",
        "--under",
        str(worktrees),
        "--protect",
        str(worktrees / "landed"),
        capsys=capsys,
    )

    assert set(verdicts) == {"rebased", "unique", "dirty", "settings"}
