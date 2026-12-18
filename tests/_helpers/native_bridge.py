"""Isolate native bridge roots and create claims whose real owner has finished."""

import importlib
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from omnigent._platform import stable_user_id


@contextmanager
def isolated_subprocess_bridge_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Give bridge children a short private temp root that is removed on exit."""
    parent = Path(tempfile.mkdtemp(prefix="og-b-", dir="/tmp"))
    try:
        user_root = parent / f"omnigent-{stable_user_id()}"
        user_root.mkdir(mode=0o700)
        root = user_root / "claude-native"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("TMPDIR", str(parent))
        yield root
    finally:
        shutil.rmtree(parent)


def write_dead_owner_marker(marker: Path) -> str:
    """Write an exited child's claim at the caller's temporary marker path."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; "
            "from omnigent.native.owner_claim import write_owner_claim; "
            "p = Path(sys.argv[1]); write_owner_claim(p.parent, filename=p.name)",
            str(marker),
        ],
        check=True,
    )
    return marker.read_text(encoding="utf-8")


def isolate_native_bridge_roots(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect every native teardown candidate into the caller's temporary root."""
    for family in (
        "antigravity",
        "claude",
        "codex",
        "cursor",
        "goose",
        "hermes",
        "kimi",
        "kiro",
        "opencode",
        "pi",
        "qwen",
    ):
        module = importlib.import_module(f"omnigent.harnesses.{family}_native.bridge")
        monkeypatch.setattr(module, "_BRIDGE_ROOT", root / f"{family}-native")
