"""Diff and baseline reads treat the file name as a path, never as git revision syntax."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path

import pytest

from omnigent.inner.os_env import _handle_helper_request
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.runner.git_providers import local_git
from omnigent.runtime.filesystem_registry import GitFilesystemRegistry, GitStatusUnavailable

_SECRET = "content only on the secret branch\n"
_FORGED_NAMES = ["a.txt..secret", "a.txt...secret", "a.txt..secret:s.txt", "a.txt^{}..secret"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=test", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("public\n")
    (repo / "d").mkdir()
    (repo / "d" / "f.txt").write_text("nested\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "public")
    _git(repo, "checkout", "-q", "-b", "secret")
    (repo / "s.txt").write_text(_SECRET)
    _git(repo, "add", "s.txt")
    _git(repo, "commit", "-q", "-m", "secret")
    _git(repo, "checkout", "-q", "main")
    return repo


def _text_run(repo: Path):
    def run(argv: list[str]) -> tuple[int | None, str]:
        result = subprocess.run(["git", *argv], cwd=repo, capture_output=True, text=True)
        return result.returncode, result.stdout

    return run


def _session_runner(
    argv: list[str], cwd: Path, timeout: float
) -> subprocess.CompletedProcess[bytes]:
    """Runs a session's Git read through the sandbox helper, as multi-repository workspaces do."""
    result = _handle_helper_request(
        request={"op": "git", "argv": argv, "cwd": str(cwd), "timeout": timeout},
        cwd=cwd,
        shell_path="/bin/sh",
        sandbox=SandboxPolicy(
            backend_type="none",
            active=False,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=False,
        ),
    )
    if "returncode" not in result:
        raise OSError(str(result))
    return subprocess.CompletedProcess(
        argv,
        result["returncode"],
        base64.b64decode(result["stdout"]),
        base64.b64decode(result["stderr"]),
    )


def test_forged_names_read_nothing_from_other_refs(repo: Path) -> None:
    # The base behavior this guards against: git itself prints the secret branch's diff.
    assert (
        _SECRET.strip()
        in subprocess.run(
            ["git", "show", "HEAD:a.txt..secret"], cwd=repo, capture_output=True, text=True
        ).stdout
    )

    run = _text_run(repo)
    registries = [
        GitFilesystemRegistry(repo.resolve(), repo.resolve()),
        GitFilesystemRegistry(repo.resolve(), repo.resolve(), run_git=_session_runner),
    ]
    for name in _FORGED_NAMES:
        assert local_git.read_file(run, "HEAD", name) is None
        for registry in registries:
            assert registry.get_baseline(name) is None


def test_ordinary_files_still_read(repo: Path) -> None:
    run = _text_run(repo)
    assert local_git.read_file(run, "HEAD", "a.txt") == "public\n"
    assert local_git.read_file(run, "HEAD", "d/f.txt") == "nested\n"
    assert local_git.read_file(run, "secret", "s.txt") == _SECRET
    assert local_git.read_file(run, "HEAD", "missing.txt") is None
    # A directory has no file content.
    assert local_git.read_file(run, "HEAD", "d") is None

    for registry in (
        GitFilesystemRegistry(repo.resolve(), repo.resolve()),
        GitFilesystemRegistry(repo.resolve(), repo.resolve(), run_git=_session_runner),
    ):
        assert registry.get_baseline("a.txt") == "public\n"
        assert registry.get_baseline("d/f.txt") == "nested\n"
        assert registry.get_baseline("new.txt") is None


def test_submodule_entry_has_no_content(repo: Path) -> None:
    # A gitlink has no blob.
    head = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
    _git(repo, "commit", "-q", "-m", "gitlink")
    assert local_git.read_file(_text_run(repo), "HEAD", "sub") is None
    assert GitFilesystemRegistry(repo.resolve(), repo.resolve()).get_baseline("sub") is None
    # Session-backed readers keep reporting a gitlink as unreadable.
    session = GitFilesystemRegistry(repo.resolve(), repo.resolve(), run_git=_session_runner)
    with pytest.raises(GitStatusUnavailable, match="could not read the HEAD baseline"):
        session.get_baseline("sub")


def test_unborn_head_has_no_baseline(tmp_path: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-q")
    assert GitFilesystemRegistry(repo.resolve(), repo.resolve()).get_baseline("a.txt") is None
    session = GitFilesystemRegistry(repo.resolve(), repo.resolve(), run_git=_session_runner)
    assert session.get_baseline("a.txt") is None


def test_helper_reads_a_blob_only_by_object_id(repo: Path) -> None:
    request = {"op": "git", "cwd": str(repo), "timeout": 30}
    policy = SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=False,
    )
    for argv in (
        ["cat-file", "blob", "HEAD:a.txt"],
        ["cat-file", "-p", "HEAD"],
        ["cat-file", "blob", "HEAD"],
    ):
        result = _handle_helper_request(
            request={**request, "argv": argv}, cwd=repo, shell_path="/bin/sh", sandbox=policy
        )
        assert result == {"error": "Invalid Git read request"}


def test_session_reader_still_raises_when_git_fails(repo: Path) -> None:
    def failing(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 128, b"", b"fatal: unable to read tree\n")

    with pytest.raises(GitStatusUnavailable):
        GitFilesystemRegistry(repo.resolve(), repo.resolve(), run_git=failing).get_baseline(
            "a.txt"
        )
