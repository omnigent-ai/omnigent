"""Unit tests for Muse native tmux prompt injection."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from omnigent.harnesses.muse_native import bridge
from omnigent.harnesses.muse_native.bridge import inject_user_message, write_tmux_target

_RULE = "─" * 40


def _pane(*, draft: str = "", transcript: str = "") -> str:
    body = f"{transcript}\n\n" if transcript else ""
    return f"{body}{_RULE}\n❯ {draft}\n{_RULE}\n  echo · project · Auto-review\n"


def test_composer_needle_ignores_submitted_transcript_copy() -> None:
    assert bridge._composer_has_needle(_pane(draft="hello bridge"), "hello bridge") is True
    assert bridge._composer_has_needle(_pane(transcript="❯ hello bridge"), "hello bridge") is False


def _install_fake_tmux(
    monkeypatch: pytest.MonkeyPatch,
    captures: list[str],
) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def fake_run_tmux(
        coords: bridge.MuseTmuxTarget,
        *args: str,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del coords, input_text
        calls.append(args)
        stdout = captures.pop(0) if args[0] == "capture-pane" and captures else ""
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(bridge, "_run_tmux", fake_run_tmux)
    monkeypatch.setattr(bridge, "_INJECT_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(bridge, "_PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr(bridge, "_ENTER_RETRY_INTERVAL_S", 0.0)
    return calls


def test_inject_waits_for_visible_draft_before_enter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = tmp_path / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket=sock, target="muse:0.0")
    empty = _pane()
    draft = _pane(draft="hello bridge")
    calls = _install_fake_tmux(monkeypatch, [empty, draft, _pane()])

    inject_user_message(bridge_dir, content="hello bridge", timeout_s=0.1)

    enter_indexes = [index for index, call in enumerate(calls) if call[0] == "send-keys"]
    capture_indexes = [index for index, call in enumerate(calls) if call[0] == "capture-pane"]
    assert enter_indexes
    assert len(capture_indexes) >= 2
    assert enter_indexes[0] > capture_indexes[1]


def test_inject_retries_enter_only_while_draft_remains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = tmp_path / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket=sock, target="muse:0.0")
    draft = _pane(draft="hello bridge")
    calls = _install_fake_tmux(monkeypatch, [draft, draft, draft, _pane()])

    inject_user_message(bridge_dir, content="hello bridge", timeout_s=0.1)

    enters = [call for call in calls if call[0] == "send-keys" and call[-1] == "Enter"]
    assert len(enters) == 2
