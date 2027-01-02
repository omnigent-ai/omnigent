"""Tests for the Claude Code ``sessions/<pid>.json`` status reader.

Covers :mod:`omnigent.harnesses.claude_native.status_file` — resolving the status
file for a launched Claude, mapping its interactive status to the runner
vocabulary, and the per-tick poller that turns it into status edges and
falls back to the PTY watcher when the file never appears or vanishes.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native.status_file import (
    IDLE,
    RUNNING,
    WAITING,
    BackgroundHolder,
    SessionStatusPoller,
    find_background_holder,
    read_session_status,
    resolve_status_file,
    session_has_live_process,
    session_pids,
    sessions_dir,
)


def _write_session_file(
    directory: Path,
    *,
    pid: int,
    session_id: str,
    status: str,
    kind: str = "interactive",
    status_updated_at: int = 1785480000000,
    blocked_on: str | None = None,
) -> Path:
    """Write a minimal ``<pid>.json`` matching Claude's schema.

    :param directory: The ``sessions`` directory to write into.
    :param pid: The pid the file is named by.
    :param session_id: The Claude session uuid recorded in the file.
    :param status: The raw status literal, e.g. ``"busy"``.
    :param kind: The session kind, ``"interactive"`` by default.
    :returns: The path written.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{pid}.json"
    previous_mtime = path.stat().st_mtime if path.exists() else None
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "sessionId": session_id,
                "cwd": "/repo",
                "kind": kind,
                "status": status,
                "statusUpdatedAt": status_updated_at,
                "updatedAt": status_updated_at,
                **({"waitingFor": blocked_on} if blocked_on is not None else {}),
            }
        ),
        encoding="utf-8",
    )
    if previous_mtime is not None:
        # Consecutive writes must remain observable on filesystems with coarse mtimes.
        mtime = max(path.stat().st_mtime, previous_mtime + 1)
        os.utime(path, (mtime, mtime))
    return path


