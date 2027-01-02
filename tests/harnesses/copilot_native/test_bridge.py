"""Unit tests for the copilot-native tmux bridge."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import omnigent.harnesses.copilot_native.bridge as bridge


@pytest.fixture()
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "bridge-root"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", root)
    return root / "session"


def _fake_proc(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# Paths and session-id derivation
# ---------------------------------------------------------------------------


def test_bridge_dir_and_session_id_derivation() -> None:
    expected = bridge.bridge_root() / hashlib.sha256(b"s-1").hexdigest()[:32]
    assert bridge.bridge_dir_for_session_id("s-1") == expected
    assert bridge.copilot_session_id_for_conversation(
        "conv-1"
    ) == bridge.copilot_session_id_for_conversation("conv-1")
    assert bridge.copilot_session_id_for_conversation("conv-1") != (
        bridge.copilot_session_id_for_conversation("conv-2")
    )


def test_copilot_home_and_state_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "ch"))
    assert bridge.copilot_home() == tmp_path / "ch"
    state = bridge.copilot_session_state_dir("cs-1")
    assert state == tmp_path / "ch" / "session-state" / "cs-1"
    assert bridge.copilot_events_file("cs-1") == state / "events.jsonl"
    assert bridge.copilot_session_recording_exists("cs-1") is False
    state.mkdir(parents=True)
    assert bridge.copilot_session_recording_exists("cs-1") is True

    monkeypatch.delenv("COPILOT_HOME")
    assert bridge.copilot_home() == Path.home() / ".copilot"


# ---------------------------------------------------------------------------
# Bridge dir security
# ---------------------------------------------------------------------------


def test_secure_bridge_dir_and_spawn_env(bridge_dir: Path) -> None:
    bridge.prepare_bridge_files(bridge_dir)
    assert bridge._is_owner_only(bridge_dir)

    env = bridge.build_copilot_native_spawn_env("sess-9")
    expected = bridge.bridge_dir_for_session_id("sess-9")
    assert env == {bridge.BRIDGE_DIR_ENV_VAR: str(expected)}
    assert expected.is_dir()


def test_secure_bridge_dir_creates_owner_only_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fresh-root"
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", root)
    bridge.prepare_bridge_files(root / "session")
    assert bridge._is_owner_only(root)
    assert bridge._is_owner_only(root / "session")


def test_secure_bridge_dir_rejects_group_access(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bridge, "_ensure_dir", lambda path: path.mkdir(parents=True, exist_ok=True)
    )
    bridge_dir.mkdir(parents=True)
    bridge_dir.chmod(0o750)
    with pytest.raises(RuntimeError, match="not owner-only"):
        bridge.prepare_bridge_files(bridge_dir)


# ---------------------------------------------------------------------------
# MCP config files
# ---------------------------------------------------------------------------


def test_mcp_config_files(bridge_dir: Path) -> None:
    bridge.write_mcp_bridge_config(bridge_dir)
    cfg = json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))
    assert cfg["token"]

    # Second call keeps the existing token.
    bridge.write_mcp_bridge_config(bridge_dir)
    assert json.loads((bridge_dir / "bridge.json").read_text())["token"] == cfg["token"]

    entry = bridge.build_mcp_server_entry(bridge_dir, python_executable="/py")
    assert entry["command"] == "/py"
    assert "serve-mcp" in entry["args"]
    assert entry["tools"] == ["*"]

    path = bridge.write_mcp_config(bridge_dir, python_executable="/py")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["mcpServers"]["omnigent"]["command"] == "/py"


# ---------------------------------------------------------------------------
# tmux target advertise/read
# ---------------------------------------------------------------------------


def test_write_and_read_tmux_target(bridge_dir: Path) -> None:
    bridge_dir.mkdir()
    bridge.write_tmux_target(bridge_dir, socket_path=Path("/sock"), tmux_target="cop:0.0", pid=123)
    data = json.loads((bridge_dir / "tmux.json").read_text(encoding="utf-8"))
    assert data["pid"] == 123
    assert bridge.read_tmux_info(bridge_dir) == {
        "socket_path": "/sock",
        "tmux_target": "cop:0.0",
    }


def test_read_tmux_info_edge_cases(bridge_dir: Path) -> None:
    bridge_dir.mkdir()
    assert bridge.read_tmux_info(bridge_dir) is None
    (bridge_dir / "tmux.json").write_text("not json")
    assert bridge.read_tmux_info(bridge_dir) is None
    (bridge_dir / "tmux.json").write_text(json.dumps({"socket_path": "", "tmux_target": "t"}))
    assert bridge.read_tmux_info(bridge_dir) is None


def test_wait_for_tmux_info_timeout(bridge_dir: Path) -> None:
    bridge_dir.mkdir()
    with pytest.raises(RuntimeError, match="not advertised"):
        bridge._wait_for_tmux_info(bridge_dir, timeout_s=0.05)


# ---------------------------------------------------------------------------
# tmux command wrappers
# ---------------------------------------------------------------------------


def test_run_tmux_failure_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bridge.subprocess, "run", lambda *a, **k: _fake_proc(rc=2, stderr="denied")
    )
    with pytest.raises(RuntimeError, match=r"rc=2.*denied"):
        bridge._run_tmux("/s", "send-keys")

    def timeout(*a: Any, **k: Any) -> None:
        raise subprocess.TimeoutExpired(cmd="tmux", timeout=1)

    monkeypatch.setattr(bridge.subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        bridge._run_tmux("/s", "send-keys")


def test_capture_pane_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: _fake_proc(stdout="pane text"))
    assert bridge._capture_pane("/s", "t") == "pane text"
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: _fake_proc(rc=1))
    assert bridge._capture_pane("/s", "t") == ""

    def boom(*a: Any, **k: Any) -> None:
        raise OSError("gone")

    monkeypatch.setattr(bridge.subprocess, "run", boom)
    assert bridge._capture_pane("/s", "t") == ""


def test_paste_payload_bytes_normalization() -> None:
    payload = bridge._paste_payload_bytes("a\r\nb\t\x1bc\r\n")
    assert payload == b"a\x0db\x09c\x0d"


def test_session_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: _fake_proc())
    assert bridge._session_alive("/s", "t") is True
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: _fake_proc(rc=1))
    assert bridge._session_alive("/s", "t") is False

    def boom(*a: Any, **k: Any) -> None:
        raise OSError("gone")

    monkeypatch.setattr(bridge.subprocess, "run", boom)
    assert bridge._session_alive("/s", "t") is False


def test_submit_needle_prefers_last_qualifying_line() -> None:
    assert bridge._submit_needle("ok\nshort\na much longer tail line") == (
        "a much longer tail line"
    )
    assert bridge._submit_needle("abc") == ""
    assert bridge._submit_needle("  pad-me ") == "pad-me"


def test_settle_pane_stable_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge.time, "sleep", lambda s: None)
    monkeypatch.setattr(bridge, "_capture_pane", lambda s, t: "same")
    bridge._settle_pane("/s", "t", timeout_s=0.5)

    snaps = iter(["a", "b", "c"])
    monkeypatch.setattr(bridge, "_capture_pane", lambda s, t: next(snaps, "c"))
    bridge._settle_pane("/s", "t", timeout_s=0.05)


# ---------------------------------------------------------------------------
# Readiness and injection
# ---------------------------------------------------------------------------


def _advertise(bridge_dir: Path) -> None:
    bridge_dir.mkdir(parents=True, exist_ok=True)
    bridge.write_tmux_target(bridge_dir, socket_path=Path("/sock"), tmux_target="cop:0.0")


def test_wait_for_ready_paths(bridge_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge.time, "sleep", lambda s: None)
    # No tmux.json → False rather than raising.
    assert bridge.wait_for_ready(bridge_dir, timeout_s=0.01) is False

    _advertise(bridge_dir)
    sent: list[tuple[str, ...]] = []

    def fake_run(socket: str, *args: str) -> None:
        sent.append(args)

    monkeypatch.setattr(bridge, "_run_tmux", fake_run)
    panes = iter(
        [
            "Do you trust the files in this folder",
            "composer ready / commands",
        ]
    )
    monkeypatch.setattr(bridge, "_capture_pane", lambda s, t: next(panes, "x / commands"))
    assert bridge.wait_for_ready(bridge_dir, timeout_s=0.5) is True
    assert sent == [("send-keys", "-t", "cop:0.0", "Enter")]

    # Composer never appears → False after the deadline.
    monkeypatch.setattr(bridge, "_capture_pane", lambda s, t: "")
    assert bridge.wait_for_ready(bridge_dir, timeout_s=0.01) is False


def test_inject_user_message_full_path(bridge_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _advertise(bridge_dir)
    monkeypatch.setattr(bridge.time, "sleep", lambda s: None)
    monkeypatch.setattr(bridge, "_session_alive", lambda s, t: True)
    monkeypatch.setattr(bridge, "_settle_pane", lambda s, t, timeout_s: None)
    monkeypatch.setattr(bridge, "_capture_pane", lambda s, t: "user typed hello world")
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(bridge, "_run_tmux", lambda s, *a: sent.append(a))

    bridge.inject_user_message(bridge_dir, content="hello world", timeout_s=0.5)
    ops = [a[0] for a in sent]
    assert ops[:2] == ["send-keys", "send-keys"]
    assert "load-buffer" in ops and "paste-buffer" in ops
    assert sent[-1] == ("send-keys", "-t", "cop:0.0", "Enter")
    # The paste temp file is cleaned up.
    assert not list(bridge_dir.glob("paste_*.bin"))


def test_inject_user_message_rejects_empty(bridge_dir: Path) -> None:
    with pytest.raises(RuntimeError, match="non-empty content"):
        bridge.inject_user_message(bridge_dir, content="")


def test_inject_user_message_dead_session(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _advertise(bridge_dir)
    monkeypatch.setattr(bridge, "_session_alive", lambda s, t: False)
    with pytest.raises(RuntimeError, match="no longer running"):
        bridge.inject_user_message(bridge_dir, content="hi", timeout_s=0.5)


def test_inject_user_message_no_target(bridge_dir: Path) -> None:
    bridge_dir.mkdir()
    with pytest.raises(RuntimeError, match="not advertised"):
        bridge.inject_user_message(bridge_dir, content="hi", timeout_s=0.02)


def test_inject_interrupt_and_kill_session(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _advertise(bridge_dir)
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(bridge, "_run_tmux", lambda s, *a: sent.append(a))
    bridge.inject_interrupt(bridge_dir, timeout_s=0.5)
    bridge.kill_session(bridge_dir, timeout_s=0.5)
    assert sent == [
        ("send-keys", "-t", "cop:0.0", "Escape"),
        ("kill-session", "-t", "cop:0.0"),
    ]


def test_capture_copilot_pane(bridge_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert bridge.capture_copilot_pane(bridge_dir) is None
    _advertise(bridge_dir)
    monkeypatch.setattr(bridge, "_session_alive", lambda s, t: False)
    assert bridge.capture_copilot_pane(bridge_dir) is None
    monkeypatch.setattr(bridge, "_session_alive", lambda s, t: True)
    monkeypatch.setattr(bridge, "_capture_pane", lambda s, t: "pane!")
    assert bridge.capture_copilot_pane(bridge_dir) == "pane!"


def test_send_copilot_pane_keys(bridge_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bridge_dir.mkdir()
    with pytest.raises(RuntimeError, match="not advertised"):
        bridge.send_copilot_pane_keys(bridge_dir, "Down")
    _advertise(bridge_dir)
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(bridge, "_run_tmux", lambda s, *a: sent.append(a))
    bridge.send_copilot_pane_keys(bridge_dir, "Down", "Enter")
    assert sent == [("send-keys", "-t", "cop:0.0", "Down", "Enter")]
