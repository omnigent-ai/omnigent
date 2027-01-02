"""Unit tests for the genie-native tmux bridge and rollout discovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import omnigent.harnesses.genie_native.bridge as bridge
from tests._helpers.polling import poll_until_async


@pytest.fixture()
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "bridge-root"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", root)
    return root / "session"


def _fake_proc(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# Paths and rollout discovery
# ---------------------------------------------------------------------------


def test_bridge_dir_and_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = bridge.bridge_root() / hashlib.sha256(b"s-1").hexdigest()[:32]
    assert bridge.bridge_dir_for_session_id("s-1") == expected
    monkeypatch.setenv("GENIE_HOME", str(tmp_path / "gh"))
    assert bridge.genie_home() == tmp_path / "gh"
    monkeypatch.delenv("GENIE_HOME")
    assert bridge.genie_home() == Path.home() / ".genie"


def _genie_timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _write_rollout(
    home: Path,
    name: str,
    *,
    session_id: str | None = "uuid-1",
    cwd: str | None = None,
    mtime: float | None = None,
    started_at: float | None = None,
) -> Path:
    path = home / "sessions" / "2026" / "12" / "12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {"type": "session_meta", "payload": {}}
    if session_id is not None:
        record["payload"]["session_id"] = session_id
    if cwd is not None:
        record["payload"]["cwd"] = cwd
    if started_at is not None:
        record["payload"]["timestamp"] = _genie_timestamp(started_at)
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_iter_rollouts_and_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GENIE_HOME", str(tmp_path))
    assert bridge.iter_rollouts() == []

    older = _write_rollout(
        tmp_path, "rollout-1-uuid-1.jsonl", session_id="uuid-1", mtime=time.time() - 100
    )
    newer = _write_rollout(tmp_path, "rollout-2-uuid-2.jsonl", session_id="uuid-2")
    rollouts = bridge.iter_rollouts()
    assert rollouts[0] == newer and rollouts[1] == older

    assert bridge.genie_rollout_for_session("uuid-1") == older
    assert bridge.genie_rollout_for_session("missing") is None
    assert bridge.genie_session_recording_exists("uuid-2") is True
    assert bridge.genie_session_recording_exists("missing") is False


def test_rollout_meta_and_session_id(tmp_path: Path) -> None:
    assert bridge._rollout_meta(tmp_path / "missing.jsonl") is None

    bad = tmp_path / "bad.jsonl"
    bad.write_text("not json\n{}\n")
    assert bridge._rollout_meta(bad) is None

    no_meta = tmp_path / "rollout-x-deadbeef.jsonl"
    no_meta.write_text(json.dumps({"type": "response_item"}) + "\n")
    assert bridge._rollout_meta(no_meta) is None
    # Falls back to the filename suffix.
    assert bridge._rollout_session_id(no_meta) == "deadbeef"

    empty = tmp_path / "rollout-x-.jsonl"
    empty.write_text("")
    assert bridge._rollout_session_id(empty) is None

    rollout = _write_rollout(tmp_path, "rollout-9-uuid-9.jsonl", session_id="uuid-9")
    assert bridge._rollout_session_id(rollout) == "uuid-9"


@pytest.mark.parametrize(
    "subagent_meta",
    [
        {"parent_thread_id": "mine"},
        {"source": {"subagent": {"other": "guardian"}}},
    ],
    ids=["parent-thread", "subagent-source"],
)
def test_discover_new_rollout_skips_subagent_rollouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subagent_meta: dict[str, object]
) -> None:
    """A newer sub-agent rollout in the same workspace must not be mirrored."""
    monkeypatch.setenv("GENIE_HOME", str(tmp_path))
    now = time.time()
    mine = _write_rollout(
        tmp_path, "rollout-1-mine.jsonl", session_id="mine", cwd=str(tmp_path), started_at=now
    )
    guardian = mine.with_name("rollout-2-guardian.jsonl")
    payload = {
        "session_id": "mine",
        "cwd": str(tmp_path),
        "timestamp": _genie_timestamp(now - 1),
        **subagent_meta,
    }
    guardian.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n")
    os.utime(guardian, (now + 5, now + 5))

    assert bridge.find_launch_rollout(tmp_path, launched_at=now - 10) == ("mine", mine)


def test_find_launch_rollout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GENIE_HOME", str(tmp_path))
    launched_at = time.time() - 600
    cwd = str(tmp_path)

    # Finished before the launch, another workspace, and no recorded start.
    _write_rollout(
        tmp_path, "rollout-1-old.jsonl", cwd=cwd, started_at=launched_at, mtime=launched_at - 5
    )
    _write_rollout(tmp_path, "rollout-2-other.jsonl", cwd="/elsewhere", started_at=launched_at + 1)
    _write_rollout(tmp_path, "rollout-3-undated.jsonl", cwd=cwd)
    # An older genie still in use here, and one opened while this launch sat idle.
    _write_rollout(tmp_path, "rollout-4-before.jsonl", cwd=cwd, started_at=launched_at - 30)
    _write_rollout(tmp_path, "rollout-5-later.jsonl", cwd=cwd, started_at=launched_at + 300)
    assert bridge.find_launch_rollout(tmp_path, launched_at=launched_at) is None

    # First turn ten minutes after launch: the file is new, its start is not.
    mine = _write_rollout(
        tmp_path, "rollout-6-mine.jsonl", session_id="mine", cwd=cwd, started_at=launched_at + 2
    )
    assert bridge.find_launch_rollout(tmp_path, launched_at=launched_at) == ("mine", mine)


async def test_discover_new_rollout_waits_for_the_first_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rollout appears only once the user sends a message, however late."""
    monkeypatch.setenv("GENIE_HOME", str(tmp_path))
    launched_at = time.time() - 600
    scans = 0
    scan_once = bridge.find_launch_rollout

    def counting_scan(workspace: Path, *, launched_at: float) -> tuple[str, Path] | None:
        nonlocal scans
        scans += 1
        return scan_once(workspace, launched_at=launched_at)

    monkeypatch.setattr(bridge, "find_launch_rollout", counting_scan)
    discovery = asyncio.create_task(
        bridge.discover_new_rollout(tmp_path, launched_at=launched_at, poll_interval_s=0.01)
    )
    await poll_until_async(lambda: scans >= 3, timeout_s=10)
    assert not discovery.done()

    mine = _write_rollout(
        tmp_path,
        "rollout-1-mine.jsonl",
        session_id="mine",
        cwd=str(tmp_path),
        started_at=launched_at + 1,
    )
    assert await asyncio.wait_for(discovery, timeout=10) == ("mine", mine)


