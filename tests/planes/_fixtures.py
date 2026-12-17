"""Frozen request and reply pairs guard compatibility across plane releases."""

import hashlib
import json
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).parent / "fixtures" / "v1"


def fixture_pairs(prefix: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [
        (
            json.loads(file.read_text()),
            json.loads(file.with_name(file.name.replace(".request", ".reply")).read_text()),
        )
        for file in sorted(FIXTURES.glob(f"{prefix}*.request.json"))
    ]


def assert_fixture_hashes(prefix: str, expected: dict[str, str]) -> None:
    assert {
        file.name: hashlib.sha256(file.read_bytes()).hexdigest()
        for file in FIXTURES.glob(f"{prefix}*.json")
    } == expected
