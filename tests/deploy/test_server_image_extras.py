"""The server images install the optional extras their routes import."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_DOCKER_DIR = Path(__file__).resolve().parents[2] / "deploy/docker"
_STAGE = re.compile(r"^FROM\s+\S+\s+AS\s+(\S+)$", re.MULTILINE)
_EXTRAS_INSTALL = re.compile(r"^RUN uv pip install .*-e '\.\[([\w,-]+)\]'", re.MULTILINE)


def _installed_extras(dockerfile: str, stage: str) -> set[str]:
    _, *parts = _STAGE.split(dockerfile)
    bodies = dict(zip(parts[::2], parts[1::2], strict=True))
    return {
        extra for group in _EXTRAS_INSTALL.findall(bodies[stage]) for extra in group.split(",")
    }


@pytest.mark.parametrize("name", ["Dockerfile", "Dockerfile.ubi"])
def test_only_the_server_image_installs_the_workspace_api(name: str) -> None:
    """The workspace route needs the extra; a host with it always opens its local socket."""
    dockerfile = (_DOCKER_DIR / name).read_text()
    assert _installed_extras(dockerfile, "server-builder") >= {"postgres", "workspace-api"}
    # The host image copies its environment from this shared stage.
    assert "workspace-api" not in _installed_extras(dockerfile, "builder")
