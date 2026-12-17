"""Tests for read-only Git registry startup."""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest

from omnigent.runtime import filesystem_registry
from omnigent.runtime.filesystem_registry import GitFilesystemRegistry, create_filesystem_registry


def _start_and_settle(registry: GitFilesystemRegistry) -> None:
    # start() may hand work to background threads; wait so their effects are observable.
    before = set(threading.enumerate())
    registry.start()
    for thread in set(threading.enumerate()) - before:
        thread.join(timeout=60)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A machine's global config (e.g. core.untrackedCache) makes git rewrite the
    # repository config; isolate these runs so only the registry's own writes show.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = (tmp_path / "ws").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("a\n")
    return root


def test_start_does_not_run_git(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    real_run = subprocess.run

    def recording_run(cmd, *args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(filesystem_registry.subprocess, "run", recording_run)
    registry = create_filesystem_registry(workspace)
    assert isinstance(registry, GitFilesystemRegistry)

    _start_and_settle(registry)
    _start_and_settle(registry)

    assert calls == []


def test_start_preserves_external_git_config(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "owner-gitconfig"
    outside.write_text("[user]\n\tname = owner\n")
    before = outside.read_bytes()
    config = workspace / ".git" / "config"
    config.unlink()
    os.symlink(outside, config)

    registry = create_filesystem_registry(workspace)
    assert isinstance(registry, GitFilesystemRegistry)
    _start_and_settle(registry)

    assert outside.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["owner-gitconfig", "ws"]


def test_changed_files_still_listed(workspace: Path) -> None:
    registry = create_filesystem_registry(workspace)
    assert isinstance(registry, GitFilesystemRegistry)
    _start_and_settle(registry)
    paths = [record["path"] for record in registry.list_changed_files("conv_test", limit=10)]
    assert "a.txt" in paths
