"""Tests for permission entity dataclasses."""

from __future__ import annotations

from omnigent.entities.permission import ResolvedAccess

# ── ResolvedAccess ────────────────────────────────────


def test_resolved_access_is_frozen() -> None:
    access = ResolvedAccess(is_admin=False, user_grant_level=None, public_grant_level=None)
    try:
        access.is_admin = True  # type: ignore[misc]
        raise AssertionError("Expected FrozenInstanceError")
    except AttributeError:
        pass
