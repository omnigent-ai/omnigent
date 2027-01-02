"""Tests for the built-in onboarding agent spec and skills."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from omnigent.spec.parser import parse
from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR, framework_skill_names

_REPO_ROOT = Path(__file__).resolve().parents[2]


def onboarding_agent_dir() -> Path:
    """
    Return the path to the built-in onboarding agent directory.

    :returns: Absolute path to ``omnigent/onboarding/agent/``.
    """
    return Path(__file__).parent.parent.parent / "omnigent" / "onboarding" / "agent"


def test_onboarding_agent_parses_successfully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The onboarding agent config.yaml must parse without errors."""
    monkeypatch.setenv("AP_ONBOARDING_MODEL", "anthropic/claude-sonnet-4-20250514")
    monkeypatch.setenv("AP_ONBOARDING_API_KEY", "sk-test")
    spec = parse(onboarding_agent_dir())
    assert spec.name == "onboarding-buddy"


def test_onboarding_agent_has_expected_skills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The onboarding agent must have all three designed skills."""
    monkeypatch.setenv("AP_ONBOARDING_MODEL", "test/model")
    monkeypatch.setenv("AP_ONBOARDING_API_KEY", "test")
    spec = parse(onboarding_agent_dir())
    skill_names = sorted(s.name for s in spec.skills)
    # These are the three skills defined in the design doc, in sorted order.
    assert skill_names == [
        "build-omnigent",
        "detect-framework",
        "omnigent-knowledge",
    ], f"Expected exactly the three designed skills, got {skill_names}."


def test_onboarding_agent_has_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The onboarding agent must load its AGENTS.md instructions."""
    monkeypatch.setenv("AP_ONBOARDING_MODEL", "test/model")
    monkeypatch.setenv("AP_ONBOARDING_API_KEY", "test")
    spec = parse(onboarding_agent_dir())
    # Instructions should mention the onboarding purpose.
    assert "onboarding" in spec.instructions.lower(), (
        "AGENTS.md should mention 'onboarding' in its instructions."
    )


def test_onboarding_agent_skills_have_descriptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every skill must have a non-empty description."""
    monkeypatch.setenv("AP_ONBOARDING_MODEL", "test/model")
    monkeypatch.setenv("AP_ONBOARDING_API_KEY", "test")
    spec = parse(onboarding_agent_dir())
    for skill in spec.skills:
        assert skill.description, f"Skill {skill.name!r} has empty description."


def test_onboarding_agent_skills_have_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every skill must have non-trivial content (> 100 chars)."""
    monkeypatch.setenv("AP_ONBOARDING_MODEL", "test/model")
    monkeypatch.setenv("AP_ONBOARDING_API_KEY", "test")
    spec = parse(onboarding_agent_dir())
    for skill in spec.skills:
        # 100 chars is the minimum for a meaningful skill body;
        # shorter means the skill is likely a stub.
        assert len(skill.content) > 100, (
            f"Skill {skill.name!r} content is too short "
            f"({len(skill.content)} chars). Skills should have "
            f"detailed instructions."
        )


def _package_data_files(package_dir: Path) -> set[Path]:
    """
    Return the non-Python files ``pyproject.toml`` package-data ships from a package.

    :param package_dir: Directory of a package under ``omnigent/``.
    :returns: Absolute paths matched by that package's package-data globs.
    """
    setuptools = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]
    package = ".".join(package_dir.relative_to(_REPO_ROOT).parts)
    patterns = setuptools["package-data"].get(package, [])
    return {path for pattern in patterns for path in package_dir.glob(pattern) if path.is_file()}


def _owning_package_dir(path: Path) -> Path:
    """
    Return the nearest directory above ``path`` that is a Python package.

    :param path: A file inside the ``omnigent`` source tree.
    :returns: The closest ancestor directory holding an ``__init__.py``.
    """
    return next(parent for parent in path.parents if (parent / "__init__.py").is_file())


def test_injected_skill_sources_ship_in_the_package() -> None:
    """Every skill the runner links into agent bundles is declared as package data."""
    sources = [onboarding_agent_dir() / "skills" / "build-omnigent"]
    sources += [FRAMEWORK_SKILLS_DIR / name for name in framework_skill_names()]
    unshipped = [
        str(path.relative_to(_REPO_ROOT))
        for source in sources
        for path in source.rglob("*")
        if path.is_file()
        and path.suffix != ".py"
        and "__pycache__" not in path.parts
        and path not in _package_data_files(_owning_package_dir(path))
    ]
    assert all(source.is_dir() for source in sources)
    assert unshipped == []
