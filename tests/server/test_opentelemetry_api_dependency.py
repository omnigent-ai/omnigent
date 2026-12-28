"""Compatibility checks for the FastAPI and OpenTelemetry API dependency pair."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

_PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _core_requirement(name: str) -> Requirement:
    dependencies = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    return next(
        requirement for requirement in map(Requirement, dependencies) if requirement.name == name
    )


def test_opentelemetry_api_range_skips_the_keyword_only_get_logger_release() -> None:
    # FastAPI's native telemetry before 0.165.2 calls get_logger positionally,
    # which only opentelemetry-api 1.46.0 rejects.
    specifier = _core_requirement("opentelemetry-api").specifier

    assert not specifier.contains("1.46.0")
    assert specifier.contains("1.45.3")
    assert specifier.contains("1.46.1")
