"""The web's template guides quote the server's byte limits from one shared file."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.spaces.constraints import MAX_GUARD_BYTES
from omnigent.spaces.documents import DEFAULT_LIMITS

_LIMITS_FILE = (
    Path(__file__).resolve().parents[2] / "web/src/spaces/templates/spaceServiceLimits.json"
)


def test_the_shared_limits_file_matches_the_server() -> None:
    assert json.loads(_LIMITS_FILE.read_text()) == {
        "documentBytes": DEFAULT_LIMITS.max_document_bytes,
        "guardBytes": MAX_GUARD_BYTES,
    }
