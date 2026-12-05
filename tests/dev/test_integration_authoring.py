"""Authoring rules for tests/integration that used to live only in prose."""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2] / "tests" / "integration"


def test_integration_journeys_are_not_marked_flaky() -> None:
    """CI caps these journeys with a timeout. A flaky marker hides a real failure."""
    for path in sorted(_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        assert "pytest.mark.flaky" not in source, path
        assert "pytest.mark.llm_flaky" not in source, path
        assert "@llm_flaky" not in source, path