def test_sessions_dir_honors_config_dir_env(monkeypatch) -> None:
    """``CLAUDE_CONFIG_DIR`` overrides the ``~/.claude`` default."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/custom/cfg")
    assert sessions_dir() == Path("/custom/cfg/sessions")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert sessions_dir() == Path.home() / ".claude" / "sessions"


def test_resolve_by_pid_with_session_cross_check(tmp_path: Path) -> None:
    """The pid file is used when its ``sessionId`` matches."""
    _write_session_file(tmp_path / "sessions", pid=42, session_id="sid-1", status="busy")
    path = resolve_status_file(pane_pid=42, expected_session_id="sid-1", config_dir=tmp_path)
    assert path is not None and path.name == "42.json"


def test_resolve_pid_mismatch_falls_back_to_scan(tmp_path: Path) -> None:
    """A wrong-pid file is rejected; a fresh sessionId match wins."""
    sessions = tmp_path / "sessions"
    # pid 99 exists but belongs to a different session.
    _write_session_file(sessions, pid=99, session_id="other", status="idle")
    # The real session's file is named by a pid we don't know.
    _write_session_file(sessions, pid=123, session_id="sid-x", status="busy")
    path = resolve_status_file(pane_pid=99, expected_session_id="sid-x", config_dir=tmp_path)
    assert path is not None and path.name == "123.json"


def test_resolve_cross_check_rejects_wrong_session(tmp_path: Path) -> None:
    """A pid file for a different session is not returned."""
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=7, session_id="not-me", status="busy")
    path = resolve_status_file(pane_pid=7, expected_session_id="mine", config_dir=tmp_path)
    assert path is None


def test_resolve_pre_hook_accepts_pid_only(tmp_path: Path) -> None:
    """Before the session id is known, the pid file is accepted as-is."""
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=7, session_id="sid", status="busy")
    path = resolve_status_file(pane_pid=7, expected_session_id=None, config_dir=tmp_path)
    assert path is not None and path.name == "7.json"


def test_resolve_scan_skips_stale_files(tmp_path: Path) -> None:
    """A matching but stale file is skipped by the freshness window."""
    sessions = tmp_path / "sessions"
    stale = _write_session_file(sessions, pid=5, session_id="sid", status="idle")
    old = time.time() - 10_000
    import os

    os.utime(stale, (old, old))
    # pid unknown, so only the scan runs — the stale file is filtered out.
    path = resolve_status_file(pane_pid=None, expected_session_id="sid", config_dir=tmp_path)
    assert path is None


def test_resolve_missing_pid_no_session_returns_none(tmp_path: Path) -> None:
    """No pid file and no session id → nothing to resolve."""
    (tmp_path / "sessions").mkdir()
    path = resolve_status_file(pane_pid=999, expected_session_id=None, config_dir=tmp_path)
    assert path is None


def test_read_status_maps_interactive_vocabulary(tmp_path: Path) -> None:
    """``busy``/``waiting`` → running, ``idle``/``shell`` → idle."""
    sessions = tmp_path / "sessions"
    busy = _write_session_file(sessions, pid=1, session_id="s", status="busy")
    waiting = _write_session_file(sessions, pid=2, session_id="s", status="waiting")
    idle = _write_session_file(sessions, pid=3, session_id="s", status="idle")
    shell = _write_session_file(sessions, pid=4, session_id="s", status="shell")
    assert read_session_status(busy).runner_status == RUNNING
    assert read_session_status(waiting).runner_status == RUNNING
    assert read_session_status(idle).runner_status == IDLE
    # Turn ended, background shell still alive → the agent loop is idle. Mapping
    # this to running would strand the composer queueing messages.
    assert read_session_status(shell).runner_status == IDLE
    # Raw status is preserved for future "needs input" surfacing.
    assert read_session_status(waiting).raw_status == "waiting"
    observed = read_session_status(busy)
    assert observed is not None and observed.updated_at == 1785480000000
    # General metadata writes must not create a native status transition.
    assert replace(observed, updated_at=observed.updated_at + 1) == observed


def test_read_status_unknown_or_missing_is_none(tmp_path: Path) -> None:
    """An unrecognized status or missing file reads as ``None``."""
    sessions = tmp_path / "sessions"
    weird = _write_session_file(sessions, pid=1, session_id="s", status="???")
    assert read_session_status(weird) is None
    assert read_session_status(sessions / "nope.json") is None


class _StubPidGetter:
    """A pane-pid getter whose value can change across ticks."""

    def __init__(self, value: int | None) -> None:
        self.value = value

    def __call__(self) -> int | None:
        return self.value


def test_poller_publishes_edges_only(tmp_path: Path) -> None:
    """The poller fires the callback on transitions, not on every tick."""
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    published: list[str] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: published.append(status),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )

    poller.tick()  # resolves + first read: busy → running
    assert poller.active
    assert published == [RUNNING]

    poller.tick()  # unchanged mtime → no-op
    assert published == [RUNNING]

    # Turn ends: file flips to idle.
    _write_session_file(sessions, pid=1, session_id="s", status="idle")
    poller.tick()
    assert published == [RUNNING, IDLE]


@pytest.mark.parametrize("transition", ["resync", "retire"])
def test_lifecycle_change_during_tick_survives_the_in_flight_read(
    tmp_path: Path, monkeypatch, transition: str
) -> None:
    """Reconnect survives an in-flight read; retirement prevents its publication."""
    path = _write_session_file(tmp_path / "sessions", pid=1, session_id="s", status="busy")
    published: list[str] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: published.append(status),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert published == [RUNNING]

    _write_session_file(
        tmp_path / "sessions",
        pid=1,
        session_id="s",
        status="waiting" if transition == "retire" else "busy",
        blocked_on="input needed" if transition == "retire" else None,
    )
    old_mtime = path.stat().st_mtime
    os.utime(path, (old_mtime + 2, old_mtime + 2))
    entered = threading.Event()
    release = threading.Event()
    original_stat = Path.stat

    def pause_stat(file: Path, *args, **kwargs):
        result = original_stat(file, *args, **kwargs)
        if file == path and threading.current_thread() is worker:
            entered.set()
            assert release.wait(5), "poller did not resume"
        return result

    monkeypatch.setattr(Path, "stat", pause_stat)
    worker = threading.Thread(target=poller.tick)
    worker.start()
    try:
        assert entered.wait(5), "poller did not reach the file read"
        getattr(poller, transition)()
    finally:
        release.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert published == [RUNNING]
    if transition == "retire":
        poller.resync()
        poller.tick()
        assert poller.active is False
        assert poller.blocked_on is None
        assert published == [RUNNING]
        return
    poller.tick()
    assert published == [RUNNING, RUNNING]
    poller.tick()
    assert published == [RUNNING, RUNNING]


def test_poller_reports_idle_tracks_last_read_status(tmp_path: Path) -> None:
    """``reports_idle`` mirrors the last read so backoff waits for a real idle."""
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: None,
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )

    # Nothing read yet: unknown is not idle.
    assert poller.reports_idle is False
    poller.tick()  # busy → running
    assert poller.reports_idle is False
    _write_session_file(sessions, pid=1, session_id="s", status="idle")
    poller.tick()
    assert poller.reports_idle is True
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    poller.tick()
    assert poller.reports_idle is False
    _write_session_file(sessions, pid=1, session_id="s", status="idle")
    poller.tick()
    assert poller.reports_idle is True
    # A vanished file (Claude exited) is no longer authoritative.
    (sessions / "1.json").unlink()
    poller.tick()
    assert poller.reports_idle is False


def test_poller_gives_up_when_file_never_appears(tmp_path: Path) -> None:
    """With no file (old Claude), the poller retires and stays inactive."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    published: list[str] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: published.append(status),
        pane_pid_getter=_StubPidGetter(404),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    # Drive well past the resolve-attempt cap.
    for _ in range(60):
        poller.tick()
    assert not poller.active
    # Retired for good: a file written afterwards is never picked up.
    _write_session_file(sessions, pid=404, session_id="s", status="busy")
    poller.tick()
    assert not poller.active
    assert published == []