# ---------------------------------------------------------------------------
# Bridge dir security
# ---------------------------------------------------------------------------


def test_secure_bridge_dir_and_spawn_env(bridge_dir: Path) -> None:
    bridge.prepare_bridge_files(bridge_dir)
    assert bridge._is_owner_only(bridge_dir)

    env = bridge.build_genie_native_spawn_env("sess-9")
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
# tmux target advertise/read
# ---------------------------------------------------------------------------


def test_write_and_read_tmux_target(bridge_dir: Path) -> None:
    bridge_dir.mkdir()
    bridge.write_tmux_target(bridge_dir, socket_path=Path("/sock"), tmux_target="gen:0.0", pid=123)
    data = json.loads((bridge_dir / "tmux.json").read_text(encoding="utf-8"))
    assert data["pid"] == 123
    assert bridge.read_tmux_info(bridge_dir) == {
        "socket_path": "/sock",
        "tmux_target": "gen:0.0",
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
    bridge.write_tmux_target(bridge_dir, socket_path=Path("/sock"), tmux_target="gen:0.0")


def test_wait_for_ready_paths(bridge_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge.time, "sleep", lambda s: None)
    assert bridge.wait_for_ready(bridge_dir, timeout_s=0.01) is False

    _advertise(bridge_dir)
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(bridge, "_run_tmux", lambda s, *a: sent.append(a))
    for picker in ("Select a profile", "Choose a Databricks profile"):
        sent.clear()
        panes = iter([picker, "? for shortcuts"])
        monkeypatch.setattr(
            bridge, "_capture_pane", lambda s, t, panes=panes: next(panes, "x ? for shortcuts")
        )
        assert bridge.wait_for_ready(bridge_dir, timeout_s=0.5) is True
        assert sent == [("send-keys", "-t", "gen:0.0", "Enter")]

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
    assert sent[-1] == ("send-keys", "-t", "gen:0.0", "Enter")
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
        ("send-keys", "-t", "gen:0.0", "Escape"),
        ("kill-session", "-t", "gen:0.0"),
    ]


def test_capture_genie_pane(bridge_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert bridge.capture_genie_pane(bridge_dir) is None
    _advertise(bridge_dir)
    monkeypatch.setattr(bridge, "_session_alive", lambda s, t: False)
    assert bridge.capture_genie_pane(bridge_dir) is None
    monkeypatch.setattr(bridge, "_session_alive", lambda s, t: True)
    monkeypatch.setattr(bridge, "_capture_pane", lambda s, t: "pane!")
    assert bridge.capture_genie_pane(bridge_dir) == "pane!"


def test_send_genie_pane_keys(bridge_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bridge_dir.mkdir()
    with pytest.raises(RuntimeError, match="not advertised"):
        bridge.send_genie_pane_keys(bridge_dir, "Down")
    _advertise(bridge_dir)
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(bridge, "_run_tmux", lambda s, *a: sent.append(a))
    bridge.send_genie_pane_keys(bridge_dir, "Down", "Enter")
    assert sent == [("send-keys", "-t", "gen:0.0", "Down", "Enter")]
