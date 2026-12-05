"""The repro handoff example in the agent prompt matches the structural checker."""

from __future__ import annotations

import json
import re
from pathlib import Path

from dev.repro_handoff import validate_handoff

_AGENTS = Path(__file__).resolve().parents[2] / "dev" / "repro-agent" / "AGENTS.md"
_FENCE = re.compile(r"```json\n(.*?)\n```", re.DOTALL)


def _example() -> dict:
    text = _AGENTS.read_text(encoding="utf-8")
    for match in _FENCE.finditer(text):
        if "recording_unavailable_reason" in match.group(1):
            return json.loads(match.group(1))
    raise AssertionError("repro-agent prompt has no handoff example")


def test_prompt_example_satisfies_the_structural_contract() -> None:
    assert validate_handoff(_example()) == []


def test_rejects_unknown_verdict_and_a_mobile_facet_without_evidence() -> None:
    payload = _example()
    payload["verdict"] = "maybe"
    payload["missing_information"] = ["should be empty"]
    payload["facets"] = [
        {
            "symptom": "keyboard",
            "verdict": "needs_manual_review",
            "surface": "mobile",
            "evidence": "",
        }
    ]
    errors = validate_handoff(payload)
    assert any(error.startswith("verdict must be one of") for error in errors)
    assert any("missing_information must be empty" in error for error in errors)
    assert any("engine and device" in error for error in errors)