def test_poller_waits_for_a_wrapped_claude_to_start(tmp_path: Path) -> None:
    """A wrapper launcher (``wrapper -- <claude args>``) starting Claude late still resolves.

    The pane pid names the wrapper, so only the session-id scan can find the
    file of Claude, its child; that scan needs the id the first hook reports.
    """
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    claude_session = {"id": None}
    statuses: list[str] = []
    background: list[bool] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: statuses.append(status),
        pane_pid_getter=_StubPidGetter(500),
        session_id_getter=lambda: claude_session["id"],
        config_dir=tmp_path,
        on_background=background.append,
    )
    # The wrapper boots for longer than the resolve-attempt cap.
    for _ in range(60):
        poller.tick()
    assert not poller.active

    # Claude starts under the wrapper, ends a turn with a dev server running,
    # and its first hook names the session.
    _write_session_file(sessions, pid=501, session_id="sid", status="shell")
    claude_session["id"] = "sid"
    poller.tick()
    assert poller.active
    assert statuses == [IDLE]
    assert background == [True]


def test_poller_deactivates_when_file_vanishes(tmp_path: Path) -> None:
    """A clean exit unlinks the file; the poller goes inactive so the PTY
    watcher reclaims status and exit detection."""
    sessions = tmp_path / "sessions"
    path = _write_session_file(sessions, pid=1, session_id="s", status="busy")
    published: list[str] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: published.append(status),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert poller.active and published == [RUNNING]

    path.unlink()
    poller.tick()
    assert not poller.active


def test_shell_status_maps_to_idle(tmp_path: Path) -> None:
    """``shell`` is Claude's idle-family value, not a working one.

    The interactive writer substitutes ``shell`` for ``idle`` while a shell is
    attached. Leaving it unmapped made the read unparseable, so the transition
    was dropped and the session kept whatever status it already had.
    """
    path = _write_session_file(tmp_path / "sessions", pid=7, session_id="s", status="shell")
    status = read_session_status(path)
    assert status is not None
    assert status.runner_status == IDLE
    assert status.raw_status == "shell"


