"""Dockerignore rules must exclude nested node_modules across all Dockerfiles."""

from __future__ import annotations

from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _dockerignore_files() -> list[Path]:
    return sorted(
        path
        for path in _ROOT.rglob("*.dockerignore")
        if path.is_file()
        and ".git" not in path.parts
        and ".venv" not in path.parts
        and "node_modules" not in path.parts
    )


def _ignore_patterns(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


@pytest.mark.parametrize(
    "ignore_file", _dockerignore_files(), ids=lambda p: p.relative_to(_ROOT).as_posix()
)
def test_dockerignore_excludes_nested_node_modules(ignore_file: Path) -> None:
    patterns = _ignore_patterns(ignore_file)
    assert "**/node_modules" in patterns or "**/node_modules/" in patterns, (
        f"{ignore_file.relative_to(_ROOT)} must exclude nested node_modules via **/node_modules "
        "(bare node_modules/ only ignores the build context root)"
    )


def test_ubi_dockerignore_matches_server_dockerignore() -> None:
    standard = _ROOT / "deploy/docker/Dockerfile.dockerignore"
    ubi = _ROOT / "deploy/docker/Dockerfile.ubi.dockerignore"
    assert ubi.is_file(), "Dockerfile.ubi needs a sibling Dockerfile.ubi.dockerignore for BuildKit"
    assert _ignore_patterns(ubi) == _ignore_patterns(standard)
