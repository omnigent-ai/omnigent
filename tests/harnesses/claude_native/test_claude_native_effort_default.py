"""A live effort or model switch keeps the person's saved Claude defaults."""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import effort_default
from omnigent.harnesses.claude_native.effort_default import (
    SavedDefaultGuard,
    restore_defaults,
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
    changed = restore_defaults(after, effort_default.saved_defaults(before), levels)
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
    first, second = SavedDefaultGuard("high", path), SavedDefaultGuard("low", path)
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
    guard = SavedDefaultGuard("high", path)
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
    guard = SavedDefaultGuard("high", path)
    guard.begin()
    watch = asyncio.create_task(guard.watch(watch_seconds=20))
    # The baseline was taken in begin(), so a save before the first poll is caught too.
    _claude_saves(path, "high")
    await asyncio.wait_for(watch, timeout=10)
    assert _settings(path) == {"effortLevel": "xhigh"}
    assert path.stat().st_mode & 0o777 == 0o640


def test_a_model_switch_restores_the_saved_model_whatever_spelling_claude_saved():
    before = {"model": "provider/model-large[1m]", "effortLevel": "medium"}
    # Claude saves the alias it resolved, not the id that was typed.
    after = {"model": "small", "effortLevel": "medium"}
    baseline = effort_default.saved_defaults(before)
    assert restore_defaults(copy.deepcopy(after), baseline, set()) is False
    restored = copy.deepcopy(after)
    assert restore_defaults(restored, baseline, set(), model_pending=True) is True
    assert restored == before
    # With no model saved before, the save is removed rather than kept.
    fresh = {"model": "small"}
    assert restore_defaults(fresh, {}, set(), model_pending=True) is True
    assert fresh == {}


def test_effort_and_model_switches_share_one_record_and_each_restores_its_own_value(
    private_tmp: Path, tmp_path: Path
):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"effortLevel": "medium", "model": "large"}), encoding="utf-8")
    effort = SavedDefaultGuard("high", path)
    model = SavedDefaultGuard("provider/model-small", path, kind="model")
    effort.begin()
    model.begin()
    path.write_text(json.dumps({"effortLevel": "high", "model": "small"}), encoding="utf-8")
    assert model.settle() is True
    assert _settings(path) == {"effortLevel": "medium", "model": "large"}
    effort.end()
    model.end()
    assert not list(private_tmp.glob("omnigent-*/claude-effort/*.json"))


def test_a_model_the_person_picks_during_an_effort_switch_is_kept(
    private_tmp: Path, tmp_path: Path
):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"effortLevel": "medium", "model": "large"}), encoding="utf-8")
    guard = SavedDefaultGuard("high", path)
    guard.begin()
    path.write_text(json.dumps({"effortLevel": "high", "model": "small"}), encoding="utf-8")
    assert guard.settle() is True
    assert _settings(path) == {"effortLevel": "medium", "model": "small"}
    guard.end()


def test_a_model_switch_joining_an_older_effort_record_takes_the_current_model(
    private_tmp: Path, tmp_path: Path
):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"effortLevel": "medium", "model": "large"}), encoding="utf-8")
    effort = SavedDefaultGuard("high", path)
    effort.begin()
    record_path, _ = effort_default._record_paths(path)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    # An effort switch recorded by an older runner: no kind, no saved model.
    record["baseline"] = [[["effortLevel"], "medium"]]
    record["switches"] = {
        key: {"level": entry["level"], "until": entry["until"]}
        for key, entry in record["switches"].items()
    }
    record_path.write_text(json.dumps(record), encoding="utf-8")
    model = SavedDefaultGuard("provider/model-small", path, kind="model")
    model.begin()
    path.write_text(json.dumps({"effortLevel": "medium", "model": "small"}), encoding="utf-8")
    assert model.settle() is True
    assert _settings(path) == {"effortLevel": "medium", "model": "large"}
    effort.end()
    model.end()
