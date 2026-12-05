"""Structural checks for a repro-agent handoff object.

The repro agent's instructions describe this shape in prose. This module is the
part a program can check: required keys, the verdict and surface literals, and
the recording fields. Judgment about whether the evidence is true stays with
the agent.
"""

from __future__ import annotations

VERDICTS = frozenset(
    {
        "reproduced",
        "likely_repro",
        "not_reproduced",
        "already_fixed",
        "needs_more_info",
        "needs_manual_review",
    }
)
SURFACES = frozenset({"web", "terminal", "cli", "desktop", "mobile", "api"})
RECORDING_KINDS = frozenset({"before", "fixed", "after"})
CAPTURE_MODES = frozenset({"playwright_ui", "electron", "vhs_user_command", "screen"})
HANDOFF_KEYS = (
    "bug_url",
    "verdict",
    "facets",
    "test_path",
    "recordings",
    "recording_unavailable_reason",
    "environment_fidelity",
    "missing_information",
    "session_id",
    "journey",
    "evidence",
)
FACET_KEYS = ("symptom", "verdict", "surface", "evidence")
RECORDING_KEYS = ("surface", "kind", "path", "format", "capture_mode", "caption")


def validate_handoff(payload: object) -> list[str]:
    """Return structural problems in a repro handoff. Empty means it matches."""
    if not isinstance(payload, dict):
        return ["handoff must be a JSON object"]
    errors: list[str] = []
    for key in HANDOFF_KEYS:
        if key not in payload:
            errors.append(f"missing {key}")
    if errors:
        return errors
    verdict = payload["verdict"]
    if verdict not in VERDICTS:
        errors.append(f"verdict must be one of {sorted(VERDICTS)}")
    fidelity = payload["environment_fidelity"]
    if fidelity != "real" and not (isinstance(fidelity, str) and fidelity.startswith("stand-in:")):
        errors.append("environment_fidelity must be 'real' or start with 'stand-in:'")
    errors.extend(_missing_information(verdict, payload["missing_information"]))
    if not isinstance(payload["test_path"], (str, list)):
        errors.append("test_path must be a string or a list")
    errors.extend(_facets(payload["facets"]))
    errors.extend(_recordings(payload["recordings"]))
    return errors


def _missing_information(verdict: object, value: object) -> list[str]:
    if not isinstance(value, list):
        return ["missing_information must be a list"]
    if verdict == "needs_more_info" and not value:
        return ["needs_more_info requires a non-empty missing_information list"]
    if verdict != "needs_more_info" and value:
        return ["missing_information must be empty unless the verdict is needs_more_info"]
    return []


def _facets(value: object) -> list[str]:
    if not isinstance(value, list):
        return ["facets must be a list"]
    errors: list[str] = []
    for index, facet in enumerate(value):
        if not isinstance(facet, dict):
            errors.append(f"facets[{index}] must be an object")
            continue
        for key in FACET_KEYS:
            if key not in facet:
                errors.append(f"facets[{index}] missing {key}")
        if facet.get("verdict") not in VERDICTS:
            errors.append(f"facets[{index}].verdict is not a known literal")
        if facet.get("surface") not in SURFACES:
            errors.append(f"facets[{index}].surface is not a known literal")
        evidence = facet.get("evidence")
        if facet.get("surface") == "mobile" and facet.get("verdict") in {
            "not_reproduced",
            "needs_manual_review",
        }:
            if not isinstance(evidence, str) or not evidence.strip():
                errors.append(f"facets[{index}].evidence must name the engine and device")
    return errors


def _recordings(value: object) -> list[str]:
    if not isinstance(value, list):
        return ["recordings must be a list"]
    errors: list[str] = []
    for index, recording in enumerate(value):
        if not isinstance(recording, dict):
            errors.append(f"recordings[{index}] must be an object")
            continue
        for key in RECORDING_KEYS:
            if key not in recording:
                errors.append(f"recordings[{index}] missing {key}")
        if recording.get("kind") not in RECORDING_KINDS:
            errors.append(f"recordings[{index}].kind is not a known literal")
        if recording.get("capture_mode") not in CAPTURE_MODES:
            errors.append(f"recordings[{index}].capture_mode is not a known literal")
        if recording.get("surface") not in SURFACES:
            errors.append(f"recordings[{index}].surface is not a known literal")
    return errors
