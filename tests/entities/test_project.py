"""Tests for the project entity dataclass."""

from __future__ import annotations

from omnigent.entities.project import Project

# ── Project ───────────────────────────────────────────


def test_project_updated_at_defaults_to_none() -> None:
    """A freshly created project has no update timestamp yet."""
    proj = Project(
        id="b" * 32,
        name="Fresh",
        user_id="alice@example.com",
        created_at=1700000000,
    )
    assert proj.updated_at is None


def test_project_config_defaults_to_empty_dict() -> None:
    """A project with no stored defaults carries an empty config dict.

    Uses the default_factory, so two instances get independent dicts (no shared
    mutable default).
    """
    a = Project(id="d" * 32, name="A", user_id=None, created_at=1)
    b = Project(id="e" * 32, name="B", user_id=None, created_at=1)
    assert a.config == {}
    a.config["host_id"] = "x"
    assert b.config == {}  # not shared across instances
