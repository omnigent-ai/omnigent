"""A live effort switch keeps the person's saved Claude effort default."""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import effort_default
from omnigent.harnesses.claude_native.effort_default import (
    EffortDefaultGuard,
    restore_efforts,
    user_settings_path,
)


@pytest.fixture
def private_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the shared switch record out of the real temp dir."""
    root = tmp_path / "tmp"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _settings(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _claude_saves(path: Path, level: str, model: str = "model-a") -> None:
    """What Claude's ``/effort <level>`` does to the user settings file."""
    settings = _settings(path) if path.exists() else {}
    settings["effortLevel"] = level
    settings.setdefault("modelSettings", {}).setdefault(model, {})["effortLevel"] = level
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")


@pytest.mark.parametrize(
    ("before", "after", "levels", "expected"),
    [
        pytest.param(
            {"effortLevel": "xhigh", "theme": "dark"},
            {"effortLevel": "high", "theme": "dark"},
            {"high"},
            {"effortLevel": "xhigh", "theme": "dark"},
            id="top-level-restored",
        ),
        pytest.param(
            {"modelSettings": {"model-a": {"effortLevel": "xhigh", "maxEffortLevel": "max"}}},
            {
                "effortLevel": "high",
                "modelSettings": {
                    "model-a": {"effortLevel": "high", "maxEffortLevel": "max"},
                    "model-b": {"effortLevel": "high"},
                },
            },
            {"high"},
            {"modelSettings": {"model-a": {"effortLevel": "xhigh", "maxEffortLevel": "max"}}},
            id="added-keys-removed-and-other-keys-kept",
        ),
        # The person set another level themselves; that one stays.
        pytest.param(
            {"effortLevel": "xhigh"},
            {"effortLevel": "medium"},
            {"high"},
            {"effortLevel": "medium"},
            id="other-level-kept",
        ),
        pytest.param({}, {"effortLevel": "low"}, {"low"}, {}, id="none-saved-before"),
    ],
)
def test_restore_puts_back_only_the_saved_efforts_a_switch_replaced(
    before, after, levels, expected
):
    original = copy.deepcopy(after)
    changed = restore_efforts(after, effort_default.saved_efforts(before), levels)
    assert after == expected
    assert changed == (expected != original)


def test_settings_path_follows_claude_config_dir():
    assert user_settings_path({"HOME": "/home/user"}) == Path("/home/user/.claude/settings.json")
    assert user_settings_path({"CLAUDE_CONFIG_DIR": "/srv/claude", "HOME": "/home/user"}) == Path(
        "/srv/claude/settings.json"
    )


def test_overlapping_switches_all_restore_the_default_from_before_the_first(
    private_tmp: Path, tmp_path: Path
):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"effortLevel": "xhigh", "model": "model-a"}), encoding="utf-8")
    first, second = EffortDefaultGuard("high", path), EffortDefaultGuard("low", path)
    first.begin()
    _claude_saves(path, "high")
    # The second switch starts before the first one's save was undone.
    second.begin()
    _claude_saves(path, "low")
    assert second.settle() is True
    assert _settings(path) == {"effortLevel": "xhigh", "model": "model-a"}
    first.end()
    second.end()
    # The shared record goes once no switch is pending.
    assert not list(private_tmp.glob("omnigent-*/claude-effort/*.json"))


def test_a_default_the_person_changes_mid_switch_is_the_one_later_restores_keep(
    private_tmp: Path, tmp_path: Path
):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"effortLevel": "medium"}), encoding="utf-8")
    guard = EffortDefaultGuard("high", path)
    guard.begin()
    # The person picks low as their default while the switch to high is pending.
    path.write_text(json.dumps({"effortLevel": "low"}), encoding="utf-8")
    assert guard.settle() is False
    _claude_saves(path, "high")
    assert guard.settle() is True
    assert _settings(path) == {"effortLevel": "low"}
    guard.end()


@pytest.mark.asyncio
async def test_the_watch_undoes_claudes_save_and_then_stops(private_tmp: Path, tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"effortLevel": "xhigh"}, indent=2), encoding="utf-8")
    path.chmod(0o640)
    guard = EffortDefaultGuard("high", path)
    guard.begin()
    watch = asyncio.create_task(guard.watch(watch_seconds=20))
    # The baseline was taken in begin(), so a save before the first poll is caught too.
    _claude_saves(path, "high")
    await asyncio.wait_for(watch, timeout=10)
    assert _settings(path) == {"effortLevel": "xhigh"}
    assert path.stat().st_mode & 0o777 == 0o640
