"""Closed-PR cache cleanup keeps open-PR caches and survives lookup failures."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/ci/cleanup-closed-pr-caches.sh"


def _write_fake_gh(tmp_path: Path, body: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text("#!/bin/sh\n" + body)
    gh.chmod(0o755)
    return bindir


def _run(bindir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env={**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"},
        check=False,
        capture_output=True,
        text=True,
    )


def test_cleanup_deletes_closed_pr_caches_and_keeps_open_ones(tmp_path):
    deleted = tmp_path / "deleted"
    bindir = _write_fake_gh(
        tmp_path,
        f"""
if [ "$1" = cache ] && [ "$2" = list ]; then
  printf '11\\trefs/pull/7/merge\\n'
  printf '12\\trefs/pull/8/merge\\n'
  printf '13\\trefs/heads/main\\n'
  printf '14\\trefs/pull/8/head\\n'
  exit 0
fi
if [ "$1" = pr ] && [ "$2" = view ]; then
  if [ "$3" = 7 ]; then echo CLOSED; exit 0; fi
  if [ "$3" = 8 ]; then echo OPEN; exit 0; fi
  echo "unexpected pr $3" >&2
  exit 1
fi
if [ "$1" = cache ] && [ "$2" = delete ]; then
  printf '%s\\n' "$3" >> "{deleted}"
  exit 0
fi
echo "unexpected gh $*" >&2
exit 1
""",
    )
    result = _run(bindir)
    assert result.returncode == 0, result.stderr
    assert deleted.read_text().splitlines() == ["11"]


def test_cleanup_keeps_caches_when_pr_lookup_fails(tmp_path):
    deleted = tmp_path / "deleted"
    bindir = _write_fake_gh(
        tmp_path,
        f"""
if [ "$1" = cache ] && [ "$2" = list ]; then
  printf '21\\trefs/pull/9/merge\\n'
  exit 0
fi
if [ "$1" = pr ] && [ "$2" = view ]; then
  echo "HTTP 502: bad gateway" >&2
  exit 1
fi
if [ "$1" = cache ] && [ "$2" = delete ]; then
  printf '%s\\n' "$3" >> "{deleted}"
  exit 0
fi
exit 1
""",
    )
    result = _run(bindir)
    assert result.returncode == 0, result.stderr
    assert not deleted.exists()
    assert "skipping PR 9" in result.stderr


def test_cleanup_continues_after_one_delete_fails(tmp_path):
    deleted = tmp_path / "deleted"
    bindir = _write_fake_gh(
        tmp_path,
        f"""
if [ "$1" = cache ] && [ "$2" = list ]; then
  printf '31\\trefs/pull/3/merge\\n32\\trefs/pull/3/merge\\n'
  exit 0
fi
if [ "$1" = pr ] && [ "$2" = view ]; then
  echo MERGED
  exit 0
fi
if [ "$1" = cache ] && [ "$2" = delete ]; then
  if [ "$3" = 31 ]; then
    echo "cache already gone" >&2
    exit 1
  fi
  printf '%s\\n' "$3" >> "{deleted}"
  exit 0
fi
exit 1
""",
    )
    result = _run(bindir)
    assert result.returncode == 0, result.stderr
    assert deleted.read_text().splitlines() == ["32"]
    assert "failed to delete cache 31" in result.stderr
