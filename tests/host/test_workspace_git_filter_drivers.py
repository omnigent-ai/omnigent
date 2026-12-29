"""Workspace Git reads must not run a filter driver, whatever its name or when it was written.

The repository configuration can be written by a collaborator while the workspace is read.
A driver written after the runner listed the drivers, or one under an empty name that the
listing drops, must still never run. Each test selects its driver with an attribute and
asserts that the driver's command, which only records that it ran, left no marker.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from omnigent.host.workspace_git import runner
from omnigent.host.workspace_git.runner import (
    Deadline,
    GitError,
    GitProblem,
    GitRepository,
    parse_behavior_configuration,
    render_repository_format,
)
from omnigent.runtime.filesystem_registry import GitFilesystemRegistry, create_filesystem_registry


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repository(root: Path, attribute: str) -> Path:
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / ".gitattributes").write_text(f"* {attribute}\n")
    (root / "a.txt").write_text("one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    (root / "a.txt").write_text("two\n")
    return root


def _configure(root: Path, name: str, marker: Path) -> None:
    # The driver only records that it ran, then passes the content through.
    _git(root, "config", f"filter.{name}.clean", f"touch '{marker}'; cat")


@pytest.mark.parametrize("arguments", [["diff", "--numstat"], ["status", "--porcelain"]])
def test_driver_written_after_discovery_never_runs(tmp_path: Path, arguments: list[str]) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    marker = tmp_path / "filter-ran"

    async def scenario() -> None:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        # Written after discovery listed the drivers, so only the private directory can stop it.
        _configure(root, "recording", marker)
        output = await repository.run(arguments, deadline=Deadline(30))
        assert b"a.txt" in output

    asyncio.run(scenario())
    assert not marker.exists()


@pytest.mark.parametrize("arguments", [["diff", "--numstat"], ["status", "--porcelain"]])
def test_empty_named_driver_never_runs(tmp_path: Path, arguments: list[str]) -> None:
    root = _repository(tmp_path / "ws", "filter=")
    marker = tmp_path / "filter-ran"
    _configure(root, "", marker)

    async def scenario() -> None:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        output = await repository.run(arguments, deadline=Deadline(30))
        assert b"a.txt" in output

    asyncio.run(scenario())
    assert not marker.exists()


def test_parser_keeps_the_empty_named_driver() -> None:
    # `git config --null --get-regexp` record: the key, a newline, then the value.
    records = b"filter..clean\nsh -c true\0"
    assert parse_behavior_configuration(records).filter_drivers == frozenset({""})


@pytest.mark.parametrize(
    ("attribute", "name"),
    [("filter=recording", "recording"), ("filter=", "")],
)
def test_changed_files_never_run_a_driver_written_after_the_registry(
    tmp_path: Path, attribute: str, name: str
) -> None:
    root = _repository(tmp_path / "ws", attribute)
    marker = tmp_path / "filter-ran"
    registry = create_filesystem_registry(root)
    assert isinstance(registry, GitFilesystemRegistry)
    _configure(root, name, marker)

    records = registry.list_changed_files("conv_test", limit=10)

    assert [record["path"] for record in records] == ["a.txt"]
    assert not marker.exists()


def _diff_after_late_driver(root: Path, marker: Path) -> bytes:
    """``diff --numstat`` once a driver for ``filter=recording`` is written after discovery."""

    async def scenario() -> bytes:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        _configure(root, "recording", marker)
        return await repository.run(["diff", "--numstat"], deadline=Deadline(30))

    return asyncio.run(scenario())


def test_large_attributes_and_config_are_kept(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    marker = tmp_path / "filter-ran"
    # Each over 1 MiB, and valid: attributes for paths that don't exist, and config comments.
    (root / ".git" / "info" / "attributes").write_text("unused-path -text\n" * 70_000)
    with (root / ".git" / "config").open("a") as config:
        config.write("# comment\n" * 120_000)

    assert b"a.txt" in _diff_after_late_driver(root, marker)
    assert not marker.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files whatever their mode")
def test_unreadable_attributes_are_skipped_like_git_does(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    marker = tmp_path / "filter-ran"
    attributes = root / ".git" / "info" / "attributes"
    attributes.write_text("a.txt -diff\n")
    attributes.chmod(0)
    try:
        output = _diff_after_late_driver(root, marker)
    finally:
        attributes.chmod(0o644)

    # Git can't read the file either, so `a.txt` keeps its text diff; no driver runs.
    assert output.split() == [b"1", b"1", b"a.txt"]
    assert not marker.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files whatever their mode")
def test_unreadable_config_is_a_git_error(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    config = root / ".git" / "config"

    async def scenario() -> None:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        config.chmod(0)
        try:
            await repository.run(["status", "--porcelain"], deadline=Deadline(30))
        finally:
            config.chmod(0o644)

    with pytest.raises(GitError) as raised:
        asyncio.run(scenario())
    assert raised.value.problem is GitProblem.PERMISSION_DENIED


def _fail(*_arguments: object, **_options: object) -> None:
    raise OSError(28, "No space left on device")


@pytest.mark.parametrize("stage", ["create", "populate", "clean up"])
def test_temporary_storage_faults_are_git_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    remove = shutil.rmtree

    def remove_only_when_errors_are_ignored(
        path: str, ignore_errors: bool = False, **_options: object
    ) -> None:
        if not ignore_errors:
            _fail()
        remove(path, ignore_errors=True)

    async def scenario() -> None:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        if stage == "create":
            monkeypatch.setattr(tempfile, "mkdtemp", _fail)
        elif stage == "populate":
            monkeypatch.setattr(os, "symlink", _fail)
        else:
            monkeypatch.setattr(shutil, "rmtree", remove_only_when_errors_are_ignored)
        await repository.run(["diff", "--numstat"], deadline=Deadline(30))

    with pytest.raises(GitError) as raised:
        asyncio.run(scenario())
    assert raised.value.problem is GitProblem.FAILED
    if stage == "populate":
        # A directory that couldn't be set up is still removed.
        assert list(temporary.iterdir()) == []


def test_a_directory_that_could_not_be_removed_is_removed_by_the_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    monkeypatch.setattr(runner, "_abandoned_private_commons", {})
    remove = shutil.rmtree
    failures = [1]

    def fail_once(path: str, **options: object) -> None:
        if failures:
            failures.pop()
            _fail()
        remove(path, **options)

    monkeypatch.setattr(shutil, "rmtree", fail_once)

    async def diff() -> None:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        await repository.run(["diff", "--numstat"], deadline=Deadline(30))

    with pytest.raises(GitError):
        asyncio.run(diff())
    assert len(list(temporary.iterdir())) == 1

    # Once the storage fault clears, the next call removes the directory left behind.
    asyncio.run(diff())
    assert list(temporary.iterdir()) == []
    assert runner._abandoned_private_commons == {}


def test_a_persistent_removal_fault_keeps_a_bounded_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    monkeypatch.setattr(runner, "_abandoned_private_commons", {})
    remove = shutil.rmtree
    faulty = [True]
    attempts: list[str] = []

    def remove_unless_faulty(path: str, **options: object) -> None:
        attempts.append(path)
        if faulty[0]:
            _fail()
        remove(path, **options)

    monkeypatch.setattr(shutil, "rmtree", remove_unless_faulty)
    limit = runner._ABANDONED_PRIVATE_COMMON_LIMIT
    retries = runner._ABANDONED_PRIVATE_COMMON_RETRIES

    async def diffs(count: int) -> None:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        for _ in range(count):
            before = len(attempts)
            with pytest.raises(GitError) as raised:
                await repository.run(["diff", "--numstat"], deadline=Deadline(30))
            assert raised.value.problem is GitProblem.FAILED
            # Bounded retries of the backlog, plus at most this call's own directory.
            assert len(attempts) - before <= retries + 1

    asyncio.run(diffs(3 * limit))
    # The backlog stops growing at the limit: once full, calls refuse to create another.
    assert len(runner._abandoned_private_commons) == limit
    assert len(list(temporary.iterdir())) == limit

    # Once the fault clears, later calls drain the backlog a bounded batch at a time.
    faulty[0] = False

    async def diff() -> None:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        await repository.run(["diff", "--numstat"], deadline=Deadline(30))

    for _ in range(-(-limit // retries)):
        asyncio.run(diff())
    assert runner._abandoned_private_commons == {}
    assert list(temporary.iterdir()) == []


def test_packed_refs_written_after_setup_are_seen(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    common = root / ".git"
    assert not (common / "packed-refs").exists()

    with runner._filter_free_common_directory(common, b"") as private:
        # A concurrent `pack-refs` creates packed-refs and prunes the loose refs it packed. Git's
        # ref store finds the common directory from the Git directory, so it still sees them.
        _git(root, "pack-refs", "--all", "--prune")
        resolved = subprocess.run(
            ["git", "--git-dir", str(common), "rev-parse", "--verify", "HEAD"],
            cwd=root,
            env={**os.environ, "GIT_COMMON_DIR": str(private)},
            capture_output=True,
        )

    assert resolved.returncode == 0, resolved.stderr


def test_relative_working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repository(tmp_path / "ws", "filter=recording")
    marker = tmp_path / "filter-ran"
    monkeypatch.chdir(tmp_path)

    assert _diff_after_late_driver(Path("ws"), marker).split() == [b"1", b"1", b"a.txt"]
    assert not marker.exists()


def test_relative_include_resolves_from_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws", "filter=recording")
    (root / "untracked.txt").write_text("new\n")
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    # `../stray.cfg` from the private directory is this file; from `.git` it is absent.
    (temporary / "stray.cfg").write_text("[status]\n\tshowUntrackedFiles = no\n")
    with (root / ".git" / "config").open("a") as config:
        config.write("[include]\n\tpath = ../stray.cfg\n")

    async def scenario() -> bytes:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        return await repository.run(["status", "--porcelain"], deadline=Deadline(30))

    assert b"?? untracked.txt" in asyncio.run(scenario())


def test_repository_format_still_applies(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    _git(root, "init", "-q", "--object-format=sha256")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "a.txt").write_text("one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    (root / "a.txt").write_text("two\n")

    assert _diff_after_late_driver(root, tmp_path / "filter-ran").split() == [
        b"1",
        b"1",
        b"a.txt",
    ]


def test_repository_format_applies_from_a_relative_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The format is read by a Git process that runs in the working tree, not in this directory.
    root = tmp_path / "ws"
    root.mkdir()
    _git(root, "init", "-q", "--object-format=sha256")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "a.txt").write_text("one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    (root / "a.txt").write_text("two\n")
    marker = tmp_path / "filter-ran"
    monkeypatch.chdir(tmp_path)

    assert _diff_after_late_driver(Path("ws"), marker).split() == [b"1", b"1", b"a.txt"]
    assert not marker.exists()


def test_from_process_directory_keeps_the_path_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner._from_process_directory(Path("ws/../ws/.git")) == tmp_path / "ws/../ws/.git"
    assert runner._from_process_directory(tmp_path / "x") == tmp_path / "x"


def test_kill_switch_off_skips_the_private_common_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # OMNIGENT_UNCONTAINED_GIT_READ_HARDENING=0 restores the name-listed overrides alone.
    root = _repository(tmp_path / "ws", "filter=recording")
    monkeypatch.setenv("OMNIGENT_UNCONTAINED_GIT_READ_HARDENING", "0")
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp
    monkeypatch.setattr(
        runner.tempfile, "mkdtemp", lambda *a, **k: created.append("x") or real_mkdtemp(*a, **k)
    )
    commands: list[list[str]] = []
    real_run = runner._run

    async def recording_run(working_directory, arguments, **options):
        commands.append(list(arguments))
        return await real_run(working_directory, arguments, **options)

    monkeypatch.setattr(runner, "_run", recording_run)

    async def scenario() -> bytes:
        repository = await GitRepository.discover(root, Deadline(30))
        assert repository is not None
        assert not repository.private_common
        return await repository.run(["diff", "--numstat"], deadline=Deadline(30))

    assert asyncio.run(scenario()).split() == [b"1", b"1", b"a.txt"]
    assert created == []
    assert not any("--file" in command for command in commands)


def test_kill_switch_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_UNCONTAINED_GIT_READ_HARDENING", raising=False)
    assert runner._private_common_enabled()
    monkeypatch.setenv("OMNIGENT_UNCONTAINED_GIT_READ_HARDENING", " 0 ")
    assert not runner._private_common_enabled()


def test_render_repository_format() -> None:
    records = (
        b"core.repositoryformatversion\n1\0extensions.objectformat\nsha256\0extensions.flag\0"
    )
    assert render_repository_format(records) == (
        b'[core]\n\trepositoryformatversion = "1"\n'
        b'[extensions]\n\tobjectformat = "sha256"\n'
        b"[extensions]\n\tflag\n"
    )
    with pytest.raises(GitError):
        render_repository_format(b"extensions.bad key\nx\0")