def _background_poller(
    tmp_path: Path, statuses: list[str], background: list[bool]
) -> SessionStatusPoller:
    return SessionStatusPoller(
        on_status=lambda status, _reason: statuses.append(status),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
        on_background=background.append,
    )


def test_background_signal_follows_shell_and_idle_only(tmp_path: Path) -> None:
    """``shell`` turns the signal on and ``idle`` off; a turn or dialog leaves it alone.

    The sequence is what Claude writes when a turn starts a background shell,
    the shell's completion triggers a follow-up turn, and that turn ends.
    """
    sessions = tmp_path / "sessions"
    statuses: list[str] = []
    background: list[bool] = []
    poller = _background_poller(tmp_path, statuses, background)
    for status in ("busy", "shell", "waiting", "shell", "busy", "idle"):
        _write_session_file(sessions, pid=1, session_id="s", status=status)
        poller.tick()
    assert background == [True, False]
    assert statuses == [RUNNING, IDLE, RUNNING, IDLE, RUNNING, IDLE]


def test_observe_reports_background_without_status_edges(tmp_path: Path) -> None:
    """While OSC owns status the file contributes only the background signal."""
    sessions = tmp_path / "sessions"
    statuses: list[str] = []
    background: list[bool] = []
    poller = _background_poller(tmp_path, statuses, background)
    _write_session_file(sessions, pid=1, session_id="s", status="shell")
    poller.observe()
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    poller.observe()
    assert background == [True]
    assert statuses == []

    # Handing status back to the file republishes its current value.
    poller.resync()
    poller.tick()
    assert statuses == [RUNNING]


def test_background_signal_is_reasserted_after_resync_and_cleared_on_retire(
    tmp_path: Path,
) -> None:
    """A reconnected server relearns the value; a dead pane clears it."""
    sessions = tmp_path / "sessions"
    statuses: list[str] = []
    background: list[bool] = []
    poller = _background_poller(tmp_path, statuses, background)
    _write_session_file(sessions, pid=1, session_id="s", status="shell")
    poller.observe()
    poller.observe()
    assert background == [True]

    poller.resync()
    poller.observe()
    assert background == [True, True]

    poller.retire()
    assert background == [True, True, False]


def test_unknown_status_clears_dedup_so_next_read_publishes(tmp_path: Path) -> None:
    """An unrecognized literal must not swallow the next real edge.

    The file is an undocumented internal detail whose vocabulary can grow. A
    value we cannot map leaves us blind to that transition, so the dedup
    baseline has to drop — otherwise the next readable status looks like a
    duplicate of a stale one and never publishes.
    """
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    published: list[str] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: published.append(status),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert published == [RUNNING]

    # A literal this version does not know about.
    _write_session_file(sessions, pid=1, session_id="s", status="teleporting")
    poller.tick()
    assert published == [RUNNING]

    # Back to a value we understand — same runner status as before, but our
    # knowledge lapsed in between, so it must publish rather than dedup.
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    poller.tick()
    assert published == [RUNNING, RUNNING]


def test_stale_busy_is_reported_as_written(tmp_path: Path) -> None:
    """A long-standing ``busy`` still reads as running — no freshness window.

    Claude reports ``busy`` while a delegate or background shell works, which
    can outlast the turn that started it, and that is correct: it *is* still
    doing work. The file says what Claude is doing, so we report it as written
    rather than timing it out and second-guessing with a pane diff.
    """
    sessions = tmp_path / "sessions"
    now = 1785480100.0
    _write_session_file(
        sessions,
        pid=1,
        session_id="s",
        status="busy",
        status_updated_at=int((now - 3600) * 1000),
    )
    published: list[str] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: published.append(status),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert published == [RUNNING]
    assert poller.active is True


