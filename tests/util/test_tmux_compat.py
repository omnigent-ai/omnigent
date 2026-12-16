"""Unit tests for :mod:`omnigent.util.tmux_compat`."""

from __future__ import annotations

import errno
import subprocess
from pathlib import Path

import pytest

from omnigent.util import tmux_compat


def test_tmux_version_caches_by_binary_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verified versions are cached until the tmux binary changes on disk."""
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\necho 'tmux 3.4'\n", encoding="utf-8")
    tmux.chmod(0o755)
    calls = 0
    real_run = subprocess.run

    def _counting_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return real_run(*args, **kwargs)  # type: ignore[arg-type,return-value]

    monkeypatch.setattr(tmux_compat.subprocess, "run", _counting_run)

    assert tmux_compat.tmux_version(str(tmux)) == (3, 4)
    assert tmux_compat.tmux_version(str(tmux)) == (3, 4)
    assert calls == 1

    tmux.write_text("#!/bin/sh\necho 'tmux 3.5a'\n# upgraded\n", encoding="utf-8")
    assert tmux_compat.tmux_version(str(tmux)) == (3, 5)
    assert calls == 2


def test_tmux_version_retries_once_on_transient_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient timeout on the first ``tmux -V`` probe retries once and succeeds."""
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\n", encoding="utf-8")
    tmux.chmod(0o755)
    monkeypatch.setattr(tmux_compat, "_VERSION_RETRY_DELAY_S", 0.0)
    attempts = 0

    def _flaky_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise subprocess.TimeoutExpired(cmd=[str(tmux), "-V"], timeout=10)
        return subprocess.CompletedProcess(
            args=[str(tmux), "-V"], returncode=0, stdout="tmux 3.4\n", stderr=""
        )

    monkeypatch.setattr(tmux_compat.subprocess, "run", _flaky_run)

    assert tmux_compat.tmux_version(str(tmux)) == (3, 4)
    assert attempts == 2


def test_tmux_version_retries_once_on_eagain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient ``EAGAIN`` spawn failure retries once and succeeds."""
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\n", encoding="utf-8")
    tmux.chmod(0o755)
    monkeypatch.setattr(tmux_compat, "_VERSION_RETRY_DELAY_S", 0.0)
    attempts = 0

    def _flaky_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return subprocess.CompletedProcess(
            args=[str(tmux), "-V"], returncode=0, stdout="", stderr="tmux 3.4\n"
        )

    monkeypatch.setattr(tmux_compat.subprocess, "run", _flaky_run)

    assert tmux_compat.tmux_version(str(tmux)) == (3, 4)
    assert attempts == 2
