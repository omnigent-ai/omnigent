"""Live switches preserve the person's saved Claude defaults."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import effort_default
from omnigent.harnesses.claude_native.effort_default import SavedDefaultGuard
from tests._helpers.polling import poll_until_async


@pytest.fixture(autouse=True)
def _private_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(effort_default, "data_dir", lambda: tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["effort", "model", "stale", "malformed", "tick-error", "persistent-error", "counter-reset"],
)
async def test_watch_restores_saved_defaults_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    monkeypatch.setattr(effort_default, "_QUIET_SECONDS", 0)
    path = tmp_path / "settings.json"
    before = {
        "effortLevel": "medium",
        "model": "large",
        "theme": "dark",
        "modelSettings": {"model-a": {"effortLevel": "low", "maxEffortLevel": "max"}},
    }
    path.write_text(json.dumps(before))
    path.chmod(0o640)
    guard = SavedDefaultGuard(
        "provider/model-small" if kind == "model" else "high",
        path,
        kind="model" if kind == "model" else "effort",
        expected_models={"provider/model-small", "small"} if kind == "model" else None,
    )
    guard.begin()
    assert guard._record_path.stat().st_mode & 0o777 == 0o600
    changed = (
        {**before, "model": "small"}
        if kind == "model"
        else {
            **before,
            "effortLevel": "high",
            "modelSettings": {
                "model-a": {"effortLevel": "high", "maxEffortLevel": "max"},
                "model-b": {"effortLevel": "high"},
            },
        }
    )
    path.write_text(json.dumps(changed))
    if kind == "stale":
        record = json.loads(guard._record_path.read_text())
        record["switches"].clear()
        effort_default._atomic_write_user_json(guard._record_path, record)
    if kind == "malformed":
        guard._record_path.write_text('{"baseline":42,"switches":{}}')
    failures = 0
    if kind in ("tick-error", "persistent-error", "counter-reset"):
        settle = guard.settle

        def fail_tick() -> bool:
            nonlocal failures
            failures += 1
            if kind == "counter-reset":
                if failures in (16, 32):
                    return False
                if failures == 34:
                    return settle()
            if kind == "tick-error":
                monkeypatch.setattr(guard, "settle", settle)
            raise RecursionError("nested settings JSON")

        monkeypatch.setattr(guard, "settle", fail_tick)
        monkeypatch.setattr(effort_default, "_POLL_SECONDS", 0.01)
    await asyncio.wait_for(guard.watch(), timeout=5)
    assert json.loads(path.read_text()) == (
        changed if kind in ("stale", "malformed", "persistent-error") else before
    )
    if kind == "malformed":
        assert caplog.text.count("Ignoring malformed Claude default guard record") == 1
    if kind == "persistent-error":
        assert failures == 30
        assert sum(record.exc_info is not None for record in caplog.records) == 1
        assert "after 30 consecutive failures" in caplog.text
        assert "the person's default wasn't restored" in caplog.text
    if kind == "counter-reset":
        assert failures == 34
        assert sum(record.exc_info is not None for record in caplog.records) == 3
    assert path.stat().st_mode & 0o777 == 0o640
    assert not list(tmp_path.glob("claude-defaults/*.json"))


def test_persons_new_default_is_kept_by_later_restores(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"effortLevel": "medium"}')
    guard = SavedDefaultGuard("high", path)
    guard.begin()
    path.write_text('{"effortLevel": "low", "model": "small"}')
    assert guard.settle() is False
    path.write_text('{"effortLevel": "high", "model": "small"}')
    assert guard.settle() is True
    assert json.loads(path.read_text()) == {"effortLevel": "low", "model": "small"}
    guard.end()


@pytest.mark.parametrize("first_state", ["pending", "missing", "restored"])
def test_overlapping_switches_share_the_original_default(tmp_path: Path, first_state: str) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"effortLevel": "medium"}')
    first, second = SavedDefaultGuard("high", path), SavedDefaultGuard("low", path)
    first.begin()
    if first_state == "missing":
        baseline = first._record_path.read_bytes()
        path.unlink()
        assert first.settle() is False
        assert first._record_path.read_bytes() == baseline
    path.write_text('{"effortLevel": "high"}')
    if first_state == "restored":
        assert first.settle() is True
    second.begin()
    second.take_over(first)
    first.end()
    assert (first._id in second._pending_ids) == (first_state != "restored")
    assert second.settle() is (first_state != "restored")
    assert json.loads(path.read_text()) == {"effortLevel": "medium"}
    path.write_text('{"effortLevel": "low"}')
    assert second.settle() is True
    assert json.loads(path.read_text()) == {"effortLevel": "medium"}
    second.end()
    assert not list(tmp_path.glob("claude-defaults/*.json"))


@pytest.mark.asyncio
async def test_takeover_waits_for_a_delayed_switch_after_restoring_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(effort_default, "_POLL_SECONDS", 0.01)
    path = tmp_path / "settings.json"
    path.write_text('{"effortLevel": "medium"}')
    first, second = SavedDefaultGuard("high", path), SavedDefaultGuard("low", path)
    first.begin()
    second.begin()
    second.take_over(first)
    first.end()
    path.write_text('{"effortLevel": "low"}')
    watch = asyncio.create_task(second.watch())
    try:
        await poll_until_async(lambda: json.loads(path.read_text())["effortLevel"] == "medium")
        # The older command remains queued beyond the previous any-restore quiet window.
        await asyncio.sleep(3.1)
        assert not watch.done()
        path.write_text('{"effortLevel": "high"}')
        await asyncio.wait_for(asyncio.shield(watch), timeout=5)
        assert json.loads(path.read_text()) == {"effortLevel": "medium"}
        assert not second._record_path.exists()
    finally:
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("persisted", ["claude-sonnet-4-6[1m]", "sonnet"])
async def test_model_switch_keeps_an_unrelated_edit_until_the_expected_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persisted: str
) -> None:
    monkeypatch.setattr(effort_default, "_POLL_SECONDS", 0.01)
    path = tmp_path / "settings.json"
    path.write_text('{"model":"opus"}')
    guard = SavedDefaultGuard(
        "sonnet[1m]",
        path,
        kind="model",
        expected_models={"sonnet[1m]", "claude-sonnet-4-6[1m]"},
        unmarked_models={"sonnet", "claude-sonnet-4-6"},
    )
    guard.begin()
    path.write_text('{"model":"haiku"}')
    watch = asyncio.create_task(guard.watch())
    delayed_write = asyncio.get_running_loop().call_later(
        3.1, path.write_text, json.dumps({"model": persisted})
    )
    try:
        await poll_until_async(
            lambda: not guard._pending_ids and json.loads(path.read_text()) == {"model": "haiku"},
            timeout_s=5,
        )
        assert not watch.done()
        await asyncio.wait_for(asyncio.shield(watch), timeout=5)
        assert json.loads(path.read_text()) == {"model": "haiku"}
        assert not guard._record_path.exists()
    finally:
        delayed_write.cancel()
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)


@pytest.mark.parametrize("unsafe", ["mode", "owner", "mode-after-open"])
def test_record_is_checked_again_before_restoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe: str
) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"effortLevel": "medium"}')
    guard = SavedDefaultGuard("high", path)
    guard.begin()
    path.write_text('{"effortLevel": "high"}')
    if unsafe == "owner":
        other_uid = os.getuid() + 1
        monkeypatch.setattr(effort_default.os, "getuid", lambda: other_uid)
    else:
        guard._record_path.chmod(0o644)
        if unsafe == "mode-after-open":
            original_open = os.open
            contents = guard._record_path.read_bytes()

            def swapped_open(
                target: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
            ) -> int:
                descriptor = original_open(target, flags, mode, dir_fd=dir_fd)
                if target in (guard._record_path, str(guard._record_path)):
                    guard._record_path.unlink()
                    guard._record_path.write_bytes(contents)
                    guard._record_path.chmod(0o600)
                return descriptor

            monkeypatch.setattr(effort_default.os, "open", swapped_open)
    with pytest.raises(PermissionError):
        guard.settle()
    assert json.loads(path.read_text()) == {"effortLevel": "high"}
    if unsafe == "mode-after-open":
        assert guard._record_path.stat().st_mode & 0o777 == 0o600


def test_switch_expires_after_twenty_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = 1000.0
    monkeypatch.setattr(effort_default.time, "time", lambda: clock)
    path = tmp_path / "settings.json"
    path.write_text('{"effortLevel": "medium"}')
    guard = SavedDefaultGuard("high", path)
    guard.begin()
    path.write_text('{"effortLevel": "high"}')
    clock += 20 * 60
    assert guard.settle() is False
    assert json.loads(path.read_text()) == {"effortLevel": "high"}
    guard.end()
