"""The PR panel's local git reads never fetch, and never run a repository's hooks or fsmonitor."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.runner import github_resource
from omnigent.runner.git_providers import local_git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs a git binary")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _rev_parse(repo: Path, rev: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", rev], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the user's and the system's Git config out of the test."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("OMNIGENT_GIT_READS_ALLOW_FETCH", raising=False)
    for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def planted_repo(isolated_git: Path) -> tuple[Path, Path]:
    """A sparse-index checkout whose tree object is missing, and a promisor remote whose
    upload-pack is a script the repository's own config names.

    :returns: The repository root and the file the planted script writes when git starts it.
    """
    tmp_path = isolated_git
    marker = tmp_path / "upload-pack-ran"
    upload_pack = tmp_path / "upload-pack.sh"
    upload_pack.write_text(f"#!/bin/sh\necho ran > '{marker}'\nexit 1\n")
    upload_pack.chmod(0o755)

    repo = tmp_path / "workspace"
    for directory in ("hidden", "kept"):
        (repo / directory).mkdir(parents=True)
        (repo / directory / "file.txt").write_text(f"{directory}\n")
    _git(repo.parent, "init", "-q", str(repo))
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    _git(repo, "sparse-checkout", "init", "--cone", "--sparse-index")
    _git(repo, "sparse-checkout", "set", "kept")
    tree = _rev_parse(repo, "HEAD:hidden")
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    _git(repo, "config", "core.repositoryformatversion", "1")
    _git(repo, "config", "extensions.partialClone", "origin")
    _git(repo, "config", "remote.origin.url", str(tmp_path / "nowhere"))
    _git(repo, "config", "remote.origin.promisor", "true")
    _git(repo, "config", "remote.origin.uploadpack", str(upload_pack))
    return repo, marker


def test_pr_panel_local_reads_never_start_a_planted_upload_pack(
    planted_repo: tuple[Path, Path],
) -> None:
    repo, marker = planted_repo

    # The tree holding the file is missing; the read fails instead of fetching it.
    with contextlib.suppress(OmnigentError):
        local_git.read_file(github_resource._git_run(str(repo)), "HEAD", "hidden/file.txt")

    assert not marker.exists()


def test_operator_switch_lets_pr_panel_reads_fetch_again(
    planted_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With fetches allowed the same read reaches the planted command, so the fixture is live."""
    repo, marker = planted_repo
    monkeypatch.setenv("OMNIGENT_GIT_READS_ALLOW_FETCH", "1")

    with contextlib.suppress(OmnigentError):
        local_git.read_file(github_resource._git_run(str(repo)), "HEAD", "hidden/file.txt")

    assert marker.exists(), os.listdir(marker.parent)


def test_pr_panel_reads_override_planted_hooks_and_fsmonitor(
    planted_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = planted_repo
    _git(repo, "config", "core.hooksPath", str(repo / "planted-hooks"))
    _git(repo, "config", "core.fsmonitor", str(repo / "planted-fsmonitor"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "omnigent.inherited")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "kept")

    def config(name: str) -> str:
        rc, out, _ = github_resource._git(["config", "--get", name], cwd=str(repo))
        assert rc == 0, name
        return out.strip()

    assert config("core.hooksPath") == "/dev/null"
    assert config("core.fsmonitor") == "false"
    assert config("omnigent.inherited") == "kept"


@pytest.mark.parametrize("tracking", ["absent", "unreadable"])
def test_unknown_base_history_selects_no_pr(
    isolated_git: Path, monkeypatch: pytest.MonkeyPatch, tracking: str
) -> None:
    """A base tracking ref whose commit is missing is unknown history, so no PR is chosen
    for the commit; an absent tracking ref still means the commit is not on the base."""
    repo = isolated_git / "workspace"
    _git(isolated_git, "init", "-q", str(repo))
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
    )
    head = _rev_parse(repo, "HEAD")
    if tracking == "unreadable":
        # A ref naming a commit this clone never fetched: git can't read it.
        refs = repo / ".git" / "refs" / "remotes" / "origin"
        refs.mkdir(parents=True)
        (refs / "main").write_text("d" * 40 + "\n")
    row = {"number": 7, "state": "open", "base": {"ref": "main", "repo": {"full_name": "o/r"}}}
    monkeypatch.setattr(github_resource, "_head_commit_shas", lambda root: [head])
    monkeypatch.setattr(github_resource, "_commit_lookup_repo", lambda root: "o/r")
    monkeypatch.setattr(github_resource, "_commit_lookup_remote", lambda root: "origin")
    monkeypatch.setattr(
        github_resource, "_remotes_by_repo", lambda root, lookup: {"o/r": ["origin"]}
    )
    monkeypatch.setattr(
        github_resource,
        "_gh",
        lambda argv, *, cwd, token=None, timeout=None: (0, json.dumps([row]), ""),
    )

    resolved = github_resource._resolve_pr_via_commit(str(repo))

    assert resolved == (None if tracking == "unreadable" else (7, "o/r"))


def test_unreadable_base_history_is_an_error_not_the_base_tip(isolated_git: Path) -> None:
    """When the merge base can't be computed, the diff base is unknown, not the base tip."""
    repo = isolated_git / "workspace"
    _git(isolated_git, "init", "-q", str(repo))
    commit = ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q"]
    for name in ("one", "two", "three"):
        (repo / name).write_text(name)
        _git(repo, "add", name)
        _git(repo, *commit, "-m", name)
    base = _rev_parse(repo, "HEAD~2")
    middle = _rev_parse(repo, "HEAD~1")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    # The commit between the base and HEAD is missing, as in a partial clone before a fetch.
    (repo / ".git" / "objects" / middle[:2] / middle[2:]).unlink()

    with pytest.raises(OmnigentError, match="history"):
        local_git.resolve_diff_base(github_resource._git_run(str(repo)), "main")
