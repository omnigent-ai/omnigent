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


def test_read_tmux_target_rejects_malformed(tmp_path: Path) -> None:
    from omnigent.harnesses.muse_native.bridge import read_tmux_target, tmux_target_path

    target = tmux_target_path(tmp_path)
    assert read_tmux_target(tmp_path) is None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("not json", encoding="utf-8")
    assert read_tmux_target(tmp_path) is None
    target.write_text('["list"]', encoding="utf-8")
    assert read_tmux_target(tmp_path) is None
    target.write_text('{"socket": "", "target": "muse:0.0"}', encoding="utf-8")
    assert read_tmux_target(tmp_path) is None
    target.write_text('{"socket": "x", "target": 7}', encoding="utf-8")
    assert read_tmux_target(tmp_path) is None


def test_submit_needle_and_composer_edges() -> None:
    assert bridge._submit_needle("x") == ""  # too short to needle
    assert bridge._submit_needle("   ") == ""
    assert bridge._submit_needle("first line\nlast line") == "last line"
    assert bridge._composer_has_needle(_pane(draft="hi"), "") is False
    # Only one rule → no composer region.
    assert bridge._composer_has_needle("─" * 40, "x") is False


def test_inject_fails_without_tmux_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr(bridge, "_INJECT_POLL_INTERVAL_S", 0.0)
    with pytest.raises(RuntimeError, match="not ready"):
        inject_user_message(bridge_dir, content="hello", timeout_s=0.01)
    with pytest.raises(RuntimeError, match="not ready"):
        bridge.inject_interrupt(bridge_dir)


def test_inject_interrupt_sends_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sock = tmp_path / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket=sock, target="muse:0.0")
    calls = _install_fake_tmux(monkeypatch, [])

    bridge.inject_interrupt(bridge_dir)
    assert calls == [("send-keys", "-t", "muse:0.0", "Escape")]

    def failing(
        coords: bridge.MuseTmuxTarget, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="dead")

    monkeypatch.setattr(bridge, "_run_tmux", failing)
    with pytest.raises(RuntimeError, match="Escape failed"):
        bridge.inject_interrupt(bridge_dir)


def test_inject_load_buffer_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sock = tmp_path / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket=sock, target="muse:0.0")

    def fake_run_tmux(
        coords: bridge.MuseTmuxTarget, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        rc = 1 if args[0] == "load-buffer" else 0
        return subprocess.CompletedProcess(args, rc, stdout="", stderr="full")

    monkeypatch.setattr(bridge, "_run_tmux", fake_run_tmux)
    with pytest.raises(RuntimeError, match="load-buffer failed"):
        inject_user_message(bridge_dir, content="hello", timeout_s=0.1)


def test_inject_paste_failure_cleans_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = tmp_path / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket=sock, target="muse:0.0")
    calls: list[tuple[str, ...]] = []

    def fake_run_tmux(
        coords: bridge.MuseTmuxTarget, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        rc = 1 if args[0] == "paste-buffer" else 0
        return subprocess.CompletedProcess(args, rc, stdout="", stderr="denied")

    monkeypatch.setattr(bridge, "_run_tmux", fake_run_tmux)
    with pytest.raises(RuntimeError, match="paste-buffer failed"):
        inject_user_message(bridge_dir, content="hello", timeout_s=0.1)
    assert any(call[0] == "delete-buffer" for call in calls)


def test_verify_submit_times_out_when_draft_sticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = tmp_path / "tmux.sock"
    sock.write_text("", encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket=sock, target="muse:0.0")
    # The draft never leaves the composer → verified-submit gives up.
    draft = _pane(draft="hello bridge")
    calls: list[tuple[str, ...]] = []

    def fake_run_tmux(
        coords: bridge.MuseTmuxTarget, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        stdout = draft if args[0] == "capture-pane" else ""
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(bridge, "_run_tmux", fake_run_tmux)
    monkeypatch.setattr(bridge, "_INJECT_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(bridge, "_PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr(bridge, "_ENTER_RETRY_INTERVAL_S", 0.0)
    monkeypatch.setattr(bridge, "_SUBMIT_VERIFY_TIMEOUT_S", 0.01)
    with pytest.raises(RuntimeError, match="did not accept"):
        inject_user_message(bridge_dir, content="hello bridge", timeout_s=0.1)
    enters = [call for call in calls if call[0] == "send-keys"]
    assert len(enters) >= 2


def test_send_enter_surfaces_tmux_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(
        coords: bridge.MuseTmuxTarget, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="broken")

    monkeypatch.setattr(bridge, "_run_tmux", failing)
    coords = bridge.MuseTmuxTarget(socket=Path("/s"), target="muse:0.0")
    with pytest.raises(RuntimeError, match="Enter failed"):
        bridge._send_enter(coords)


def test_capture_pane_failure_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(
        coords: bridge.MuseTmuxTarget, *args: str, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="x")

    monkeypatch.setattr(bridge, "_run_tmux", failing)
    coords = bridge.MuseTmuxTarget(socket=Path("/s"), target="muse:0.0")
    assert bridge._capture_pane(coords) == ""


def test_run_tmux_invocation_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded["args"] = args
        recorded["kwargs"] = kwargs
        return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("TMUX", "inner")
    coords = bridge.MuseTmuxTarget(socket=Path("/sock"), target="muse:0.0")
    result = bridge._run_tmux(coords, "capture-pane", "-p", input_text="in")
    assert result.stdout == "ok"
    argv = recorded["args"][0]
    assert argv[:2] == ["tmux", "-S"]
    assert recorded["kwargs"]["env"].get("TMUX") is None
    assert bridge._tmux_base_cmd(coords) == ["tmux", "-S", "/sock", "-f", str(Path("/dev/null"))]
