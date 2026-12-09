"""Create qualified bridge claims whose real owner has finished."""

import importlib
import subprocess
import sys
from pathlib import Path

import pytest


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