def test_retire_stops_the_file_owning_status(tmp_path: Path) -> None:
    """A dead pane retires the poller, even with a readable file left behind.

    Claude does not unlink its status file when killed, so the record survives
    holding whatever it last said — here a ``waiting`` that would otherwise
    keep asserting the session is parked mid-turn forever. Pane death is the
    one thing the file cannot report, so the watcher retires the poller and
    the PTY side owns the outcome.
    """
    sessions = tmp_path / "sessions"
    _write_session_file(
        sessions, pid=1, session_id="s", status="waiting", blocked_on="input needed"
    )
    published: list[tuple[str, str | None]] = []
    poller = SessionStatusPoller(
        on_status=lambda status, reason: published.append((status, reason)),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert published == [(RUNNING, "input needed")]
    assert poller.active is True

    poller.retire()
    assert poller.active is False
    assert poller.blocked_on is None

    # The file is still there and still readable; a retired poller reads it no
    # more, so its stale value cannot keep owning the session's status.
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    poller.tick()
    assert published == [(RUNNING, "input needed")]


def test_resync_republishes_an_unchanged_file(tmp_path: Path) -> None:
    """A resync makes the next tick re-assert the file's current value.

    The file is rewritten only when its value *changes*, so a poller mid-turn
    has nothing more to say — which strands the server when the SERVER is what
    restarted and lost its cache. A resync drops the edge/mtime baselines so the
    same value publishes again.
    """
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    published: list[tuple[str, str | None]] = []
    poller = SessionStatusPoller(
        on_status=lambda status, reason: published.append((status, reason)),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert published == [(RUNNING, None)]

    # Unchanged file: normally silent, which is the whole problem.
    poller.tick()
    assert published == [(RUNNING, None)]

    poller.resync()
    poller.tick()
    assert published == [(RUNNING, None), (RUNNING, None)]
    # Still reading the same resolved file — a resync re-asserts a working
    # poller rather than restarting resolution.
    assert poller.active is True


def test_busy_left_by_a_background_agent_reads_waiting(tmp_path: Path) -> None:
    """A busy file reads waiting while a settled turn's background agent works.

    Claude keeps the file ``busy`` for the agent's lifetime without rewriting
    it, so the bridge's mark is rechecked on every tick of an unchanged file.
    """
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    agent_after_turn = [False]
    published: list[tuple[str, str | None]] = []
    poller = SessionStatusPoller(
        on_status=lambda status, reason: published.append((status, reason)),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
        background_agents_after_turn=lambda: agent_after_turn[0],
    )
    poller.tick()
    assert published == [(RUNNING, None)]

    # The turn's Stop lists a running agent; the forwarded idle edge resyncs.
    agent_after_turn[0] = True
    poller.tick()
    poller.resync()
    poller.tick()
    assert published == [(RUNNING, None), (WAITING, None), (WAITING, None)]
    assert poller.holding_background_agents is True

    # A follow-up prompt starts a turn the same busy file now reports.
    agent_after_turn[0] = False
    poller.tick()
    assert published[-1] == (RUNNING, None)
    assert poller.holding_background_agents is False

    # A dialog still needs the user, whatever the agent is doing.
    agent_after_turn[0] = True
    poller.tick()
    _write_session_file(
        sessions, pid=1, session_id="s", status="waiting", blocked_on="permission prompt"
    )
    poller.tick()
    assert published[-2:] == [(WAITING, None), (RUNNING, "permission prompt")]
    assert poller.holding_background_agents is False

    # The agent finishing lets Claude go idle, which ends the wait.
    _write_session_file(sessions, pid=1, session_id="s", status="idle")
    poller.tick()
    assert published[-1] == (IDLE, None)
    assert poller.holding_background_agents is False


def test_resync_does_not_revive_a_retired_poller(tmp_path: Path) -> None:
    """A retired poller stays retired across a reconnect.

    Retirement means the pane's process is gone (or no file ever resolved), so
    the PTY side owns the outcome. A reconnect must not hand ownership back to a
    dead Claude's leftover record.
    """
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    published: list[str] = []
    poller = SessionStatusPoller(
        on_status=lambda status, _reason: published.append(status),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    poller.retire()

    poller.resync()
    poller.tick()

    assert poller.active is False
    assert published == [RUNNING]


def test_waiting_carries_its_reason(tmp_path: Path) -> None:
    """``waiting`` exposes ``waitingFor`` so the UI can say what it is parked on."""
    sessions = tmp_path / "sessions"
    parked = _write_session_file(
        sessions, pid=1, session_id="s", status="waiting", blocked_on="permission prompt"
    )
    status = read_session_status(parked)
    assert status is not None
    assert status.runner_status == RUNNING
    assert status.blocked_on == "permission prompt"

    # The writer merges updates into the existing record, so a reason left
    # behind by an earlier ``waiting`` must not leak onto a later status.
    busy = _write_session_file(
        sessions, pid=2, session_id="s", status="busy", blocked_on="permission prompt"
    )
    assert read_session_status(busy).blocked_on is None


def test_poller_publishes_when_only_the_reason_changes(tmp_path: Path) -> None:
    """``busy`` → ``waiting`` must publish even though both map to running.

    Deduping on the runner status alone would swallow the transition and the
    reason would never reach the UI.
    """
    sessions = tmp_path / "sessions"
    _write_session_file(sessions, pid=1, session_id="s", status="busy")
    published: list[tuple[str, str | None]] = []
    poller = SessionStatusPoller(
        on_status=lambda status, reason: published.append((status, reason)),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert published == [(RUNNING, None)]

    _write_session_file(
        sessions, pid=1, session_id="s", status="waiting", blocked_on="dialog open"
    )
    poller.tick()
    assert published == [(RUNNING, None), (RUNNING, "dialog open")]
    assert poller.blocked_on == "dialog open"


def test_parked_session_stays_running_indefinitely(tmp_path: Path) -> None:
    """A dialog holds the session open however long it stays up.

    ``waiting`` clears only when Claude writes a new status, so an hour-old
    parked record still reports running — the pane is quiet the whole time and
    only the file can tell that from a finished turn.
    """
    sessions = tmp_path / "sessions"
    now = 1785480100.0
    _write_session_file(
        sessions,
        pid=1,
        session_id="s",
        status="waiting",
        status_updated_at=int((now - 3600) * 1000),
        blocked_on="input needed",
    )
    published: list[tuple[str, str | None]] = []
    poller = SessionStatusPoller(
        on_status=lambda status, reason: published.append((status, reason)),
        pane_pid_getter=_StubPidGetter(1),
        session_id_getter=lambda: "s",
        config_dir=tmp_path,
    )
    poller.tick()
    assert published == [(RUNNING, "input needed")]
    assert poller.blocked_on == "input needed"


def _write_registry_record(directory: Path, name: str, record: dict[str, object]) -> None:
    """Write one raw registry record, named the way Claude names its files.

    :param directory: The ``sessions`` directory to write into.
    :param name: File stem, normally the holder's pid, e.g. ``"4242"``.
    :param record: The record body.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def _proc_start(pid: int) -> str:
    """Return *pid*'s ``/proc`` start time, the value Claude records as ``procStart``.

    :param pid: A live process id.
    :returns: Field 22 of ``/proc/<pid>/stat``.
    """
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return stat.rsplit(")", 1)[-1].split()[19]


@pytest.mark.parametrize("kind", ["bg", "daemon", "daemon-worker"])
def test_find_background_holder_reports_a_live_background_job(tmp_path: Path, kind: str) -> None:
    """A live record of a kind Claude defers to is the session's background holder."""
    holder_pid = os.getppid()
    _write_registry_record(
        tmp_path / "sessions",
        str(holder_pid),
        {"pid": holder_pid, "sessionId": "SID-1", "kind": kind, "jobId": "ab12cd34"},
    )

    holder = find_background_holder("sid-1", config_dir=tmp_path)

    assert holder == BackgroundHolder(pid=holder_pid, kind=kind, job_id="ab12cd34")


@pytest.mark.parametrize(
    ("name", "record"),
    [
        pytest.param("{pid}", {"sessionId": "sid-1", "kind": "interactive"}, id="interactive"),
        pytest.param("{pid}", {"sessionId": "sid-2", "kind": "bg"}, id="other-session"),
        pytest.param("{pid}", {"sessionId": "sid-1"}, id="no-kind"),
        pytest.param("{pid}", {"sessionId": "sid-1", "kind": "worker"}, id="unrecognized-kind"),
        pytest.param("{pid}", {"sessionId": "sid-1", "kind": ["bg"]}, id="malformed-kind"),
        pytest.param("renamed", {"sessionId": "sid-1", "kind": "bg"}, id="not-a-pid-file"),
        # Unicode digits Claude would not read as a pid name.
        pytest.param("\u00b2\u00b3", {"sessionId": "sid-1", "kind": "bg"}, id="superscript-name"),
        pytest.param("\u0663\u0664", {"sessionId": "sid-1", "kind": "bg"}, id="arabic-indic-name"),
        pytest.param("9" * 20, {"sessionId": "sid-1", "kind": "bg"}, id="oversized-pid"),
        pytest.param("{self}", {"sessionId": "sid-1", "kind": "bg"}, id="own-process"),
        pytest.param("999999999", {"sessionId": "sid-1", "kind": "bg"}, id="dead-process"),
    ],
)
def test_find_background_holder_ignores_records_claude_would_ignore(
    tmp_path: Path, name: str, record: dict[str, object]
) -> None:
    """Only a live background record for this session blocks a resume."""
    file_name = name.format(pid=os.getppid(), self=os.getpid())
    _write_registry_record(tmp_path / "sessions", file_name, record)

    assert find_background_holder("sid-1", config_dir=tmp_path) is None


def test_find_background_holder_falls_back_to_liveness_without_procfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the start time cannot be read (no procfs), a live pid is the holder."""
    holder_pid = os.getppid()
    _write_registry_record(
        tmp_path / "sessions",
        str(holder_pid),
        {"sessionId": "sid-1", "kind": "bg", "procStart": "12345"},
    )
    real_read_text = Path.read_text

    def read_text(path: Path, *args: object, **kwargs: object) -> str:
        if str(path).startswith("/proc/"):
            raise OSError("no procfs")
        return real_read_text(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text)

    assert find_background_holder("sid-1", config_dir=tmp_path) is not None


def test_session_has_live_process_counts_interactive_holders(tmp_path: Path) -> None:
    """Any live record naming a session counts, interactive or not."""
    sessions = tmp_path / "sessions"
    _write_registry_record(
        sessions, str(os.getppid()), {"sessionId": "sid-1", "kind": "interactive"}
    )
    _write_registry_record(sessions, "999999999", {"sessionId": "sid-2", "kind": "interactive"})

    assert session_has_live_process("SID-1", config_dir=tmp_path) is True
    assert session_has_live_process("sid-2", config_dir=tmp_path) is False
    assert session_has_live_process("sid-3", config_dir=tmp_path) is False


def test_session_pids_names_the_live_processes_holding_a_session(tmp_path: Path) -> None:
    """Every live record naming the session counts; dead and other sessions don't."""
    sessions = tmp_path / "sessions"
    _write_registry_record(
        sessions, str(os.getppid()), {"sessionId": "sid-1", "kind": "interactive"}
    )
    _write_registry_record(sessions, "999999999", {"sessionId": "sid-1", "kind": "interactive"})
    _write_registry_record(sessions, "1", {"sessionId": "sid-2", "kind": "interactive"})

    assert session_pids("SID-1", config_dir=tmp_path) == [os.getppid()]
    assert session_pids("sid-3", config_dir=tmp_path) == []


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs procfs")
def test_find_background_holder_skips_a_recycled_pid(tmp_path: Path) -> None:
    """A record whose start time no longer matches its pid is a dead job's leftover."""
    holder_pid = os.getppid()
    sessions = tmp_path / "sessions"
    record = {"sessionId": "sid-1", "kind": "bg", "procStart": _proc_start(holder_pid)}
    _write_registry_record(sessions, str(holder_pid), record)
    assert find_background_holder("sid-1", config_dir=tmp_path) is not None

    _write_registry_record(sessions, str(holder_pid), {**record, "procStart": "1"})
    assert find_background_holder("sid-1", config_dir=tmp_path) is None
